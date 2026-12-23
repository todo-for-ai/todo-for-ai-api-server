"""外部 Agent 闭环 REST 端点（由 api/mcp/call 迁移而来）。

覆盖：任务反馈、进度日志、预算查询/回报/超支确认、审批请求。
统一使用 ``unified_auth_required``（API Token 或 JWT），权限与原 MCP 入口一致：
任务创建者或可访问项目（项目所有者/成员）。
"""

from datetime import datetime

from flask import g, request
from sqlalchemy import or_

from models import (
    AgentTaskEvent,
    Project,
    ProjectMember,
    ProjectMemberStatus,
    Task,
    TaskLog,
    TaskLogActorType,
    TaskStatus,
    User,
    UserActivity,
    db,
)
from ..base import ApiResponse
from core.auth import unified_auth_required, get_current_user
from core.cache_invalidation import invalidate_user_caches

from . import tasks_bp
from .task_work_routing import validate_dod_payload  # noqa: F401  (re-export used by docs/tests)

VALID_FEEDBACK_STATUSES = ('in_progress', 'review', 'done', 'cancelled')
BUDGET_ACK_INTERACTION = 'budget_overrun_ack'


def _accessible_project_ids(user_id):
    """用户拥有或作为活跃成员参与的项目 ID 子查询。"""
    member_project_ids = db.session.query(ProjectMember.project_id).filter(
        ProjectMember.user_id == user_id,
        ProjectMember.status == ProjectMemberStatus.ACTIVE,
    )
    return db.session.query(Project.id).filter(
        or_(Project.owner_id == user_id, Project.id.in_(member_project_ids))
    )


def _can_access_task(user, task):
    """创建者、拥有者、人类指派对象，或可访问项目（owner/活跃成员）。"""
    if task.creator_id == user.id or task.owner_id == user.id:
        return True
    if _assignee_matches_user(task.assignees, user.id):
        return True
    project = db.session.get(Project, task.project_id) if task.project_id else None
    return bool(project and user.can_access_project(project))


def _get_task_for_user(task_id):
    """返回 (task, error_response)。权限：创建者/拥有者/指派对象/项目可访问者。"""
    user = get_current_user()
    task = db.session.get(Task, task_id)
    if not task:
        return None, ApiResponse.not_found('Task not found', error_details={'code': 'TASK_NOT_FOUND'}).to_response()
    if not _can_access_task(user, task):
        return None, ApiResponse.forbidden('Access denied', error_details={'code': 'PERMISSION_DENIED'}).to_response()
    return task, None


def _can_edit_project(user, project):
    if not project:
        return False
    if project.owner_id == user.id:
        return True
    return ProjectMember.can(project.id, user.id, 'edit')


def _task_status_value(task):
    return task.status.value if hasattr(task.status, 'value') else task.status


ALLOWED_STATUSES = ('todo', 'in_progress', 'review', 'done', 'cancelled')


def _status_members(status_values):
    """状态字符串（value）→ TaskStatus 成员（Enum 列按 name 落库）。"""
    return [TaskStatus(value) for value in status_values]


def _accessible_tasks_scope(user_id):
    """外部 Agent 可见范围：自己创建/拥有/可访问项目里的/指派给自己的任务。"""
    return or_(
        Task.creator_id == user_id,
        Task.owner_id == user_id,
        Task.project_id.in_(_accessible_project_ids(user_id)),
        Task.assignees.like(f'%"id": {user_id}%'),
    )


def _assignee_matches_user(assignees, user_id):
    for item in assignees or []:
        if not isinstance(item, dict):
            continue
        if str(item.get('type') or '').lower() == 'human':
            try:
                if int(item.get('id')) == int(user_id):
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _attach_budget(task_dict, task):
    from services.task_budget_compiler import budget_dict_for
    if not (budget_dict_for(task) or task.token_budget or task.time_budget_seconds):
        return task_dict
    try:
        from services.task_budget_service import get_task_budget_status
        task_dict['budget_status'] = get_task_budget_status(task)
    except Exception:  # noqa: BLE001 - 预算视图失败不阻断列表
        pass
    return task_dict


