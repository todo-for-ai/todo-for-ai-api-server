"""租约回收：把「抢到但没人干」「显示在干其实没人干」的任务放回 TODO。

两条回收路径（幂等、可重复调用）：

A. 过期租约（reclaim_expired_leases）——`auto_assign_task` 在创建任务时就同步建
   `AgentTaskAttempt + AgentTaskLease` 并把任务推进到 `IN_PROGRESS`。如果执行它的
   Agent 之后掉线/崩溃/根本没在拉，租约会一直挂到 `expires_at`，期间任务在看板上
   显示「在干」、实际无人推进；而 pull 侧只有在「有新任务被拉」时才会顺手把过期
   租约标 inactive，于是没人拉就没人清。做三件事：
   1. 把过期的 active 租约置 inactive（unique(task_id, active) 约束要求先清 inactive 行）；
   2. 对应的 attempt 标 ABORTED + 结束时间；
   3. 任务若已无任何活跃租约、且仍是 IN_PROGRESS，退回 TODO 并记录 TaskHistory。

B. 孤儿任务（reclaim_orphan_tasks）——任务以 IN_PROGRESS 躺着，却**从来没有**（或
   早已没有任何）active 租约：旧数据、派发中途异常提交、人工改状态、`grooming/评审`
   路径把任务置 IN_PROGRESS 却没有配租约。A 路径只看得见「租约过期」，这类任务
   永远抓不到，看板就永远显示「在干活」。B 路径按 `updated_at` 超过宽限期
   （默认 30 分钟，远大于默认租约 120s）后把它退回 TODO 并写历史，`changed_by`
   用 `system_orphan_reclaim` 与 A 路径区分。

两路径都只动「无未过期活跃租约」的任务，重复调用不会二次改状态、不会重复写历史
（历史行用 (task, action, changed_by) 判重）。

由 scripts/run_agent_lease_reclaimer.py（独立进程薄壳）与 HTTP maintenance 入口共同驱动。
"""
import logging
import os
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# 孤儿任务宽限期（秒）：IN_PROGRESS 且无活跃租约的任务，`updated_at` 超过这么久
# 才回 TODO。默认 30 分钟——远大于默认租约 TTL（120s），保证「刚被派发、租约正在
# 建立」与「租约刚过期、等 A 路径处理」的窗口都不会被误判成孤儿。
ORPHAN_GRACE_SECONDS_DEFAULT = 1800

# 孤儿回收写 TaskHistory 时用的操作者标识（与 A 路径的 'system' 区分，便于追溯）。
ORPHAN_HISTORY_ACTOR = 'system_orphan_reclaim'


def orphan_grace_seconds() -> int:
    raw = os.environ.get('ORPHAN_RECLAIM_GRACE_SECONDS')
    if raw:
        try:
            return max(60, int(raw))
        except (TypeError, ValueError):
            pass
    return ORPHAN_GRACE_SECONDS_DEFAULT


def _db():
    from models import db
    return db


def _release_lease_pair(lease):
    """把一个过期 active 租约改成 inactive；已有 inactive 行则删掉它。"""
    from models import AgentTaskLease, db

    inactive_exists = AgentTaskLease.query.filter(
        AgentTaskLease.task_id == lease.task_id,
        AgentTaskLease.active.is_(False),
    ).first()
    task_id = lease.task_id
    if inactive_exists:
        db.session.delete(lease)
    else:
        lease.active = False
    db.session.flush()
    return task_id


def _abort_attempt(attempt_id, now):
    from models import AgentTaskAttempt, AgentTaskAttemptState

    attempt = AgentTaskAttempt.query.filter_by(attempt_id=attempt_id).first()
    if attempt is None:
        return False
    if attempt.state == AgentTaskAttemptState.ACTIVE:
        attempt.state = AgentTaskAttemptState.ABORTED
        attempt.ended_at = now
        attempt.failure_code = 'LEASE_EXPIRED'
        attempt.failure_reason = '租约到期且执行者未推进任务，任务已放回 TODO'
        return True
    return False


