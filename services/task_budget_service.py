"""任务级预算（软约束）：用量聚合、超支判定与 Agent 回报。

与 ``services/budget_service`` 的区别：
- ``budget_service`` 管**作用域硬上限**（agent/project/workspace 超限即停止派发）；
- 本服务管**单个任务的目标额度**（随 pull 下发给执行 Agent，让它自己收敛）。

用量数据源（按可信度排序）::

    tokens  : llm_call_metrics.total_tokens（daemon 每次真实引擎调用上报），
              与 Agent 回报值取较大者（两者都是"累计"语义，取 max 不会
              把同一消耗重复计算两次）
    seconds : agent_task_attempts 的 started_at→ended_at 累计，同样与
              Agent 回报值取较大者；attempt 在 pull 时即创建，单看 attempt
              会让「执行中」的实时值压过 Agent 的完整回报

Agent 主动回报走 ``POST /tasks/agent/<task_id>/budget-report``（见
``api/tasks/routes_agent_budget.py``），落到 tasks.budget_used_* 两列作为
累计口径；读侧与指标/attempt 聚合取 max，任何一侧数据更完整都不会被丢。
"""

from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import func

from models import AgentTaskAttempt, AgentTaskLease, LlmCallMetric, Task, TaskLog, TaskLogActorType, db

# budget_policy.on_overrun 允许值（与 task_work_routing.normalize_task_budget 一致）
OVERRUN_POLICIES = ('report', 'stop', 'ask')
DEFAULT_OVERRUN_POLICY = 'report'
UNDERFLOW_POLICIES = ('report', 'ask')
DEFAULT_UNDERFLOW_POLICY = 'report'

# 强制等级（BUDGET_CONTROL_DESIGN §2.5）：不允许静默降级
ENFORCEMENT_LEVELS = ('metered', 'enforced', 'observed', 'unverified')
DEFAULT_ENFORCEMENT = 'unverified'
# 「有强制」的等级：enforced 以上才算执行面真的拦住（observed 只能事后问责）
HARD_ENFORCEMENT_LEVELS = ('metered', 'enforced')

# budget 字段名（v2 结构）
BUDGET_MAX_FIELDS = ('tokens_max', 'time_seconds_max', 'cost_usd_max', 'turns_max')
BUDGET_MIN_FIELDS = ('tokens_min', 'time_seconds_min')


def _coerce_non_negative_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _hard_enforcement_default() -> bool:
    """平台是否具备执行面硬闸（hook 包 + 引擎参数）；部署开关可关闭。"""
    import os
    return os.environ.get('BUDGET_HARD_ENFORCEMENT_ENABLED', 'true').strip().lower() \
        not in ('0', 'false', 'off', 'no')


def metrics_tokens(task_id: int) -> int:
    """daemon 上报的 LLM 指标累计（含成功/失败/超时调用）。"""
    total = (
        db.session.query(func.coalesce(func.sum(LlmCallMetric.total_tokens), 0))
        .filter(LlmCallMetric.task_id == task_id)
        .scalar()
    )
    return int(total or 0)


def cost_usd_for_task(task_id: int) -> float:
    """任务累计成本（美元）：引擎上报的 total_cost_usd 汇总；无数据为 0。

    只有引擎给出可信成本时才非 0（Claude Code result 行的 total_cost_usd）；
    自建代理/第三方模型金额不可比，调用方应结合 enforcement 等级判断可信度。
    """
    total = (
        db.session.query(func.coalesce(func.sum(LlmCallMetric.cost_usd), 0.0))
        .filter(LlmCallMetric.task_id == task_id)
        .scalar()
    )
    try:
        return float(total or 0.0)
    except (TypeError, ValueError):
        return 0.0


def turns_for_task(task_id: int) -> int:
    """任务累计回合数：LLM 指标行的去重计数（每次引擎调用=一次 attempt 级记录）。

    引擎级 num_turns 若上报到指标行的 metadata 无法聚合时，以「调用次数」近似；
    精确回合数由 Agent 回报（budget_used_turns）兜底，两者取 max。
    """
    count = (
        db.session.query(func.count(LlmCallMetric.id))
        .filter(LlmCallMetric.task_id == task_id)
        .scalar()
    )
    return int(count or 0)


