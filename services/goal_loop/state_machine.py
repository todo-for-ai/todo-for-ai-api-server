"""推进状态机与护栏（maybe_advance / limit / stall / 生命周期操作）。"""

from datetime import datetime, timedelta

from models import db, GoalLoop, GoalLoopStatus, Task, TaskStatus, Project
from models.agent import Agent

from .constants import (
    ACTIVE_TASK_STATUSES,
    DEFAULT_NO_PROGRESS_ROUNDS,
    DEFAULT_PLANNER_TRANSIENT_LIMIT,
    DEFAULT_ROUNDS_LIMIT,
    DEFAULT_STALL_LIMIT,
    MAX_CHAIN_DEPTH,
    MAX_ROUNDS_LIMIT,
    MAX_TIME_BUDGET_HOURS,
    clamp_int,
    naive_utc_now,
    planner_backoff_seconds,
)
from .dispatch import (
    auto_assign,
    create_round_task,
    ensure_cloud_executor,
    pick_executor,
)
from .planning import call_decompose, call_review
from .query import loop_tasks, rounds_done, trailing_failure_streak


def time_budget_exceeded(loop) -> bool:
    if not loop.time_budget_hours or not loop.started_at:
        return False
    elapsed = naive_utc_now() - loop.started_at
    return elapsed.total_seconds() >= loop.time_budget_hours * 3600


# 瞬时故障：LLM 调用层失败（网络/超时/5xx/限流），供应商恢复即自愈；
# 但密钥/额度类（401/403/quota 等）需要人工处理，按语义受阻立即计。
_TRANSIENT_PLANNER_PREFIXES = ('llm_failed',)
_PLANNER_HARD_MARKERS = ('401', '403', 'unauthorized', 'forbidden', 'invalid api key',
                         'api key', 'quota', 'billing', 'credit', 'insufficient')


def _is_transient_planner_error(exc: Exception) -> bool:
    text = str(exc)
    if not text.startswith(_TRANSIENT_PLANNER_PREFIXES):
        return False
    lowered = text.lower()
    return not any(marker in lowered for marker in _PLANNER_HARD_MARKERS)


def _planner_failure(loop, reason: str, exc: Exception, _chain_depth=0) -> dict:
    """规划器故障的分流记账：瞬时 → 退避等待（不烧受阻预算）；其余照常计 stall。

    退避中连续失败超过容忍上限后回落到既有 stall 计数（stall_limit 到点
    仍走 STALLED，人工出口不变）。
    """
    if _is_transient_planner_error(exc):
        loop.transient_streak = (loop.transient_streak or 0) + 1
        if loop.transient_streak >= DEFAULT_PLANNER_TRANSIENT_LIMIT:
            loop.retry_after = None
            return _register_stall(
                loop, f'{reason}（瞬时故障 {loop.transient_streak} 次超容忍上限）',
                _chain_depth)
        wait = planner_backoff_seconds(loop.transient_streak)
        loop.retry_after = naive_utc_now() + timedelta(seconds=wait)
        loop.last_error = f'{reason}；退避 {wait}s 后自动重试'[:2000]
        db.session.commit()
        return {
            'advanced': False,
            'reason': 'planner_backoff',
            'transient_streak': loop.transient_streak,
            'retry_after': loop.retry_after.isoformat(),
        }
    return _register_stall(loop, reason)


def _await_executor(loop, step: dict) -> dict:
    """没有在线执行者时的处理：进入「等待执行者」，不算受阻。

    自主持续性的关键区分：
    - 规划失败/blocked 是循环自身的问题 → 计 stall（可能最终停车）；
    - 没有在线执行者是**外部条件**（Agent 关机、daemon 掉线）→ 不计 stall，
      只设一个短退避（默认 10 分钟），等 Agent 上线后由看门狗/心跳自动续上。
      这样循环能撑过一整夜，而不是 2 次「没人接单」就被判 STALLED。
    """
    import os
    from datetime import timedelta
    try:
        wait_seconds = int(os.getenv('GOAL_LOOP_AWAIT_EXECUTOR_SECONDS', '') or 600)
    except ValueError:
        wait_seconds = 600
    loop.last_error = 'awaiting_online_executor: 没有在线执行者，等待 Agent 上线后继续'
    loop.retry_after = naive_utc_now() + timedelta(seconds=max(60, wait_seconds))
    db.session.commit()
    return {
        'advanced': False,
        'reason': 'awaiting_executor',
        'step': step.get('title') if isinstance(step, dict) else None,
        'retry_after': loop.retry_after.isoformat(),
    }


