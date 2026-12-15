"""
预算校验服务（P2.6 + BUDGET_CONTROL_DESIGN §1.2 G5）

任务派发（agent_runtime_pull）、AgentRun 创建（agent_trigger_engine）、
目标循环派发（goal_loop/dispatch）与 auto_assign 路径强制校验 Budget 上限；
超限写入 interaction_request 审批事件（budget_exceeded）并审计。事件为
「未决」时幂等不重复告警；事件被裁决后同周期再次超限会重新告警——
工作区预算周期性超支不应一次之后就永久静默。

用量数据源（G5 修复后）::

    tokens / cost_usd / num_turns : llm_call_metrics（daemon 每次引擎真实调用
        上报，按 workspace_id + agent_id/task_id 归属）。**这是 runtime 引擎
        消耗的唯一可信来源**；ai_request_logs 只覆盖平台内 AI 功能。
    duration_minutes : agent_task_attempts 与 agent_runs 行级累计。
        runtime pull 路径建 attempt、不建 AgentRun——此前只按 agent_runs
        聚合会让 runtime Agent 的时长预算永远为 0（G5 缺口）。
    concurrent : 未过期的活跃租约数（即时值，不受周期影响）。
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import func

import structlog

from models import (
    AgentRun,
    AgentRunState,
    AgentTaskAttempt,
    AgentTaskEvent,
    AgentTaskLease,
    AIRequestLog,
    Budget,
    LlmCallMetric,
    Organization,
    OrganizationMember,
    db,
)

INTERACTION_REQUEST_EVENT_TYPE = 'interaction_request'

# Budget.resource -> AgentRunState 汇总策略
CONCURRENT_STATES = (AgentRunState.QUEUED.value, AgentRunState.LEASED.value, AgentRunState.RUNNING.value)

logger = structlog.get_logger()

# cost_usd 预算的存储单位：Budget.limit_value 是整数列，存「分」（1/100 美元）。
# API 面始终用美元（允许小数），转换只发生在存储层与比较层，前端零改动。
COST_LIMIT_CENTS_PER_DOLLAR = 100


def limit_in_usage_units(budget: Budget) -> float:
    """把存储的 limit_value 转成「与 get_usage().used 同一单位」。

    cost_usd：存储是分、用量是美元 → limit/100；
    其它资源：原值。
    """
    value = budget.limit_value
    if budget.resource == 'cost_usd':
        try:
            return float(value) / COST_LIMIT_CENTS_PER_DOLLAR
        except (TypeError, ValueError):
            return 0.0
    return value


def store_limit_from_usage_units(resource: str, value) -> int:
    """API 收到的「美元/整数」→ 存储值。

    cost_usd 收美元（可小数）→ 存分（最小 1 分）；其它资源按正整数。
    非法值抛 ValueError，由调用方转 400。
    """
    if resource == 'cost_usd':
        usd = float(value)
        if usd <= 0:
            raise ValueError('limit_value must be a positive number')
        return max(1, int(round(usd * COST_LIMIT_CENTS_PER_DOLLAR)))
    parsed = int(value)
    if parsed <= 0:
        raise ValueError('limit_value must be a positive integer')
    return parsed


def period_start(period: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """计算周期窗口起点；total 返回 None（不限）。"""
    now = now or datetime.utcnow()
    if period == 'total':
        return None
    if period == 'daily':
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'weekly':
        monday = now - timedelta(days=now.weekday())
        return monday.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'monthly':
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return None


def _token_usage(workspace_id: int, start: Optional[datetime]) -> int:
    """workspace 级 Token 用量（平台内 AI 功能口径）：AIRequestLog 累计。

    保留给平台自身调用（任务助理/复杂度评估/OpenAI 兼容）的审计与展示；
    runtime 引擎消耗走 runtime_metric_usage（llm_call_metrics）。
    """
    org = db.session.get(Organization, workspace_id) if workspace_id else None
    member_ids = [
        row[0] for row in db.session.query(OrganizationMember.user_id).filter_by(
            organization_id=workspace_id
        ).all()
    ] if workspace_id else []
    if org and org.owner_id and org.owner_id not in member_ids:
        member_ids.append(org.owner_id)
    query = db.session.query(func.coalesce(func.sum(AIRequestLog.total_tokens), 0))
    if member_ids:
        query = query.filter(AIRequestLog.user_id.in_(member_ids))
    else:
        return 0
    if start:
        query = query.filter(AIRequestLog.created_at >= start)
    return int(query.scalar() or 0)


def _runtime_metric_scalar(resource: str):
    """resource → llm_call_metrics 聚合表达式；不支持则返回 None。"""
    return {
        'tokens': func.coalesce(func.sum(LlmCallMetric.total_tokens), 0),
        'cost_usd': func.coalesce(func.sum(LlmCallMetric.cost_usd), 0.0),
        'num_turns': func.coalesce(func.sum(LlmCallMetric.num_turns), 0),
    }.get(resource)


def _metric_scope_filter(query, budget: Budget):
    """按预算作用域给 llm_call_metrics 查询加过滤；project 级用项目任务集合。"""
    query = query.filter(LlmCallMetric.workspace_id == budget.workspace_id)
    if budget.scope_type == 'agent' and budget.agent_id:
        return query.filter(LlmCallMetric.agent_id == budget.agent_id)
    if budget.scope_type == 'project' and budget.project_id:
        from models import Task
        task_ids = [row[0] for row in db.session.query(Task.id).filter_by(
            project_id=budget.project_id).limit(5000).all()]
        if not task_ids:
            return None
        return query.filter(LlmCallMetric.task_id.in_(task_ids))
    return query


def runtime_metric_usage(budget: Budget, start: Optional[datetime]) -> Dict[str, Any]:
    """runtime 引擎累计（llm_call_metrics）——tokens/cost_usd/num_turns 口径。"""
    scalar = _runtime_metric_scalar(budget.resource)
    if scalar is None:
        return {'used': 0, 'not_tracked': True}
    base = db.session.query(scalar)
    scoped = _metric_scope_filter(base, budget)
    if scoped is None:
        return {'used': 0, 'not_tracked': False}
    if start:
        scoped = scoped.filter(LlmCallMetric.created_at >= start)
    value = scoped.scalar()
    if budget.resource == 'cost_usd':
        try:
            return {'used': float(value or 0.0), 'not_tracked': False}
        except (TypeError, ValueError):
            return {'used': 0.0, 'not_tracked': True}
    return {'used': int(value or 0), 'not_tracked': False}


def _attempt_seconds(workspace_id: int, start: Optional[datetime], budget: Budget,
                     now: datetime) -> float:
    """runtime 执行时长：agent_task_attempts 行级累计（与任务预算同一口径）。

    未结束的 attempt 只有在对应任务仍有活跃租约时才计至 now——陈旧 ACTIVE
    行（daemon 崩溃遗留）不得计时，否则会造成「假超支」。
    """
    query = db.session.query(
        AgentTaskAttempt.task_id, AgentTaskAttempt.started_at, AgentTaskAttempt.ended_at,
    ).filter(
        AgentTaskAttempt.workspace_id == workspace_id,
        AgentTaskAttempt.started_at.isnot(None),
    )
    if budget.scope_type == 'agent' and budget.agent_id:
        query = query.filter(AgentTaskAttempt.agent_id == budget.agent_id)
    rows = query.limit(2000).all()
    live_task_ids = {
        row[0] for row in db.session.query(AgentTaskLease.task_id).filter(
            AgentTaskLease.workspace_id == workspace_id,
            AgentTaskLease.active.is_(True),
            AgentTaskLease.expires_at > now,
        ).all()
    }
    total = 0.0
    for task_id, started_at, ended_at in rows:
        if start and started_at < start:
            continue
        if ended_at is None:
            if task_id not in live_task_ids:
                continue
            end = now
        else:
            end = ended_at
        total += max((end - started_at).total_seconds(), 0)
    return total


def _agent_run_seconds(workspace_id: int, start: Optional[datetime], budget: Budget) -> float:
    """驱动引擎（GoalLoop/AgentRun）执行时长：agent_runs 行级累计。"""
    rows = (
        db.session.query(AgentRun.started_at, AgentRun.ended_at)
        .filter(
            AgentRun.workspace_id == workspace_id,
            AgentRun.started_at.isnot(None),
            AgentRun.ended_at.isnot(None),
        )
    )
    if budget.scope_type == 'agent' and budget.agent_id:
        rows = rows.filter(AgentRun.agent_id == budget.agent_id)
    if start:
        rows = rows.filter(AgentRun.started_at >= start)
    return sum(
        max((e - s_).total_seconds(), 0)
        for s_, e in rows.limit(500).all()
    )


def get_usage(budget: Budget, now: Optional[datetime] = None) -> Dict[str, Any]:
    """计算单个预算的当前用量。返回 {used, not_tracked}。"""
    now = now or datetime.utcnow()
    start = period_start(budget.period, now)

    if budget.resource in ('tokens', 'cost_usd', 'num_turns'):
        # G5 修复：runtime 引擎真实消耗（llm_call_metrics）优先；同时保留平台
        # 内 AI 功能口径（ai_request_logs）——两套调用都算「这个工作区花了多少」，
        # 取两者之和。此前只认 ai_request_logs，runtime 的消耗根本看不到。
        runtime = runtime_metric_usage(budget, start)
        if runtime.get('not_tracked'):
            runtime_used = 0.0
        else:
            runtime_used = float(runtime['used'])
        platform_used = 0.0
        if budget.resource == 'tokens':
            platform_used = float(_token_usage(budget.workspace_id, start))
        used = runtime_used + platform_used
        if budget.resource == 'cost_usd':
            return {'used': used, 'not_tracked': False}
        return {'used': int(used), 'not_tracked': False}

    if budget.resource == 'duration_minutes':
        # G5 修复：加上 attempts（runtime pull 路径的唯一时长来源）
        seconds = _attempt_seconds(budget.workspace_id, start, budget, now)
        seconds += _agent_run_seconds(budget.workspace_id, start, budget)
        return {'used': int(seconds // 60), 'not_tracked': False}

    if budget.resource == 'concurrent':
        # 「在岗」语义与 active_agent_count 对齐：只统计未过期的活跃租约——
        # 过期未释放的陈旧租约不应永久占用预算额度
        query = db.session.query(func.count(AgentTaskLease.id)).filter(
            AgentTaskLease.workspace_id == budget.workspace_id,
            AgentTaskLease.active.is_(True),
            AgentTaskLease.expires_at > now,
        )
        if budget.scope_type == 'agent' and budget.agent_id:
            query = query.filter(AgentTaskLease.agent_id == budget.agent_id)
        return {'used': int(query.scalar() or 0), 'not_tracked': False}

    return {'used': 0, 'not_tracked': True}


def _applicable_budgets(workspace_id: int, agent_id: Optional[int], project_id: Optional[int]):
    query = Budget.query.filter_by(workspace_id=workspace_id, is_active=True)
    conditions = [Budget.scope_type == 'workspace']
    if agent_id:
        conditions.append(
            (Budget.scope_type == 'agent') & (Budget.agent_id == agent_id)
        )
    if project_id:
        conditions.append(
            (Budget.scope_type == 'project') & (Budget.project_id == project_id)
        )
    from sqlalchemy import or_
    return query.filter(or_(*conditions)).all()


def check_budgets(workspace_id: int, agent_id: Optional[int] = None,
                  project_id: Optional[int] = None, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """校验 workspace/agent/project 三个维度适用的全部预算。

    返回超限列表：[{budget_id, scope_type, resource, period, limit, used}]。
    """
    violations = []
    for budget in _applicable_budgets(workspace_id, agent_id, project_id):
        usage = get_usage(budget, now=now)
        if usage.get('not_tracked'):
            continue
        # cost_usd 存储单位是「分」、用量是美元，必须先归一化再比较。
        limit = limit_in_usage_units(budget)
        used_value = usage['used']
        try:
            hit = float(used_value) >= float(limit)
        except (TypeError, ValueError):
            hit = used_value >= limit
        if hit:
            violations.append({
                'budget_id': budget.id,
                'scope_type': budget.scope_type,
                'resource': budget.resource,
                'period': budget.period,
                'limit': limit,
                'used': used_value,
            })
    return violations


def _has_pending_budget_event(workspace_id: int, budget_id: int) -> bool:
    """同一预算是否已有未决（pending_approval）超限事件（幂等告警）。

    只对「未决」幂等：事件被裁决（approved/rejected/任何非 pending 状态）后
    再超限应重新告警——此前只看「是否存在过 pending 事件」，一旦告警过就
    永久静默，周期性超支（daily/monthly 预算）第二周期起人完全看不到。
    """
    rows = (
        AgentTaskEvent.query
        .filter(
            AgentTaskEvent.workspace_id == workspace_id,
            AgentTaskEvent.event_type == INTERACTION_REQUEST_EVENT_TYPE,
        )
        .order_by(AgentTaskEvent.id.desc())
        .limit(100)
        .all()
    )
    for row in rows:
        payload = row.payload or {}
        if (
            payload.get('interaction_type') == 'budget_exceeded'
            and payload.get('budget_id') == budget_id
            and payload.get('status') == 'pending_approval'
        ):
            return True
    return False


def raise_budget_exceeded(workspace_id: int, violations: List[Dict[str, Any]],
                          context: Optional[Dict[str, Any]] = None) -> List[str]:
    """为每个超限预算写入 interaction_request 事件（幂等）+ 审计。

    返回本次新建的 interaction_id 列表。
    """
    import uuid
    from datetime import datetime as dt

    from api.agent_common import write_agent_audit

    created = []
    context = context or {}
    now = dt.utcnow()
    task_id = context.get('task_id')
    if not task_id:
        raise ValueError('budget exceeded events require a task_id (AgentTaskEvent FK)')
    for violation in violations:
        budget_id = violation.get('budget_id')
        if _has_pending_budget_event(workspace_id, budget_id):
            continue

        interaction_id = f"budg-{uuid.uuid4().hex[:12]}"
        payload = {
            'interaction_id': interaction_id,
            'interaction_type': 'budget_exceeded',
            'status': 'pending_approval',
            'budget_id': budget_id,
            'resource': violation.get('resource'),
            'period': violation.get('period'),
            'limit': violation.get('limit'),
            'used': violation.get('used'),
            'scope_type': violation.get('scope_type'),
            'governance': {'requires_approval': True, 'risk_tier': 'high'},
            'context': context,
            'requested_at': now.isoformat(),
        }
        event = AgentTaskEvent(
            task_id=int(task_id),
            attempt_id='',
            agent_id=context.get('agent_id'),
            workspace_id=int(workspace_id),
            event_type=INTERACTION_REQUEST_EVENT_TYPE,
            seq=1,
            event_timestamp=now,
            payload=payload,
            message=f"budget exceeded {interaction_id} {violation.get('resource')} "
                    f"{violation.get('used')}/{violation.get('limit')}",
            created_by='system:budget',
        )
        db.session.add(event)
        # 幂等窗依赖事件已落库：write_agent_audit 内部 inspect(has_table) 会
        # 在单连接池（SQLite StaticPool）下触发 BEGIN/ROLLBACK，把同事务里
        # 尚未提交的事件一起回滚。先提交事件，再写审计，二者互不牵连。
        db.session.commit()
        try:
            # write_agent_audit 读取请求头；触发引擎等非请求上下文下降级为日志
            write_agent_audit(
                event_type='budget.exceeded',
                actor_type='system',
                actor_id=0,
                target_type='budget',
                target_id=budget_id,
                workspace_id=workspace_id,
                payload={**violation, 'task_id': int(task_id)},
                risk_score=30,
            )
        except RuntimeError:
            logger.warning("budget.exceeded_audit_no_request_context", violation=violation)
        created.append(interaction_id)
    if created:
        # 审计写入的剩余变更统一提交（事件本身已在循环内逐条提交）
        db.session.commit()
    return created
