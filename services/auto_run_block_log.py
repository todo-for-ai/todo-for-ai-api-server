"""自动干活派发阻断的持久化记录。

为什么需要：派发被挡下时（工作窗口外 / 工作区并发上限 / token 额度熔断 /
预算超限 / 离线 / 授权范围外 / 意愿关闭），历史实现只在 logger 里打一行
`runtime.auto_assign_*_skipped`。用户侧完全看不见「开了自动干活为什么没干活」，
只能猜。本模块把阻断落进已有的 `agent_activity_events` 表（workspace + agent +
occurred_at 都有索引，payload 是 JSON），供 `GET /workspaces/<wid>/auto-run/overview`
读出最近一次阻断并原样展示。

设计约束：
- **不新建表**：`agent_activity_events` 已在所有环境存在（2026-03 迁移），
  复用免迁移、免灰度顺序依赖。
- **不调用 `write_agent_audit`**：它内部会探测 `agent_activity_events` 是否存在，
  在没有 request context / 同 session 未提交行时可能触发 savepoint 回滚
  （见记忆 write-agent-audit-rolls-back-session）。这里直接构造模型写库。
- **失败不抛**：阻断记录是观测手段，绝不能因为它让派发/建任务失败。
- **节流**：runtime 每几秒轮询一次 pull，若不节流，一个关闭了自动干活的 Agent
  一天能写十几万条事件。默认 5 分钟内同 (agent, gate, task) 只写一条；
  节流靠先查最近一条再决定，查询走 `(workspace_id, agent_id, occurred_at)` 索引。
"""
from datetime import datetime, timedelta

from models import AgentActivityEvent, db

# 事件类型：`dispatch.blocked` 表示「这一轮派发尝试被某道门挡下」。
DISPATCH_BLOCKED_EVENT = 'dispatch.blocked'

# 来源标记，便于 overview 只取「自动派发路径」写的事件。
DISPATCH_BLOCKED_SOURCE = 'auto_run'

# 同一 (agent, gate, task) 的重复阻断在这个窗口内只记一条。
DEDUP_WINDOW_SECONDS = 300

# 阻断门的中文标签（前端直接展示，避免前端再维护一份字典）。
GATE_LABELS = {
    'project_scope': '不在授权项目范围',
    'offline': 'Agent 离线',
    'working_window': '不在工作时间区间',
    'quota_blocked': 'LLM 额度/计费耗尽',
    'budget': '预算超限',
    'capacity': '工作区同时干活 Agent 数达上限',
    'auto_run_disabled': '自动干活开关已关闭',
    'no_eligible_agent': '工作区内没有可派发的 Agent',
}

# 门 → 用户能采取的动作提示。
GATE_HINTS = {
    'project_scope': '把该任务所在项目加入该 Agent 的授权项目，或改用别的 Agent 执行。',
    'offline': '让 Agent 恢复在线（启动运行时或心跳），任务会在它上线后被领取。',
    'working_window': '调整该 Agent 的工作时间区间，或等窗口打开后自动领取。',
    'quota_blocked': '为 Agent 的 LLM API 充值/更换可用 key，然后复跑。',
    'budget': '在预算页调高额度或处理待审批的超限请求。',
    'capacity': '等工作区中其他 Agent 的租约到期，或调高「同时干活 Agent 数」上限。',
    'auto_run_disabled': '在 Agent 运行配置里打开「自动干活」（auto_run_enabled）。',
    'no_eligible_agent': '为该工作区启用至少一个 Runner（runner_enabled）且状态为 ACTIVE 的 Agent。',
}