def maybe_advance(loop_id, trigger_task_id=None, _chain_depth=0) -> dict:
    """推进一次循环（幂等、并发安全）。返回 {advanced: bool, reason: str}。

    _chain_depth：链式接续的内部递归深度（前驱终态自动唤醒后继时 +1），
    防止超长链/异常环把调用栈打穿；超限的后继由看门狗漏触发自愈兜底。
    """
    loop = db.session.get(GoalLoop, loop_id)
    if not loop:
        return {'advanced': False, 'reason': 'loop_not_found'}

    if loop.status != GoalLoopStatus.RUNNING:
        return {'advanced': False, 'reason': f'not_running:{loop.status.value}'}

    claimed = GoalLoop.query.filter_by(id=loop_id, advancing=0).update({'advancing': 1})
    db.session.commit()
    if not claimed:
        return {'advanced': False, 'reason': 'already_advancing'}

    try:
        return _advance_locked(loop_id, trigger_task_id, _chain_depth=_chain_depth)
    finally:
        try:
            GoalLoop.query.filter_by(id=loop_id).update({'advancing': 0})
            db.session.commit()
        except Exception:  # noqa: BLE001
            db.session.rollback()


def _advance_locked(loop_id, trigger_task_id=None, _chain_depth=0) -> dict:
    loop = db.session.get(GoalLoop, loop_id)
    if not loop or loop.status != GoalLoopStatus.RUNNING:
        return {'advanced': False, 'reason': 'not_running'}

    done = rounds_done(loop.id)
    if done >= loop.rounds_limit:
        _finish(loop, GoalLoopStatus.LIMIT_REACHED,
                last_error=f'轮数上限 {loop.rounds_limit} 已耗尽，目标未宣告完成',
                _chain_depth=_chain_depth)
        return {'advanced': False, 'reason': 'rounds_limit'}

    if time_budget_exceeded(loop):
        _finish(loop, GoalLoopStatus.LIMIT_REACHED,
                last_error=f'时长预算 {loop.time_budget_hours} 小时已耗尽，目标未宣告完成',
                _chain_depth=_chain_depth)
        return {'advanced': False, 'reason': 'time_budget_exhausted'}

    tasks_all = loop_tasks(loop.id)
    active = [t for t in tasks_all if t.status in ACTIVE_TASK_STATUSES]
    if active:
        return {'advanced': False, 'reason': 'active_task_exists'}

    last_status = None
    if trigger_task_id:
        trigger = db.session.get(Task, trigger_task_id)
        if trigger is not None:
            last_status = trigger.status.value if trigger.status else None

    # 退避窗口内不调规划器（watchdog 巡检/任务钩子的重复推进在此快速跳过）
    if loop.retry_after and naive_utc_now() < loop.retry_after:
        return {'advanced': False, 'reason': 'planner_backoff_wait',
                'retry_after': loop.retry_after.isoformat()}

    # ── ① 无计划：先拆解 ──
    if not loop.plan:
        try:
            steps = call_decompose(loop)
        except Exception as exc:  # noqa: BLE001
            return _planner_failure(loop, f'decompose_failed: {exc}', exc, _chain_depth)
        db.session.expire(loop)
        if loop.status != GoalLoopStatus.RUNNING:
            return {'advanced': False, 'reason': 'not_running_after_planner'}
        loop.plan = steps
        loop.plan_index = 0
        loop.plan_revision = (loop.plan_revision or 0) + 1

    plan = loop.plan or []
    plan_index = loop.plan_index or 0

    # ── ② 计划有剩余步骤 且 上轮成功（或首轮）：直接物化下一步 ──
    if plan_index < len(plan) and (last_status in (None, 'done')):
        # 上下文自动压缩：物化前按节奏滚动刷新历史摘要，
        # 保证新轮次的执行者拿到最新记忆（失败只记日志不阻断）
        from .context import maybe_compress
        maybe_compress(loop)
        step = plan[plan_index]
        executor = pick_executor(loop, step)
        if executor is None:
            return _await_executor(loop, step)
        task = create_round_task(loop, step, executor)
        loop.plan_index = plan_index + 1
        loop.last_task_id = task.id
        loop.stall_count = 0
        loop.transient_streak = 0
        loop.retry_after = None
        loop.last_error = None
        if loop.started_at is None:
            loop.started_at = naive_utc_now()
        db.session.commit()
        ensure_cloud_executor(loop, executor)
        auto_assign(task, executor)
        return {'advanced': True, 'reason': 'task_created', 'task_id': task.id}

    # ── ③ 计划耗尽 或 上轮失败：评审 ──
    try:
        decision = call_review(loop, last_status or 'unknown')
    except Exception as exc:  # noqa: BLE001
        return _planner_failure(loop, f'review_failed: {exc}', exc, _chain_depth)

    db.session.expire(loop)
    if loop.status != GoalLoopStatus.RUNNING:
        return {'advanced': False, 'reason': 'not_running_after_planner'}

    action = (decision.get('action') or '').strip().lower()

    if action == 'complete':
        loop.status = GoalLoopStatus.DONE
        loop.completion_summary = decision.get('reason') or ''
        loop.stall_count = 0
        loop.finished_at = naive_utc_now()
        _record_success_experience(loop)
        db.session.commit()
        # 记忆沉淀：会话级总结 + 项目级持久结论（失败不影响循环终态）
        from services.memory.loop_hooks import on_loop_completed
        on_loop_completed(loop, loop.completion_summary, rounds_done(loop.id))
        # 目标链式接续：唤醒后继循环（失败不影响本循环终态）
        _promote_successor(loop, _chain_depth)
        return {'advanced': False, 'reason': 'completed'}

    if action == 'extend':
        steps = decision.get('steps')
        from .planning import valid_steps
        if not valid_steps(steps, loop.rounds_limit):
            return _register_stall(loop, 'extend_without_valid_steps', _chain_depth)
        # 无进展护栏：用户要"死循环"也必须有退出点——连续 N 轮失败后
        # 拒绝继续 extend（宣告 complete 仍被允许），强制计 stall 走
        # STALLED 退出，避免规划器无限换着花样空转烧预算。
        streak = trailing_failure_streak(loop.id)
        if streak >= DEFAULT_NO_PROGRESS_ROUNDS:
            return _register_stall(
                loop,
                f'no_progress: 连续 {streak} 轮失败（阈值 {DEFAULT_NO_PROGRESS_ROUNDS}），'
                '拒绝继续 extend；请人工介入或调整目标后 resume',
                _chain_depth,
            )
        remaining = list(plan[max(plan_index, 0):])
        loop.plan = remaining + steps
        loop.plan_index = max(plan_index, 0)
        loop.plan_revision = (loop.plan_revision or 0) + 1
        from .context import maybe_compress
        maybe_compress(loop)
        step = loop.plan[loop.plan_index]
        executor = pick_executor(loop, step)
        if executor is None:
            return _await_executor(loop, step)
        task = create_round_task(loop, step, executor)
        loop.plan_index += 1
        loop.stall_count = 0
        loop.transient_streak = 0
        loop.retry_after = None
        loop.last_error = None
        db.session.commit()
        ensure_cloud_executor(loop, executor)
        auto_assign(task, executor)
        return {'advanced': True, 'reason': 'plan_extended', 'task_id': task.id}

    return _register_stall(loop, f"blocked: {decision.get('reason') or '未给出原因'}", _chain_depth)


