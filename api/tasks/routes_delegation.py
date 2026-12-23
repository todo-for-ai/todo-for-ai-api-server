"""Task delegation routes — delegate tasks to agents and reclaim them."""

from flask import request

from models import db, Task, TaskStatus, Agent, AgentStatus
from api.base import ApiResponse
from core.auth import unified_auth_required, get_current_user
from services.project_access import agent_can_edit_project, user_can_edit_project

from . import tasks_bp


@tasks_bp.route('/<int:task_id>/delegate', methods=['POST'])
@unified_auth_required
def delegate_task(task_id):
    """Delegate a task to an agent."""
    data = request.get_json()
    if not data or not data.get('agent_id'):
        return ApiResponse.error('agent_id is required').to_response()

    agent_id = data['agent_id']
    task = db.session.get(Task, task_id)
    if not task:
        return ApiResponse.error('Task not found', 404).to_response()

    user = get_current_user()
    if not user_can_edit_project(user, task.project):
        return ApiResponse.error(
            'Permission denied', 403, error_details={'code': 'PERMISSION_DENIED'}
        ).to_response()

    agent = db.session.get(Agent, agent_id)
    if not agent or agent.status != AgentStatus.ACTIVE:
        return ApiResponse.error('Agent not found or not active', 404).to_response()
    if not agent_can_edit_project(agent, task.project):
        return ApiResponse.error(
            'Agent is not authorized to work on this project', 403,
            error_details={'code': 'AGENT_PROJECT_ACCESS_DENIED'},
        ).to_response()

    # Update task assignment
    assignees = task.assignees or []
    agent_ref = {'type': 'agent', 'id': agent.id, 'name': agent.display_name or agent.name}
    if agent_ref not in assignees:
        assignees.append(agent_ref)
    task.assignees = assignees
    task.status = TaskStatus.IN_PROGRESS

    # Log the delegation
    from models import TaskLog, TaskLogActorType
    log = TaskLog(
        task_id=task_id,
        actor_type=TaskLogActorType.HUMAN,
        actor_user_id=user.id if user else None,
        content=f'Delegated to agent **{agent.display_name or agent.name}**',
        content_type='text/markdown',
    )
    db.session.add(log)
    db.session.commit()

    # Trigger auto-assignment pipeline for the delegated agent
    try:
        from services.agent_runtime_controller import AgentRuntimeController
        AgentRuntimeController.auto_assign_task(task)
    except Exception:
        pass  # Don't block delegation if auto-assign fails

    # Push task to agent via WebSocket
    try:
        from api.agent_runtime_websocket import push_task_to_agent
        push_task_to_agent(agent.id, task.to_dict())
    except Exception:
        pass  # Don't block if WebSocket push fails

    # Notify task room users about delegation
    try:
        from api.user_websocket import push_to_task_room
        push_to_task_room(task_id, 'task_updated', {
            'task_id': task_id,
            'action': 'delegated',
            'agent_id': agent.id,
            'agent_name': agent.display_name or agent.name,
        })
    except Exception:
        pass

    return ApiResponse.success(data=task.to_dict()).to_response()


@tasks_bp.route('/<int:task_id>/reclaim', methods=['POST'])
@unified_auth_required
def reclaim_task(task_id):
    """Reclaim a task from an agent back to the human owner."""
    task = db.session.get(Task, task_id)
    if not task:
        return ApiResponse.error('Task not found', 404).to_response()

    user = get_current_user()
    if not user_can_edit_project(user, task.project):
        return ApiResponse.error(
            'Permission denied', 403, error_details={'code': 'PERMISSION_DENIED'}
        ).to_response()

    # Remove agent-type assignees
    assignees = task.assignees or []
    agent_names = []
    cleaned = []
    for a in assignees:
        if a.get('type') == 'agent':
            agent_names.append(a.get('name', 'agent'))
        else:
            cleaned.append(a)
    task.assignees = cleaned
    task.status = TaskStatus.TODO

    # Log the reclaim
    from models import TaskLog, TaskLogActorType
    names_str = ', '.join(agent_names) if agent_names else 'agent'
    log = TaskLog(
        task_id=task_id,
        actor_type=TaskLogActorType.HUMAN,
        actor_user_id=user.id if user else None,
        content=f'Reclaimed from {names_str}',
        content_type='text/markdown',
    )
    db.session.add(log)
    db.session.commit()

    return ApiResponse.success(data=task.to_dict()).to_response()


@tasks_bp.route('/workspaces/<int:workspace_id>/delegatable-agents', methods=['GET'])
@unified_auth_required
def list_delegatable_agents(workspace_id):
    """List active agents in a workspace available for delegation."""
    from models import Organization, OrganizationMember, OrganizationMemberStatus
    user = get_current_user()
    org = db.session.get(Organization, workspace_id)
    allowed = bool(org and org.owner_id == user.id)
    if not allowed and org:
        allowed = db.session.query(OrganizationMember.id).filter(
            OrganizationMember.organization_id == workspace_id,
            OrganizationMember.user_id == user.id,
            OrganizationMember.status == OrganizationMemberStatus.ACTIVE,
        ).first() is not None
    if not allowed:
        return ApiResponse.error(
            'Permission denied', 403, error_details={'code': 'PERMISSION_DENIED'}
        ).to_response()
    agents = (
        Agent.query
        .filter(Agent.workspace_id == workspace_id, Agent.status == AgentStatus.ACTIVE)
        .order_by(Agent.name.asc())
        .all()
    )

    data = [
        {
            'id': a.id,
            'name': a.display_name or a.name,
            'role': (a.capability_tags or []),
            'status': a.status.value if a.status else None,
        }
        for a in agents
    ]
    return ApiResponse.success(data=data).to_response()
