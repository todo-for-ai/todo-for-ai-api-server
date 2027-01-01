"""自动干活概览（只读）：谁在自动干活、每次派发被哪道门挡下。

背景：`Agent.auto_run_enabled` 打开后，新 todo 会由 `auto_assign_task`（推送）
与 `/agent/tasks/pull`（拉取）两条路径自动领取。被判不派发时，历史实现只在
logger 里留一行 `runtime.auto_assign_*_skipped`，用户侧完全看不见原因，
常见困惑是「我开了自动干活，为什么任务还躺在 TODO」。

本接口把三件事一次说清：
1. 哪些 Agent 开着自动干活、各自手里有几个活跃租约（真在干活 vs 空转）；
2. 每个 Agent 最近一次派发失败的原因（来自 `agent_activity_events` 的
   `dispatch.blocked` 事件，含可读标签与下一步动作）；
3. 孤儿任务数：状态 IN_PROGRESS 但没有任何活跃租约——典型卡死形态
   （runtime 崩了 / 租约过期未回收），是「看起来在干其实没人干」的信号。

鉴权：workspace 级读权限（`ensure_workspace_access`），与其它 workspace 只读
接口一致；不要求 owner/admin。
"""

from datetime import datetime

from models import (
    Agent,
    AgentActivityEvent,
    AgentTaskLease,
    Project,
    Task,
    TaskStatus,
    db,
)
from core.auth import unified_auth_required, get_current_user

from ..base import ApiResponse
from ..agent_common import ensure_workspace_access, get_workspace_or_404
from services.agent_presence import agent_presence
from services.auto_run_block_log import (
    DISPATCH_BLOCKED_EVENT,
    DISPATCH_BLOCKED_SOURCE,
)
from services.workspace_runtime_policy import agent_active_lease_count

from . import agent_automation_bp

# 孤儿任务最多列这么多条，其余只给总数（前端用于「点进去看」）。
ORPHAN_ITEM_LIMIT = 20


def _serialize_block(row):
    """把一条 dispatch.blocked 事件序列化成前端可直接展示的结构。"""
    payload = row.payload if isinstance(row.payload, dict) else {}
    return {
        'gate': payload.get('gate'),
        'gate_label': payload.get('gate_label') or payload.get('gate'),
        'hint': payload.get('hint') or '',
        'detail': payload.get('detail') or {},
        'task_id': row.task_id,
        'project_id': row.project_id,
        'agent_id': row.agent_id,
        'occurred_at': row.occurred_at.isoformat() if row.occurred_at else None,
    }


def _latest_block(workspace_id, agent_id=None):
    query = AgentActivityEvent.query.filter(
        AgentActivityEvent.workspace_id == workspace_id,
        AgentActivityEvent.source == DISPATCH_BLOCKED_SOURCE,
        AgentActivityEvent.event_type == DISPATCH_BLOCKED_EVENT,
    )
    if agent_id is None:
        query = query.filter(AgentActivityEvent.agent_id.is_(None))
    else:
        query = query.filter(AgentActivityEvent.agent_id == int(agent_id))
    row = query.order_by(AgentActivityEvent.occurred_at.desc(),
                         AgentActivityEvent.id.desc()).first()
    return _serialize_block(row) if row else None


def _workspace_project_ids(workspace_id):
    rows = (
        db.session.query(Project.id)
        .filter(Project.organization_id == workspace_id)
        .all()
    )
    return [int(r[0]) for r in rows]


def _orphan_todos(workspace_id, project_ids):
    """IN_PROGRESS 的 AI 任务里，没有任何未过期活跃租约的那些。

    「孤儿」= 状态显示正在做，但没人持有租约：runtime 崩了、租约过期未被
    `reclaim_expired_leases` 回收、或人工把任务直接改成 IN_PROGRESS 没经过派发。
    这类任务不会再被 pull 领走（pull 候选含 IN_PROGRESS，但会被活跃租约过滤
    之外的其他门影响），用户必须先知道它们存在。
    """
    if not project_ids:
        return {'count': 0, 'items': []}

    now = datetime.utcnow()
    leased_subquery = (
        db.session.query(AgentTaskLease.task_id)
        .filter(
            AgentTaskLease.active.is_(True),
            AgentTaskLease.expires_at > now,
        )
        .subquery()
    )
    query = (
        db.session.query(Task.id, Task.title, Task.project_id)
        .outerjoin(leased_subquery, leased_subquery.c.task_id == Task.id)
        .filter(
            Task.project_id.in_(project_ids),
            Task.status == TaskStatus.IN_PROGRESS,
            Task.is_ai_task.is_(True),
            leased_subquery.c.task_id.is_(None),
        )
    )
    total = query.count()
    rows = query.order_by(Task.updated_at.desc(), Task.id.desc()).limit(ORPHAN_ITEM_LIMIT).all()
    return {
        'count': total,
        'items': [
            {'task_id': int(r[0]), 'title': r[1], 'project_id': int(r[2]) if r[2] else None}
            for r in rows
        ],
    }


@agent_automation_bp.route('/workspaces/<int:workspace_id>/auto-run/overview', methods=['GET'])
@unified_auth_required
def get_auto_run_overview(workspace_id):
    user = get_current_user()
    workspace, err = get_workspace_or_404(workspace_id)
    if err:
        return err
    access_err = ensure_workspace_access(user, workspace)
    if access_err:
        return access_err

    agents = (
        Agent.query.filter(
            Agent.workspace_id == workspace_id,
            Agent.auto_run_enabled.is_(True),
        )
        .order_by(Agent.id.asc())
        .all()
    )

    enabled_agents = []
    # 只为「真的开着」的 Agent 逐个查最近阻断（数量通常个位数，代价可接受）。
    for agent in agents:
        last_block = _latest_block(workspace_id, agent.id)
        enabled_agents.append({
            'agent_id': agent.id,
            'name': agent.name,
            'display_name': agent.display_name or agent.name,
            'status': agent.status.value if hasattr(agent.status, 'value') else str(agent.status or ''),
            'presence': agent_presence(agent),
            'runner_enabled': bool(agent.runner_enabled),
            'auto_run_enabled': True,
            'active_leases': agent_active_lease_count(agent.id),
            'allowed_project_ids': [int(p) for p in (agent.allowed_project_ids or [])
                                    if str(p).isdigit()],
            'last_block': last_block,
            # 便于列表/纯文本消费方直接读一行原因；语义等同 last_block['gate_label']
            'last_block_reason': (last_block['gate_label'] if last_block else None),
        })

    project_ids = _workspace_project_ids(workspace_id)
    orphan = _orphan_todos(workspace_id, project_ids)

    data = {
        'workspace_id': workspace_id,
        'enabled_agents': enabled_agents,
        'enabled_agent_count': len(enabled_agents),
        'active_agent_count': sum(1 for a in enabled_agents if a['active_leases'] > 0),
        'orphan_todos': orphan['count'],
        'orphan_todo_items': orphan['items'],
        # 工作区级阻断（候选池为空等，无法归到某只 Agent）
        'workspace_last_block': _latest_block(workspace_id, None),
        'generated_at': datetime.utcnow().isoformat(),
    }
    return ApiResponse.success(data, 'Auto-run overview retrieved successfully').to_response()