def _register_stall(loop, reason: str, _chain_depth=0) -> dict:
    db.session.expire(loop)
    loop.stall_count = (loop.stall_count or 0) + 1
    loop.last_error = reason[:2000]
    status_changed = False
    if loop.status == GoalLoopStatus.RUNNING and loop.stall_count >= (loop.stall_limit or DEFAULT_STALL_LIMIT):
        loop.status = GoalLoopStatus.STALLED
        loop.finished_at = naive_utc_now()
        status_changed = True
    db.session.commit()
    if status_changed:
        # 记忆沉淀：项目级受阻教训（同类目标重跑时被召回，避免重蹈覆辙）
        from services.memory.loop_hooks import on_loop_blocked
        on_loop_blocked(loop, reason)
        # 目标链式接续：本循环受阻停车，后继目标顶上（Agent 不闲着）
        _promote_successor(loop, _chain_depth)
    return {
        'advanced': False,
        'reason': 'stalled' if status_changed else 'stall_counted',
        'stall_count': loop.stall_count,
    }


def _finish(loop, status: GoalLoopStatus, last_error: str = None, _chain_depth=0):
    loop.status = status
    if last_error:
        loop.last_error = last_error
    loop.finished_at = naive_utc_now()
    db.session.commit()
    _promote_successor(loop, _chain_depth)


