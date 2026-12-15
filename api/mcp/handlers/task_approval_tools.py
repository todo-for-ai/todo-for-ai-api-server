"""MCP 任务审批交互工具（从 task_tools.py 拆出，控制单文件行数）。"""

from flask import g

from models import AgentTaskEvent, Project, Task, User, db

from ...agent_common import generate_id, now_utc
from ..shared import sanitize_input, validate_integer
from .task_tools import _task_access_error


def request_approval(arguments):
    """请求人类决策：写入审批队列（interaction_request），owner/admin 可批准或拒绝"""
    task_id = arguments.get('task_id')
    question = arguments.get('question')
    interaction_type = arguments.get('interaction_type', 'human_approval')
    sensitivity_level = arguments.get('sensitivity_level', 'medium')
    options = arguments.get('options')

    if not task_id:
        return {'error': 'task_id is required'}
    try:
        task_id = validate_integer(task_id, 'task_id')
    except ValueError as e:
        return {'error': str(e)}

    if not question or not str(question).strip():
        return {'error': 'question is required'}
    question = sanitize_input(str(question).strip())

    interaction_type = sanitize_input(str(interaction_type or 'human_approval')) or 'human_approval'
    if sensitivity_level not in ('low', 'medium', 'high', 'critical'):
        return {'error': 'sensitivity_level must be one of: low, medium, high, critical'}
    if options is not None:
        if not isinstance(options, list) or not all(isinstance(opt, str) for opt in options):
            return {'error': 'options must be an array of strings'}
        options = [str(opt)[:200] for opt in options][:10]

    task = Task.query.get(task_id)
    if not task:
        return {'error': f'Task with ID {task_id} not found'}

    access_error = _task_access_error(task)
    if access_error:
        return access_error

    project = Project.query.get(task.project_id)
    workspace_id = project.organization_id if project else None
    if not workspace_id:
        return {'error': 'Task project is not attached to a workspace; approval queue unavailable'}

    user = g.current_user
    interaction_id = generate_id('intx')
    event_time = now_utc()
    risk_score = {'low': 5, 'medium': 15, 'high': 30, 'critical': 60}.get(sensitivity_level, 15)

    payload = {
        'interaction_id': interaction_id,
        'interaction_type': interaction_type,
        'source': 'mcp',
        'source_user_id': user.id,
        'source_user_name': user.username,
        'target_agent_id': None,
        'task_id': task.id,
        'attempt_id': generate_id('ia'),
        'description': question,
        'options': options or [],
        'contract': {},
        'security_context': {'sensitivity_level': sensitivity_level},
        'metadata': {'channel': 'mcp', 'api_token_name': getattr(g.api_token, 'name', None)},
        'status': 'pending_approval',
        'governance': {
            'requires_approval': True,
            'risk_tier': sensitivity_level,
            'sensitivity_level': sensitivity_level,
            'risk_score': risk_score,
        },
        'requested_at': event_time.isoformat(),
    }

    row = AgentTaskEvent(
        task_id=task.id,
        attempt_id=payload['attempt_id'],
        agent_id=None,
        workspace_id=workspace_id,
        event_type='interaction_request',
        seq=1,
        event_timestamp=event_time,
        payload=payload,
        message=f"MCP approval request {interaction_id} by {user.username}",
        created_by=f'user:{user.id}',
    )
    db.session.add(row)
    # 与 budget_service 同类问题：write_agent_audit 内部 inspect(has_table)
    # 在单连接池下会触发 BEGIN/ROLLBACK，把同事务未提交的事件一起回滚。
    # 先提交事件，再写审计，二者互不牵连。
    db.session.commit()

    from api.agent_common import write_agent_audit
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
            'audit_source': 'mcp_request_approval',
            'source': 'mcp',
            'source_user_id': user.id,
            'sensitivity_level': sensitivity_level,
            'risk_tier': sensitivity_level,
            'requires_approval': True,
            'request_status': 'pending_approval',
        },
        risk_score=risk_score,
    )
    db.session.commit()

    # 通知任务房间与任务创建者
    try:
        from api.user_websocket import push_to_task_room, push_to_user
        push_to_task_room(task.id, 'approval_request', {
            'task_id': task.id,
            'interaction_id': interaction_id,
            'interaction_type': interaction_type,
            'source': 'mcp',
            'source_user_name': user.username,
            'risk_tier': sensitivity_level,
            'sensitivity_level': sensitivity_level,
        })
        if task.created_by and ':' in str(task.created_by):
            try:
                owner_id = int(str(task.created_by).split(':')[-1])
                if owner_id != user.id:
                    push_to_user(owner_id, 'approval_request', {
                        'task_id': task.id,
                        'interaction_id': interaction_id,
                        'interaction_type': interaction_type,
                        'source_user_name': user.username,
                    })
            except (ValueError, TypeError):
                pass
    except Exception:
        pass

    return {
        'interaction_id': interaction_id,
        'task_id': task.id,
        'status': 'pending_approval',
        'question': question,
        'requested_at': payload['requested_at'],
        'workspace_id': workspace_id,
        'next_step': 'Workspace owner/admin can approve or reject via POST /workspaces/<workspace_id>/tasks/'
                     f'{task.id}/interactions/{interaction_id}/approval with {{"decision": "approved"|"rejected"}}',
    }


