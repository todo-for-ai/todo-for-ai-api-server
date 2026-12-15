"""预算超支审批裁决（BUDGET_CONTROL_DESIGN §3.3 / P3 待办）

超支事件只写进审批队列还不够——人必须能**做出决定**并把决定落回执行面：

- ``approved``：追加额度（把任务预算上限抬到当前用量 + 增量，或清空上限），
  任务从「暂停派发」恢复为可派发状态，下轮 pull 会重新领取；
- ``rejected``：保持超支暂停（任务留在原状态，等人工改预算或取消）。

裁决写 ``interaction_approval`` 事件（与审批队列的配对机制一致），
因此同一超支不会再次出现在 pending 列表里；任务时间线留一条人可见的决定。
"""

from datetime import datetime
from typing import Any, Dict, Optional

from flask import Blueprint, g, request

from core.auth import get_current_user, unified_auth_required
from models import AgentTaskEvent, Task, TaskStatus, db

from .agent_common import ensure_workspace_access, get_workspace_or_404, write_agent_audit
from .base import ApiResponse

INTERACTION_REQUEST_EVENT_TYPE = 'interaction_request'
INTERACTION_APPROVAL_EVENT_TYPE = 'interaction_approval'
BUDGET_EXCEEDED_INTERACTION = 'budget_exceeded'

# 单独蓝图：与 budgets（预算 CRUD）解耦，便于前端单独挂审批动作
budget_approval_bp = Blueprint('budget_approval', __name__)


def _find_budget_request(workspace_id: int, interaction_id: str):
    """按 interaction_id 找未决的预算超支请求事件。"""
    rows = (
        AgentTaskEvent.query
        .filter(
            AgentTaskEvent.workspace_id == int(workspace_id),
            AgentTaskEvent.event_type == INTERACTION_REQUEST_EVENT_TYPE,
        )
        .order_by(AgentTaskEvent.id.desc())
        .limit(200)
        .all()
    )
    for row in rows:
        payload = row.payload or {}
        if str(payload.get('interaction_id') or '') != interaction_id:
            continue
        if payload.get('interaction_type') != BUDGET_EXCEEDED_INTERACTION:
            continue
        return row
    return None


def _already_decided(workspace_id: int, interaction_id: str) -> Optional[Dict[str, Any]]:
    """该 interaction 是否已有裁决（幂等：重复裁决返回原决定）。"""
    rows = (
        AgentTaskEvent.query
        .filter(
            AgentTaskEvent.workspace_id == int(workspace_id),
            AgentTaskEvent.event_type == INTERACTION_APPROVAL_EVENT_TYPE,
        )
        .order_by(AgentTaskEvent.id.desc())
        .limit(100)
        .all()
    )
    for row in rows:
        payload = row.payload or {}
        if str(payload.get('interaction_id') or '') == interaction_id:
            return payload
    return None


def _status_value(task) -> str:
    return task.status.value if hasattr(task.status, 'value') else str(task.status or '')


def _extend_budget(task, extra_tokens: Optional[int], extra_seconds: Optional[int],
                   clear_limit: bool) -> Dict[str, Any]:
    """追加任务预算上限；返回变更明细（供审计/响应）。"""
    from services.task_budget_compiler import (
        budget_dict_for, budget_to_legacy_columns, normalize_budget_dict,
    )
    from services.task_budget_service import get_task_budget_status

    before = get_task_budget_status(task)
    budget = dict(budget_dict_for(task))
    changed: Dict[str, Any] = {}

    if clear_limit:
        for key in ('tokens_max', 'time_seconds_max', 'cost_usd_max', 'turns_max'):
            if budget.pop(key, None) is not None:
                changed[key] = None
    else:
        used = before.get('used') or {}
        if extra_tokens:
            new_max = int((used.get('tokens') or 0) + int(extra_tokens))
            changed['tokens_max'] = {'from': budget.get('tokens_max'), 'to': new_max}
            budget['tokens_max'] = new_max
        if extra_seconds:
            new_max = int((used.get('seconds') or 0) + int(extra_seconds))
            changed['time_seconds_max'] = {'from': budget.get('time_seconds_max'), 'to': new_max}
            budget['time_seconds_max'] = new_max

    if changed:
        task.budget = normalize_budget_dict(budget)
        legacy = budget_to_legacy_columns(task.budget)
        task.token_budget = legacy['token_budget']
        task.time_budget_seconds = legacy['time_budget_seconds']
        task.budget_policy = legacy['budget_policy']
    return changed