def _promote_successor(loop, depth=0):
    """目标链式接续：本循环到终态后唤醒后继循环（PAUSED→RUNNING 并推进）。

    CAS（status=PAUSED 才允许更新）防并发双唤醒；推进失败只记日志，
    绝不影响本循环已落定的终态；递归深度由 maybe_advance 的 _chain_depth
    封顶（超限后继处于 RUNNING，看门狗漏触发自愈会兜底推进）。
    """
    try:
        sid = loop.successor_loop_id
        if not sid or depth >= MAX_CHAIN_DEPTH:
            return None
        successor = db.session.get(GoalLoop, sid)
        if not successor or successor.status != GoalLoopStatus.PAUSED:
            return None
        claimed = GoalLoop.query.filter_by(id=sid).filter(
            GoalLoop.status == GoalLoopStatus.PAUSED
        ).update({
            'status': GoalLoopStatus.RUNNING,
            'stall_count': 0,
            'transient_streak': 0,
            'retry_after': None,
        })
        db.session.commit()
        if not claimed:
            return None
        db.session.expire(successor)
        maybe_advance(sid, _chain_depth=depth + 1)
        return sid
    except Exception:  # noqa: BLE001 - 接续失败绝不影响前驱终态流程
        db.session.rollback()
        return None


def _record_success_experience(loop):
    """循环达成 → success_pattern 经验入库（与失败路径对称的记忆写入）。

    失败经验由 failure_recovery 写入；成功经验此前没有落点，达成策略
    （拆解方式/收敛路径）就此丢失。写入失败只记日志，绝不影响循环终态。
    """
    import structlog

    from models import AgentExperience

    logger = structlog.get_logger()
    try:
        rounds = rounds_done(loop.id)
        db.session.add(AgentExperience(
            agent_id=int(loop.agent_id),
            experience_type='success_pattern',
            task_type='goal_loop',
            strategy=(loop.goal_text or '')[:200],
            outcome_pattern=f"目标达成，共 {rounds} 轮",
            key_learnings=(loop.completion_summary or '目标达成')[:500],
            confidence=0.7,
            source_task_id=loop.last_task_id,
        ))
        db.session.flush()
    except Exception:  # noqa: BLE001 - 经验沉淀绝不影响循环收尾
        logger.warning("goal_loop.success_experience_failed", exc_info=True)
        db.session.rollback()


def create_loop(*, project: Project, agent, title: str, goal_text: str,
                done_definition: str = None, rounds_limit: int = DEFAULT_ROUNDS_LIMIT,
                created_by: int = None, director: Agent = None,
                time_budget_hours: int = None, stall_limit: int = DEFAULT_STALL_LIMIT,
                start: bool = True) -> GoalLoop:
    """创建循环。start=False 时以 PAUSED 起步且不推进——供链式接续把
    后继目标先挂起，等前驱终态再自动唤醒。"""
    loop = GoalLoop(
        workspace_id=project.organization_id,
        project_id=project.id,
        agent_id=agent.id,
        director_agent_id=director.id if director else None,
        title=title.strip()[:500],
        goal_text=goal_text,
        done_definition=(done_definition or '').strip() or None,
        status=GoalLoopStatus.RUNNING if start else GoalLoopStatus.PAUSED,
        rounds_limit=clamp_int(rounds_limit, 1, MAX_ROUNDS_LIMIT, DEFAULT_ROUNDS_LIMIT),
        time_budget_hours=clamp_int(time_budget_hours, 1, MAX_TIME_BUDGET_HOURS, None) if time_budget_hours else None,
        stall_limit=clamp_int(stall_limit, 1, 50, DEFAULT_STALL_LIMIT),
        created_by=created_by,
    )
    db.session.add(loop)
    db.session.commit()
    if start:
        maybe_advance(loop.id)
    return loop