def record_dispatch_blocked(*, workspace_id, agent_id=None, gate=None, task_id=None,
                            project_id=None, detail=None, now=None):
    """记录一次派发阻断；永不抛出，返回是否真的写入。

    - workspace_id 必填（事件表按工作区索引）；缺失则直接跳过；
    - gate 取 GATE_LABELS 的键之一，未知值原样保留（payload 里也带原文）；
    - project_id 已知就传（省一次查库），未知再按 task_id 派生；
    - 节流：同 agent+gate+task 在 DEDUP_WINDOW_SECONDS 内已有记录则跳过。
    """
    if workspace_id is None:
        return False
    gate_key = str(gate or 'unknown').strip() or 'unknown'
    try:
        workspace_id_int = int(workspace_id)
    except (TypeError, ValueError):
        return False

    now = now or datetime.utcnow()

    try:
        if _recent_duplicate(workspace_id_int, agent_id, gate_key, task_id, now):
            return False
    except Exception:  # noqa: BLE001 — 节流查询失败就退化成「照常写入」
        pass

    label = GATE_LABELS.get(gate_key, gate_key)
    hint = GATE_HINTS.get(gate_key, '')
    summary = f'自动干活派发被挡下：{label}'
    if agent_id:
        summary += f'（Agent #{agent_id}）'

    payload = {
        'gate': gate_key,
        'gate_label': label,
        'hint': hint,
        'blocked': True,
    }
    if agent_id is not None:
        payload['agent_id'] = int(agent_id)
    if task_id is not None:
        payload['task_id'] = int(task_id)
    if detail:
        payload['detail'] = detail

    resolved_project_id = project_id if project_id is not None else _project_of(task_id)
    try:
        event = AgentActivityEvent(
            workspace_id=workspace_id_int,
            agent_id=int(agent_id) if agent_id is not None else None,
            source=DISPATCH_BLOCKED_SOURCE,
            event_type=DISPATCH_BLOCKED_EVENT,
            level='warn',
            message=summary[:512],
            payload=payload,
            occurred_at=now,
            task_id=int(task_id) if task_id is not None else None,
            project_id=resolved_project_id,
            actor_type='system',
            actor_id='auto_run_dispatch',
            target_type='agent' if agent_id is not None else 'workspace',
            target_id=str(agent_id) if agent_id is not None else str(workspace_id_int),
        )
        # 用 savepoint 隔离：写入失败只回滚这条观测记录，绝不连带回滚调用方
        # 同一个 session 里未提交的业务行（如预算超限的 interaction 事件）。
        with db.session.begin_nested():
            db.session.add(event)
        db.session.commit()
        return True
    except Exception:  # noqa: BLE001 — 观测记录失败绝不能影响派发
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def _project_of(task_id):
    """按 task_id 派生 project_id（overview 要按项目过滤时用得到）。"""
    if not task_id:
        return None
    try:
        from models import Task
        row = db.session.query(Task.project_id).filter(Task.id == int(task_id)).first()
        return int(row[0]) if row and row[0] is not None else None
    except Exception:  # noqa: BLE001
        return None


def _recent_duplicate(workspace_id, agent_id, gate, task_id, now):
    """同 (agent, gate, task) 在节流窗口内是否已有一条。"""
    since = now - timedelta(seconds=DEDUP_WINDOW_SECONDS)
    query = AgentActivityEvent.query.filter(
        AgentActivityEvent.workspace_id == workspace_id,
        AgentActivityEvent.source == DISPATCH_BLOCKED_SOURCE,
        AgentActivityEvent.event_type == DISPATCH_BLOCKED_EVENT,
        AgentActivityEvent.occurred_at >= since,
    )
    if agent_id is None:
        query = query.filter(AgentActivityEvent.agent_id.is_(None))
    else:
        query = query.filter(AgentActivityEvent.agent_id == int(agent_id))
    if task_id is None:
        query = query.filter(AgentActivityEvent.task_id.is_(None))
    else:
        query = query.filter(AgentActivityEvent.task_id == int(task_id))
    # gate 存在 JSON payload 里，跨 MySQL/SQLite 的 JSON 查询可移植性差，
    # 这里用一个窄时间窗取候选，再在 Python 侧比对 gate（顺便兼容损坏 payload）。
    for row in query.order_by(AgentActivityEvent.occurred_at.desc()).limit(20).all():
        payload = row.payload if isinstance(row.payload, dict) else {}
        if str(payload.get('gate') or '') == gate:
            return True
    return False