def _has_active_lease(task_id, now):
    from models import AgentTaskLease

    return AgentTaskLease.query.filter(
        AgentTaskLease.task_id == task_id,
        AgentTaskLease.active.is_(True),
        AgentTaskLease.expires_at > now,
    ).count() > 0


def reclaim_expired_leases(workspace_id=None, project_ids=None, limit=500, now=None):
    """回收过期租约并把无租约的 IN_PROGRESS 任务放回 TODO。

    - `workspace_id`：只处理该组织的租约（单组织运维/调试用）；
    - `project_ids`：只处理这些项目下的任务租约（HTTP maintenance 按调用者
      可见范围传入，避免普通用户触发时回收了别人组织的任务）；
    - 两者都不传 = 全局系统级回收（独立 reaper 进程用）。

    返回 {'expired_leases': n, 'aborted_attempts': n, 'released_tasks': [task_id, ...]}。
    """
    from models import AgentTaskLease, Task, TaskStatus, db

    now = now or datetime.utcnow()
    query = AgentTaskLease.query.filter(
        AgentTaskLease.active.is_(True),
        AgentTaskLease.expires_at <= now,
    )
    if workspace_id is not None:
        query = query.filter(AgentTaskLease.workspace_id == int(workspace_id))
    if project_ids is not None:
        project_ids = [int(pid) for pid in project_ids]
        if not project_ids:
            # 空范围 = 什么都不该动（不能退化成「全量回收」）
            return {'expired_leases': 0, 'aborted_attempts': 0, 'released_tasks': []}
        query = query.filter(AgentTaskLease.task_id.in_(
            db.session.query(Task.id).filter(Task.project_id.in_(project_ids))))
    leases = query.order_by(AgentTaskLease.expires_at.asc()).limit(limit).all()

    expired = 0
    aborted = 0
    touched_tasks = []
    for lease in leases:
        task_id = _release_lease_pair(lease)
        expired += 1
        if task_id not in touched_tasks:
            touched_tasks.append(task_id)
        if _abort_attempt(lease.attempt_id, now):
            aborted += 1

    released = []
    for task_id in touched_tasks:
        if _has_active_lease(task_id, now):
            continue
        if _release_task_to_todo(
            db.session.get(Task, task_id), now,
            history_actor='system',
            history_comment='租约到期，任务已放回 TODO',
        ):
            released.append(task_id)

    if expired or released:
        # 历史行与状态变更放在同一个 commit 里：先 commit 再补历史，
        # 会出现「任务已回 TODO 但历史写入失败」的不可追溯窗口。
        db.session.commit()
        logger.info(
            "[LEASE_RECLAIM] expired=%s aborted_attempts=%s released_tasks=%s",
            expired, aborted, len(released),
        )
    else:
        db.session.rollback()

    return {
        'expired_leases': expired,
        'aborted_attempts': aborted,
        'released_tasks': released,
    }