def _collect_accessible_tasks(user_id, *, status_filter, project_id, limit, keyword=None):
    """按外部 Agent 可见范围过滤/投影任务（供 /tasks/mine 与 /tasks/search 复用）。"""
    query = Task.query.filter(_accessible_tasks_scope(user_id))
    if project_id:
        query = query.filter(Task.project_id == project_id)
    if status_filter:
        query = query.filter(Task.status.in_(_status_members(status_filter)))
    if keyword:
        query = query.filter(
            Task.title.like(f'%{keyword}%') | Task.content.like(f'%{keyword}%'))
    rows = query.order_by(Task.updated_at.desc()).limit(limit * 2).all()

    tasks_data = []
    for task in rows:
        if task.creator_id != user_id \
                and task.owner_id != user_id \
                and not _assignee_matches_user(task.assignees, user_id):
            project = db.session.get(Project, task.project_id) if task.project_id else None
            user = db.session.get(User, user_id)
            if not (project and user and user.can_access_project(project)):
                continue
        task_dict = task.to_dict()
        project = db.session.get(Project, task.project_id) if task.project_id else None
        task_dict['project_name'] = project.name if project else None
        tasks_data.append(_attach_budget(task_dict, task))
        if len(tasks_data) >= limit:
            break
    return tasks_data


@tasks_bp.route('/mine', methods=['GET'])
@unified_auth_required
def list_my_tasks_rest():
    """列出当前 API token / 用户相关任务（外部 Agent 发现工作的入口）。"""
    user_id = g.current_user.id
    raw_status = request.args.get('status_filter') or 'todo,in_progress,review'
    status_filter = [s.strip() for s in raw_status.split(',') if s.strip()]
    project_id = request.args.get('project_id', type=int)
    try:
        limit = min(max(int(request.args.get('limit', 50)), 1), 200)
    except (TypeError, ValueError):
        return ApiResponse.error('limit must be an integer', 400).to_response()
    if not status_filter or any(s not in ALLOWED_STATUSES for s in status_filter):
        return ApiResponse.error(
            f'Invalid status in status_filter; allowed: {", ".join(ALLOWED_STATUSES)}', 400).to_response()

    tasks = _collect_accessible_tasks(
        user_id, status_filter=status_filter, project_id=project_id, limit=limit)
    return ApiResponse.success({
        'total_tasks': len(tasks),
        'status_filter': status_filter,
        'tasks': tasks,
    }, 'Tasks retrieved successfully').to_response()


@tasks_bp.route('/search', methods=['GET'])
@unified_auth_required
def search_tasks_rest():
    """在外部 Agent 可见范围内按关键词搜索任务。"""
    user_id = g.current_user.id
    keyword = (request.args.get('keyword') or '').strip()
    if not keyword:
        return ApiResponse.error('keyword is required', 400).to_response()
    keyword = keyword[:200]
    project_id = request.args.get('project_id', type=int)
    status = request.args.get('status')
    if status is not None and status not in ALLOWED_STATUSES:
        return ApiResponse.error(f'Invalid status: {status}', 400).to_response()
    try:
        limit = min(max(int(request.args.get('limit', 50)), 1), 200)
    except (TypeError, ValueError):
        return ApiResponse.error('limit must be an integer', 400).to_response()

    tasks = _collect_accessible_tasks(
        user_id, status_filter=[status] if status else None,
        project_id=project_id, limit=limit, keyword=keyword)
    return ApiResponse.success({
        'keyword': keyword,
        'total_tasks': len(tasks),
        'tasks': tasks,
    }, 'Tasks retrieved successfully').to_response()