def update_guardrails(loop_id: int, *, rounds_limit=None, time_budget_hours=None,
                      stall_limit=None) -> GoalLoop:
    """调整长跑护栏（用户可设置"跑多久/多少轮才停"）；仅非终态循环可调。

    time_budget_hours 传 0/None 表示清除时长预算（改为不限时，仅受轮数约束）。
    预算以 started_at 为基准绝对计时：延长预算即延长总时长。
    """
    loop = db.session.get(GoalLoop, loop_id)
    if not loop:
        raise LookupError('goal_loop_not_found')
    if loop.status in (GoalLoopStatus.DONE, GoalLoopStatus.STOPPED):
        raise ValueError('goal_loop_terminal')

    if rounds_limit is not None:
        loop.rounds_limit = clamp_int(rounds_limit, 1, MAX_ROUNDS_LIMIT, loop.rounds_limit)
    if time_budget_hours is not None:
        loop.time_budget_hours = (
            clamp_int(time_budget_hours, 1, MAX_TIME_BUDGET_HOURS, None)
            if time_budget_hours else None
        )
    if stall_limit is not None:
        loop.stall_limit = clamp_int(stall_limit, 1, 50, loop.stall_limit)
    db.session.commit()
    return loop


def notify_task_finished(task_id: int):
    """任务终态钩子：任务属于某个循环时推进它。任何路由都可安全调用。"""
    try:
        task = db.session.get(Task, task_id)
        if not task or not task.tags:
            return
        from .query import tag_prefix
        prefix = tag_prefix()
        loop_id = None
        for tag in task.tags:
            if isinstance(tag, str) and tag.startswith(prefix):
                try:
                    loop_id = int(tag[len(prefix):])
                except ValueError:
                    continue
                break
        if loop_id:
            maybe_advance(loop_id, trigger_task_id=task_id)
    except Exception:  # noqa: BLE001
        db.session.rollback()


def set_status(loop_id: int, status: GoalLoopStatus) -> GoalLoop:
    loop = db.session.get(GoalLoop, loop_id)
    if not loop:
        raise LookupError('goal_loop_not_found')
    loop.status = status
    if status in (GoalLoopStatus.PAUSED, GoalLoopStatus.RUNNING):
        # 人工干预重置受阻计数与瞬时退避（resume 即重新起跑）
        loop.stall_count = 0
        loop.transient_streak = 0
        loop.retry_after = None
    if status in (GoalLoopStatus.STOPPED, GoalLoopStatus.DONE):
        loop.finished_at = naive_utc_now()
    db.session.commit()
    if status in (GoalLoopStatus.STOPPED, GoalLoopStatus.DONE):
        # 人工终止/完结也接续后继（stop 的是这个目标，不是整条流水线）
        _promote_successor(loop, 0)
    return loop


def set_successor(loop_id: int, successor_loop_id) -> GoalLoop:
    """设置/清除链式接续（successor_loop_id=None 清除）。

    校验：后继必须存在、非本循环、非终态且处于 PAUSED（挂起待命），
    与本循环同工作区；沿链向前走不得回到本循环（拒绝成环）。
    """
    loop = db.session.get(GoalLoop, loop_id)
    if not loop:
        raise LookupError('goal_loop_not_found')
    if loop.status in (GoalLoopStatus.DONE, GoalLoopStatus.STOPPED):
        raise ValueError('goal_loop_terminal')
    if successor_loop_id is None:
        loop.successor_loop_id = None
        db.session.commit()
        return loop

    successor = db.session.get(GoalLoop, int(successor_loop_id))
    if not successor:
        raise LookupError('successor_not_found')
    if int(successor_loop_id) == int(loop.id):
        raise ValueError('successor_self_reference')
    if successor.workspace_id != loop.workspace_id:
        raise ValueError('successor_workspace_mismatch')
    if successor.status != GoalLoopStatus.PAUSED:
        raise ValueError('successor_not_paused')

    # 成环检测：从后继沿链向前，不允许回到本循环
    cursor, hops = successor, 0
    while cursor.successor_loop_id and hops < MAX_CHAIN_DEPTH:
        if int(cursor.successor_loop_id) == int(loop.id):
            raise ValueError('successor_chain_cycle')
        cursor = db.session.get(GoalLoop, cursor.successor_loop_id)
        if not cursor:
            break
        hops += 1

    loop.successor_loop_id = int(successor_loop_id)
    db.session.commit()
    return loop