@budget_approval_bp.route(
    '/workspaces/<int:workspace_id>/budget-approvals/<interaction_id>/decide',
    methods=['POST'],
)
@unified_auth_required
def decide_budget_approval(workspace_id: int, interaction_id: str):
    """对预算超支事件做裁决：approved（追加额度并恢复派发）/ rejected（保持暂停）。"""
    user = get_current_user()
    workspace, err = get_workspace_or_404(workspace_id)
    if err:
        return err
    access_err = ensure_workspace_access(user, workspace)
    if access_err:
        return access_err

    data = request.get_json(silent=True) or {}
    decision = str(data.get('decision') or '').strip().lower()
    if decision not in ('approved', 'rejected'):
        return ApiResponse.error('decision must be approved or rejected', 400).to_response()

    # 幂等：已裁决则直接返回原结果，不重复追加额度
    previous = _already_decided(workspace_id, interaction_id)
    if previous:
        return ApiResponse.success(
            data={'interaction_id': interaction_id, 'decision': previous.get('decision'),
                  'replayed': True, 'task_id': previous.get('task_id')},
            message='Budget approval already decided',
        ).to_response()

    request_row = _find_budget_request(workspace_id, interaction_id)
    if not request_row:
        return ApiResponse.not_found('Budget approval request not found').to_response()

    task = db.session.get(Task, int(request_row.task_id))
    if task is None:
        return ApiResponse.not_found('Task not found').to_response()

    extra_tokens = data.get('extra_tokens')
    extra_seconds = data.get('extra_seconds')
    clear_limit = bool(data.get('clear_limit'))
    changes: Dict[str, Any] = {}
    resumed = False
    if decision == 'approved':
        changes = _extend_budget(task, extra_tokens, extra_seconds, clear_limit)
        # 恢复可派发：超支失败会把任务留在 REVIEW；回到 TODO 让 pull 重新领取
        if _status_value(task) in ('review', 'blocked'):
            task.status = TaskStatus.TODO
            resumed = True
    task.revision = int(task.revision or 1) + 1

    now = datetime.utcnow()
    db.session.add(AgentTaskEvent(
        task_id=task.id,
        attempt_id='',
        agent_id=request_row.agent_id,
        workspace_id=int(workspace_id),
        event_type=INTERACTION_APPROVAL_EVENT_TYPE,
        seq=1,
        event_timestamp=now,
        payload={
            'interaction_id': interaction_id,
            'interaction_type': BUDGET_EXCEEDED_INTERACTION,
            'decision': decision,
            'decided_by_user_id': getattr(user, 'id', None),
            'task_id': task.id,
            'extra_tokens': extra_tokens,
            'extra_seconds': extra_seconds,
            'clear_limit': clear_limit,
            'budget_changes': changes,
            'resumed': resumed,
            'note': (str(data.get('note') or '')[:500] or None),
            'decided_at': now.isoformat(),
        },
        message=f'budget approval {decision} for {interaction_id}',
        created_by=f'user:{getattr(user, "id", "unknown")}',
    ))
    db.session.commit()

    try:
        write_agent_audit(
            event_type=f'budget.approval_{decision}',
            actor_type='human',
            actor_id=getattr(user, 'id', 0),
            target_type='task',
            target_id=task.id,
            workspace_id=int(workspace_id),
            payload={'interaction_id': interaction_id, 'task_id': task.id,
                     'budget_changes': changes, 'resumed': resumed},
            risk_score=20,
        )
    except RuntimeError:
        pass
    db.session.commit()

    from services.task_budget_service import get_task_budget_status
    return ApiResponse.success(
        data={
            'interaction_id': interaction_id,
            'decision': decision,
            'task_id': task.id,
            'budget_changes': changes,
            'resumed': resumed,
            'budget_status': get_task_budget_status(task),
        },
        message=f'Budget approval {decision}',
    ).to_response()