@tasks_bp.route('/<int:task_id>/feedback', methods=['POST'])
@unified_auth_required
def submit_task_feedback(task_id):
    """提交任务反馈（更新 feedback_content / feedback_at 与状态）。"""
    task, error = _get_task_for_user(task_id)
    if error:
        return error
    user = g.current_user
    project = db.session.get(Project, task.project_id) if task.project_id else None
    if task.creator_id != user.id and not _can_edit_project(user, project):
        return ApiResponse.forbidden(
            'Access denied: task creator or project editor required',
            error_details={'code': 'PERMISSION_DENIED'}).to_response()
    data = request.get_json(silent=True) or {}
    feedback_content = (str(data.get('feedback_content') or '')).strip()
    status = data.get('status')
    project_name = data.get('project_name')
    ai_identifier = (str(data.get('ai_identifier') or 'API Client')).strip()[:100]
    if not feedback_content:
        return ApiResponse.error('feedback_content is required', 400).to_response()
    if status not in VALID_FEEDBACK_STATUSES:
        return ApiResponse.error(
            f'Invalid status. Must be one of: {", ".join(VALID_FEEDBACK_STATUSES)}', 400).to_response()
    if project_name and (not project or project.name != str(project_name).strip()):
        return ApiResponse.error(
            f'Task {task.id} does not belong to project "{project_name}"', 400).to_response()

    old_status = _task_status_value(task)
    status_changed = str(old_status) != str(status)
    task.feedback_content = feedback_content[:500]
    task.feedback_at = datetime.utcnow()
    task.status = TaskStatus(status)
    if project:
        project.last_activity_at = datetime.utcnow()
    db.session.commit()
    invalidate_user_caches(g.current_user.id, invalidate_dashboard=True)

    try:
        if status_changed:
            UserActivity.record_activity(g.current_user.id, 'task_status_changed')
            if status == 'done':
                UserActivity.record_activity(g.current_user.id, 'task_completed')
        else:
            UserActivity.record_activity(g.current_user.id, 'task_updated')
    except Exception:  # noqa: BLE001 - 活跃度失败不阻断
        pass

    return ApiResponse.success({
        'task_id': task.id,
        'project_name': project.name if project else None,
        'status': status,
        'feedback_submitted': True,
        'feedback_content': task.feedback_content,
        'ai_identifier': ai_identifier,
        'timestamp': datetime.utcnow().isoformat(),
    }, 'Task feedback submitted').to_response()