def attempts_seconds(task_id: int, now: Optional[datetime] = None) -> int:
    """任务 attempt 累计执行秒数。

    口径修正（LIVE 实测暴露的缺陷）：未结束的 attempt 只有在**真的在跑**时
    才以 now 截止。一个状态仍是 ACTIVE、但 started_at 远早于当前且没有心跳/
    租约支撑的陈旧行（进程崩溃/daemon 重启遗留），如果按 now 计算，会把
    「从未执行」的时间算进预算，导致任务几分钟就被判超支并被反复重派。
    判定方式：**逐 attempt 看它自己的 lease_id 是否仍是未过期活跃租约**。
    不能用「任务级只要有任意活跃租约」来判定——LIVE 实测（2026-12-16）踩到：
    被预算完成门 409 拒绝的提交、daemon 重连/崩溃遗留的未结束 attempt 会一直
    挂着（ended_at 永远为空）；下一个 attempt 的租约一出现，这些历史行就全部
    按 now 计时，几十秒内把任务判成「时长超支」，然后
    failed → REVIEW → 重派 → 又超支 → 无限循环（每轮 5s，实测 83 个 attempt）。
    其余未结束行按 0 计（宁少不多，平台兜底不能制造假超支）。
    """
    now = now or datetime.utcnow()
    rows = (
        db.session.query(
            AgentTaskAttempt.lease_id,
            AgentTaskAttempt.started_at,
            AgentTaskAttempt.ended_at,
        )
        .filter(
            AgentTaskAttempt.task_id == task_id,
            AgentTaskAttempt.started_at.isnot(None),
        )
        .limit(200)
        .all()
    )
    # 只有「租约仍然活跃且未过期」的 attempt 才算还在跑
    live_leases = {
        lease_id for (lease_id,) in (
            db.session.query(AgentTaskLease.lease_id)
            .filter(
                AgentTaskLease.task_id == task_id,
                AgentTaskLease.active.is_(True),
                AgentTaskLease.expires_at > now,
            )
            .all()
        )
    }
    total = 0.0
    for lease_id, started_at, ended_at in rows:
        if ended_at is None:
            # 未结束：仅当这个 attempt 自己的租约仍活跃时按 now 截止
            if lease_id not in live_leases:
                continue
            end = now
        else:
            end = ended_at
        total += max((end - started_at).total_seconds(), 0)
    return int(total)


def _budget_fields(task: Task) -> Dict[str, Any]:
    token_budget = getattr(task, 'token_budget', None)
    time_budget = getattr(task, 'time_budget_seconds', None)
    policy = getattr(task, 'budget_policy', None) or {}
    on_overrun = str(policy.get('on_overrun') or DEFAULT_OVERRUN_POLICY).strip().lower()
    if on_overrun not in OVERRUN_POLICIES:
        on_overrun = DEFAULT_OVERRUN_POLICY
    return {
        'token_budget': int(token_budget) if token_budget else None,
        'time_budget_seconds': int(time_budget) if time_budget else None,
        'on_overrun': on_overrun,
        'note': (str(policy.get('note'))[:500] if policy.get('note') else None),
    }


def _overrun(tokens_used: int, token_budget: Optional[int],
             seconds_used: int, time_budget: Optional[int]) -> Dict[str, Any]:
    overrun_tokens = max(0, tokens_used - token_budget) if token_budget else 0
    overrun_seconds = max(0, seconds_used - time_budget) if time_budget else 0
    return {
        'overrun': bool(overrun_tokens or overrun_seconds),
        'overrun_tokens': overrun_tokens,
        'overrun_seconds': overrun_seconds,
    }