def reclaim_orphan_tasks(workspace_id=None, project_ids=None, limit=500, now=None,
                         grace_seconds=None):
    """把「IN_PROGRESS 但没有任何未过期活跃租约」的超期任务放回 TODO。

    为什么需要单列一路：A 路径（reclaim_expired_leases）从「过期租约」倒推任务，
    只看得见曾经建过租约的任务。任务若被置 IN_PROGRESS 却从未建租约（旧数据、
    派发中途异常提交、人工改状态、grooming/评审置 IN_PROGRESS 未配租约），
    回收器永远抓不到，概览接口会一直报孤儿、看板一直显示「在干活」。

    - `workspace_id`：只处理该组织的项目（按 Project.organization_id）；
    - `project_ids`：只处理这些项目（HTTP maintenance 按调用者可见范围传入）；
    - 两者都不传 = 全局系统级回收（独立 reaper 进程用）；
    - `grace_seconds`：宽限期，默认 `orphan_grace_seconds()`（env
      ORPHAN_RECLAIM_GRACE_SECONDS，默认 1800 秒）。

    判定口径：只有「active 且未过期（expires_at > now）」的租约才算「真在干活」。
    已过期但仍 active 的租约由 A 路径负责清理，B 路径同一轮里若已把任务回退，
    A 路径随后仍会把该租约置 inactive 并把 attempt 标 ABORTED，两条路径互不冲突。

    返回 {'orphan_released': [task_id, ...]}。幂等：第二次调用时任务已是 TODO，
    不会再改状态、也不会重复写历史。
    """
    from models import AgentTaskLease, Project, Task, TaskStatus, db

    now = now or datetime.utcnow()
    grace = int(grace_seconds) if grace_seconds is not None else orphan_grace_seconds()
    grace = max(60, grace)
    cutoff = now - timedelta(seconds=grace)

    leased = db.session.query(AgentTaskLease.task_id).filter(
        AgentTaskLease.active.is_(True),
        AgentTaskLease.expires_at > now,
    )
    query = Task.query.filter(
        Task.status == TaskStatus.IN_PROGRESS,
        Task.updated_at <= cutoff,
        Task.id.notin_(leased),
    )
    if workspace_id is not None:
        query = query.join(Project, Task.project_id == Project.id).filter(
            Project.organization_id == int(workspace_id))
    if project_ids is not None:
        project_ids = [int(pid) for pid in project_ids]
        if not project_ids:
            # 空范围 = 什么都不该动（不能退化成「全量回收」）
            return {'orphan_released': []}
        query = query.filter(Task.project_id.in_(project_ids))

    candidates = query.order_by(Task.updated_at.asc(), Task.id.asc()).limit(limit).all()

    released = []
    for task in candidates:
        if _release_task_to_todo(
            task, now,
            history_actor=ORPHAN_HISTORY_ACTOR,
            history_comment=(
                f'任务处于进行中但没有任何活跃租约，超过宽限期（{int(grace)} 秒）'
                f'，已放回 TODO 重新排队'
            ),
        ):
            released.append(task.id)

    if released:
        db.session.commit()
        logger.info(
            "[LEASE_RECLAIM] orphan_released=%s grace=%ss",
            len(released), int(grace),
        )
    else:
        db.session.rollback()

    return {'orphan_released': released}


def _release_task_to_todo(task, now, history_actor, history_comment):
    """把一个无活跃租约、仍 IN_PROGRESS 的任务退回 TODO 并写历史（不 commit）。

    返回 True 表示真的改了状态；状态不是 IN_PROGRESS 时不写任何东西（幂等的关键
    一步——重复调用第二次看到的已经是 TODO）。
    """
    from models import TaskHistory, TaskStatus

    if task is None or task.status != TaskStatus.IN_PROGRESS:
        return False
    history_exists = TaskHistory.query.filter_by(
        task_id=task.id,
        field_name='status',
        changed_by=history_actor,
    ).first()
    task.status = TaskStatus.TODO
    if not history_exists:
        # 只 add 不 commit——与状态变更同一个事务，避免「已回 TODO 但历史缺失」。
        # 调用方保证本函数只在事务内、不会被提前 commit。
        _add_history(task.id, now, history_actor, history_comment)
    return True


def _add_history(task_id, now, history_actor, history_comment):
    try:
        from models import ActionType, TaskHistory, db
    except ImportError:  # pragma: no cover — 历史模型改名时的兜底
        return
    try:
        db.session.add(TaskHistory(
            task_id=task_id,
            action=ActionType.STATUS_CHANGED,
            field_name='status',
            old_value='IN_PROGRESS',
            new_value='TODO',
            changed_by=history_actor,
            comment=history_comment,
        ))
    except Exception:  # noqa: BLE001 — 单条历史失败不致命
        logger.exception("[LEASE_RECLAIM] history failed task=%s", task_id)