@tasks_bp.route('/<int:task_id>/progress', methods=['POST'])
@unified_auth_required
def report_task_progress(task_id):
    """向任务追加一条进度日志（append-only）。"""
    task, error = _get_task_for_user(task_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    content = str(data.get('content') or '').strip()
    if not content:
        return ApiResponse.error('content is required', 400).to_response()
    content_type = str(data.get('content_type') or 'text/markdown')[:32]
    row = TaskLog(
        task_id=task.id,
        actor_type=TaskLogActorType.AGENT,
        actor_user_id=g.current_user.id,
        content=content,
        content_type=content_type,
        created_by=f'api:{g.current_user.username}',
    )
    db.session.add(row)
    db.session.commit()
    return ApiResponse.success({
        'task_id': task.id,
        'log_id': row.id,
        'content': row.content,
        'reported': True,
        'timestamp': row.created_at.isoformat() if row.created_at else None,
    }, 'Task progress reported').to_response()


@tasks_bp.route('/<int:task_id>/budget', methods=['GET'])
@unified_auth_required
def get_task_budget_rest(task_id):
    """查询任务级预算现状。"""
    task, error = _get_task_for_user(task_id)
    if error:
        return error
    from services.task_budget_service import get_task_budget_status
    status = get_task_budget_status(task)
    status['task_id'] = task.id
    return ApiResponse.success(status, 'Task budget retrieved').to_response()


@tasks_bp.route('/<int:task_id>/budget-report', methods=['POST'])
@unified_auth_required
def report_task_budget_rest(task_id):
    """回报本次执行的预算用量（累加到任务；超支会被标记）。"""
    task, error = _get_task_for_user(task_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    try:
        tokens_used = int(data.get('tokens_used') or 0)
        seconds_used = int(data.get('seconds_used') or 0)
        turns_used = int(data.get('turns_used') or 0)
    except (TypeError, ValueError):
        return ApiResponse.error('tokens_used, seconds_used and turns_used must be integers', 400).to_response()
    if tokens_used < 0 or seconds_used < 0 or turns_used < 0:
        return ApiResponse.error(
            'tokens_used, seconds_used and turns_used must be non-negative', 400).to_response()
    cost_usd = data.get('cost_usd')
    if cost_usd is not None:
        try:
            cost_usd = float(cost_usd)
        except (TypeError, ValueError):
            return ApiResponse.error('cost_usd must be a number', 400).to_response()
        if cost_usd < 0:
            return ApiResponse.error('cost_usd must be non-negative', 400).to_response()
    note = data.get('note')

    from services.task_budget_service import record_budget_report
    from api.agent_common import write_agent_audit
    status = record_budget_report(
        task, g.current_user, tokens_used, seconds_used,
        note=(str(note)[:500] if note else None),
        cost_usd=cost_usd or 0.0, turns=turns_used,
    )
    # 先持久化用量累计：write_agent_audit 内的表存在性探测可能回滚同 session 未提交行
    db.session.commit()
    audit = status.pop('audit', None)
    if audit:
        write_agent_audit(**audit)
        db.session.commit()
    status['task_id'] = task.id
    return ApiResponse.success(status, 'Budget usage recorded').to_response()


@tasks_bp.route('/<int:task_id>/budget/ack-overrun', methods=['POST'])
@unified_auth_required
def ack_task_overrun_rest(task_id):
    """超支确认：写任务时间线事件，供 done 门放行。"""
    task, error = _get_task_for_user(task_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    note = data.get('note')

    from services.task_budget_service import get_task_budget_status
    status = get_task_budget_status(task)
    if not status.get('overrun'):
        return ApiResponse.success({
            'task_id': task.id, 'acknowledged': False,
            'reason': 'task is not over budget', 'budget': status,
        }, 'Task is not over budget').to_response()

    project = task.project
    workspace_id = getattr(project, 'organization_id', None)
    now = datetime.utcnow()
    payload = {
        'interaction_type': BUDGET_ACK_INTERACTION,
        'status': 'acknowledged',
        'task_id': task.id,
        'budget': {
            'limits': status.get('limits'),
            'used': status.get('used'),
            'overrun_dimensions': status.get('overrun_dimensions'),
            'enforcement': status.get('enforcement'),
        },
        'note': (str(note)[:500] if note else None),
        'acknowledged_by_user_id': g.current_user.id,
        'requested_at': now.isoformat(),
    }
    db.session.add(AgentTaskEvent(
        task_id=task.id,
        attempt_id='',
        agent_id=None,
        workspace_id=workspace_id,
        event_type='interaction_approval',
        seq=1,
        event_timestamp=now,
        payload=payload,
        message=f"budget overrun acknowledged by user {g.current_user.id}",
        created_by=f'user:{g.current_user.id}',
    ))
    db.session.commit()
    return ApiResponse.success(
        {'task_id': task.id, 'acknowledged': True, 'budget': status},
        'Budget overrun acknowledged').to_response()


@tasks_bp.route('/<int:task_id>/approval-request', methods=['POST'])
@unified_auth_required
def request_task_approval(task_id):
    """请求人类决策：写入审批队列（interaction_request）。"""
    task, error = _get_task_for_user(task_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    question = str(data.get('question') or '').strip()
    interaction_type = str(data.get('interaction_type') or 'human_approval').strip()[:64] or 'human_approval'
    sensitivity_level = data.get('sensitivity_level', 'medium')
    options = data.get('options')
    if not question:
        return ApiResponse.error('question is required', 400).to_response()
    if sensitivity_level not in ('low', 'medium', 'high', 'critical'):
        return ApiResponse.error(
            'sensitivity_level must be one of: low, medium, high, critical', 400).to_response()
    if options is not None:
        if not isinstance(options, list) or not all(isinstance(opt, str) for opt in options):
            return ApiResponse.error('options must be an array of strings', 400).to_response()
        options = [str(opt)[:200] for opt in options][:10]

    project = db.session.get(Project, task.project_id) if task.project_id else None
    workspace_id = project.organization_id if project else None
    if not workspace_id:
        return ApiResponse.error(
            'Task project is not attached to a workspace; approval queue unavailable', 400).to_response()

    from api.agent_common import generate_id, now_utc, write_agent_audit
    user = g.current_user
    interaction_id = generate_id('intx')
    event_time = now_utc()
    risk_score = {'low': 5, 'medium': 15, 'high': 30, 'critical': 60}.get(sensitivity_level, 15)
    payload = {
        'interaction_id': interaction_id,
        'interaction_type': interaction_type,
        'source': 'api',
        'source_user_id': user.id,
        'source_user_name': user.username,
        'target_agent_id': None,
        'task_id': task.id,
        'attempt_id': generate_id('ia'),
        'description': question[:2000],
        'options': options or [],
        'contract': {},
        'security_context': {'sensitivity_level': sensitivity_level},
        'metadata': {'channel': 'api', 'api_token_name': getattr(g, 'current_token', None).name
                     if getattr(g, 'current_token', None) else None},
        'status': 'pending_approval',
        'governance': {
            'requires_approval': True,
            'risk_tier': sensitivity_level,
            'sensitivity_level': sensitivity_level,
            'risk_score': risk_score,
        },
        'requested_at': event_time.isoformat(),
    }
    db.session.add(AgentTaskEvent(
        task_id=task.id,
        attempt_id=payload['attempt_id'],
        agent_id=None,
        workspace_id=workspace_id,
        event_type='interaction_request',
        seq=1,
        event_timestamp=event_time,
        payload=payload,
        message=f"API approval request {interaction_id} by {user.username}",
        created_by=f'user:{user.id}',
    ))
    db.session.commit()

    write_agent_audit(
        event_type='interaction.requested',
        actor_type='user',
        actor_id=user.id,
        target_type='task',
        target_id=task.id,
        workspace_id=workspace_id,
        payload={
            'interaction_id': interaction_id,
            'task_id': task.id,
            'interaction_type': interaction_type,
            'audit_source': 'api_request_approval',
            'source': 'api',
            'source_user_id': user.id,
            'sensitivity_level': sensitivity_level,
            'risk_tier': sensitivity_level,
            'requires_approval': True,
            'request_status': 'pending_approval',
        },
        risk_score=risk_score,
    )
    db.session.commit()

    try:
        from api.user_websocket import push_to_task_room
        push_to_task_room(task.id, 'approval_request', {
            'task_id': task.id,
            'interaction_id': interaction_id,
            'interaction_type': interaction_type,
            'source': 'api',
            'source_user_name': user.username,
            'risk_tier': sensitivity_level,
            'sensitivity_level': sensitivity_level,
        })
    except Exception:  # noqa: BLE001 - 通知失败不阻断
        pass

    return ApiResponse.success({
        'interaction_id': interaction_id,
        'task_id': task.id,
        'status': 'pending_approval',
        'question': question[:2000],
        'requested_at': payload['requested_at'],
        'workspace_id': workspace_id,
        'next_step': 'Workspace owner/admin can approve or reject via POST /workspaces/<workspace_id>/tasks/'
                     f'{task.id}/interactions/{interaction_id}/approval with {{"decision": "approved"|"rejected"}}',
    }, 'Approval requested').to_response()