def get_task_budget_status(task: Task, now: Optional[datetime] = None,
                           *, hard_capable: bool = False,
                           metered: bool = False) -> Dict[str, Any]:
    """任务预算视图（兼容旧字段 + v2 统一视图）。

    旧字段（token_budget / time_budget_seconds / used.tokens / overrun_*）保持不变，
    新增 v2 结构（limits / enforcement / underflow / usage_ratio 全维度），
    供前端、Agent 与治理看板共用同一份事实（BUDGET_CONTROL_DESIGN §2.4）。

    ``hard_capable`` 缺省按部署开关推断：调用方传 None 表示「按平台配置」，
    显式传 False 用于模拟不具备硬闸的部署（测试/私有化）。
    """
    if hard_capable is None:
        hard_capable = _hard_enforcement_default()
    from .task_budget_compiler import compile_for_task

    fields = _budget_fields(task)
    token_budget = fields['token_budget']
    time_budget = fields['time_budget_seconds']

    compiled = compile_for_task(task, hard_capable=hard_capable, metered=metered, now=now)
    # 旧三列与 v2 可能不同步（存量任务只写了旧列）：以编译结果为准
    token_budget = token_budget or compiled['limits']['tokens']['max']
    time_budget = time_budget or compiled['limits']['time_seconds']['max']

    tokens_used = compiled['used']['tokens']
    seconds_used = compiled['used']['seconds']

    summary = {
        'has_budget': bool(compiled['has_budget']),
        # ── 旧字段（保持向后兼容） ──
        'token_budget': token_budget,
        'time_budget_seconds': time_budget,
        'on_overrun': fields['on_overrun'] if fields['on_overrun'] != DEFAULT_OVERRUN_POLICY
        else compiled['on_overrun'],
        'note': fields['note'] or compiled['note'],
        'used': {
            'tokens': tokens_used,
            'seconds': seconds_used,
            'cost_usd': compiled['used']['cost_usd'],
            'turns': compiled['used']['turns'],
        },
        'remaining': {
            'tokens': compiled['remaining'].get('tokens'),
            'seconds': compiled['remaining'].get('time_seconds'),
            'cost_usd': compiled['remaining'].get('cost_usd'),
            'turns': compiled['remaining'].get('turns'),
        },
        'usage_ratio': {
            'tokens': compiled['usage_ratio'].get('tokens'),
            'seconds': compiled['usage_ratio'].get('time_seconds'),
        },
        # ── v2 统一视图 ──
        'enforcement': compiled['enforcement'],
        'enforcement_requested': compiled['enforcement_requested'],
        'degraded': compiled['degraded'],
        'degraded_reason': compiled['degraded_reason'],
        'limits': compiled['limits'],
        'overrun_dimensions': compiled['overrun_dimensions'],
        'underflow': compiled['underflow'],
        'underflow_dimensions': compiled['underflow_dimensions'],
    }
    summary.update(_overrun(tokens_used, token_budget, seconds_used, time_budget))
    return summary


def record_budget_report(task: Task, agent, tokens_used: int, seconds_used: int,
                         note: Optional[str] = None, *, cost_usd: float = 0.0,
                         turns: int = 0) -> Dict[str, Any]:
    """Agent 回报本次执行用量：累计到 tasks.budget_used_*，写任务日志与审计。

    返回与 GET 视图同构的状态（含本次上报的 ``tokens_used``/``seconds_used``），
    便于 Agent 立即知道是否超支。
    """
    tokens_delta = _coerce_non_negative_int(tokens_used)
    seconds_delta = _coerce_non_negative_int(seconds_used)
    # 累计回报：Agent 每次提交只知道自己这次的用量，平台负责汇总
    task.budget_used_tokens = _coerce_non_negative_int(
        getattr(task, 'budget_used_tokens', None)) + tokens_delta
    task.budget_used_seconds = _coerce_non_negative_int(
        getattr(task, 'budget_used_seconds', None)) + seconds_delta
    try:
        cost_delta = max(0.0, float(cost_usd or 0.0))
    except (TypeError, ValueError):
        cost_delta = 0.0
    if cost_delta:
        task.budget_used_cost_usd = float(getattr(task, 'budget_used_cost_usd', None) or 0.0) + cost_delta
    turns_delta = _coerce_non_negative_int(turns)
    if turns_delta:
        task.budget_used_turns = _coerce_non_negative_int(
            getattr(task, 'budget_used_turns', None)) + turns_delta

    status = get_task_budget_status(task)

    # actor 既可能是 Agent（runtime 路径，有 workspace_id），也可能是 User
    # （MCP 路径）；审计要求 workspace_id，统一从任务所属项目解析。
    actor_agent_id = getattr(agent, 'id', None) if hasattr(agent, 'workspace_id') else None
    workspace_id = getattr(agent, 'workspace_id', None)
    if not workspace_id:
        project = getattr(task, 'project', None)
        workspace_id = getattr(project, 'organization_id', None)
    if workspace_id is None:
        raise ValueError('cannot resolve workspace_id for task budget report')

    label = '预算超支' if status['overrun'] else '预算使用'
    message = (
        f"{label}: tokens={status['used']['tokens']}"
        + (f"/{status['token_budget']}" if status['token_budget'] else "")
        + f", 用时={status['used']['seconds']}s"
        + (f"/{status['time_budget_seconds']}s" if status['time_budget_seconds'] else "")
        + (f" · 本次上报 +{tokens_delta} tokens / +{seconds_delta}s" if (tokens_delta or seconds_delta) else "")
        + (f" · {note}" if note else "")
    )
    db.session.add(TaskLog(
        task_id=task.id,
        actor_type=TaskLogActorType.AGENT,
        actor_agent_id=actor_agent_id,
        content=message,
        content_type='text',
        created_by=f'agent:{actor_agent_id}' if actor_agent_id else 'user:budget-report',
    ))

    # 审计载荷交给调用方（api 层）落地：services 层不得 import api（分层棘轮）。
    status['audit'] = {
        'event_type': 'task.budget_reported',
        'actor_type': 'agent' if actor_agent_id else 'user',
        'actor_id': actor_agent_id or getattr(agent, 'id', 0),
        'target_type': 'task',
        'target_id': task.id,
        'workspace_id': workspace_id,
        'payload': {**status, 'reported': {'tokens': tokens_delta, 'seconds': seconds_delta}},
        'risk_score': 20 if status['overrun'] else 0,
    }
    return status


def workspace_budget_metrics(workspace_id: int, now=None) -> Dict[str, Any]:
    """工作区预算治理指标（BUDGET_CONTROL_DESIGN §5 P3 / 护栏「0 静默超支」）。

    聚合工作区内**设置了任务预算**的任务：
    - tasks_with_budget / overran / underflow 任务数；
    - avg_usage_ratio：tokens 用量的分布（仅计有 tokens_max 的任务）；
    - enforcement 分布：metered/enforced/observed/unverified 各多少——
      让人看见「哪些任务的预算只是事后可观测」。
    """
    from models import Project

    now = now or datetime.utcnow()
    project_ids = [row[0] for row in db.session.query(Project.id).filter_by(
        organization_id=int(workspace_id)).limit(5000).all()]
    if not project_ids:
        return {
            'tasks_with_budget': 0, 'overran': 0, 'underflow': 0,
            'avg_usage_ratio': None, 'enforcement': {}, 'sampled': 0,
        }
    tasks = (
        Task.query
        .filter(Task.project_id.in_(project_ids))
        .filter(Task.budget.isnot(None))
        .limit(2000)
        .all()
    )
    overran = underflow = 0
    ratio_sum = 0.0
    ratio_count = 0
    enforcement_counts: Dict[str, int] = {}
    for task in tasks:
        try:
            status = get_task_budget_status(task, now=now)
        except Exception:  # noqa: BLE001 - 单个任务聚合失败不拖垮整体指标
            continue
        if status.get('overrun'):
            overran += 1
        if status.get('underflow'):
            underflow += 1
        ratio = (status.get('usage_ratio') or {}).get('tokens')
        if ratio is not None:
            ratio_sum += float(ratio)
            ratio_count += 1
        # 指标统计「实际生效的等级」；被降级的会在 degraded 里可见
        level = status.get('enforcement') or 'unverified'
        enforcement_counts[level] = enforcement_counts.get(level, 0) + 1
        if status.get('degraded'):
            degraded = enforcement_counts.setdefault('degraded', 0)
            enforcement_counts['degraded'] = degraded + 1
    return {
        'tasks_with_budget': len(tasks),
        'overran': overran,
        'underflow': underflow,
        'avg_usage_ratio': round(ratio_sum / ratio_count, 4) if ratio_count else None,
        'enforcement': enforcement_counts,
        'sampled': len(tasks),
        'generated_at': now.isoformat(),
    }
