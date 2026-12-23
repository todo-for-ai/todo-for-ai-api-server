"""Task chat threading routes."""

from flask import request

from models import db, Task, TaskLog, TaskLogActorType
from api.base import ApiResponse, paginate_query
from core.auth import unified_auth_required, get_current_user
from services.project_access import user_can_edit_project, user_can_view_project

from . import tasks_bp


@tasks_bp.route('/<int:task_id>/chat', methods=['GET'])
@unified_auth_required
def get_task_chat(task_id):
    """Get threaded chat messages for a task."""
    task = db.session.get(Task, task_id)
    if not task:
        return ApiResponse.error('Task not found', 404).to_response()
    if not user_can_view_project(get_current_user(), task.project):
        return ApiResponse.error(
            'Permission denied', 403,
            error_details={'code': 'PERMISSION_DENIED'},
        ).to_response()

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)

    # Fetch top-level messages (parent_id is None) ordered chronologically
    query = (
        TaskLog.query
        .filter(TaskLog.task_id == task_id, TaskLog.parent_id.is_(None))
        .order_by(TaskLog.created_at.asc())
    )

    result = paginate_query(query, page=page, per_page=per_page)
    items = result['items']

    # Attach replies to each top-level message
    for msg in items:
        msg_id = msg['id']
        replies = (
            TaskLog.query
            .filter(TaskLog.parent_id == msg_id)
            .order_by(TaskLog.created_at.asc())
            .all()
        )
        msg['replies'] = [r.to_dict() for r in replies]

    return ApiResponse.success(data=result).to_response()


@tasks_bp.route('/<int:task_id>/chat', methods=['POST'])
@unified_auth_required
def send_task_chat(task_id):
    """Send a chat message (or reply) on a task."""
    task = db.session.get(Task, task_id)
    if not task:
        return ApiResponse.error('Task not found', 404).to_response()
    if not user_can_edit_project(get_current_user(), task.project):
        return ApiResponse.error(
            'Permission denied', 403,
            error_details={'code': 'PERMISSION_DENIED'},
        ).to_response()

    data = request.get_json()
    if not data or not data.get('content'):
        return ApiResponse.error('content is required').to_response()

    content = data['content']
    parent_id = data.get('parent_id')

    # If replying, verify parent belongs to same task
    if parent_id is not None:
        parent = db.session.get(TaskLog, parent_id)
        if not parent or parent.task_id != task_id:
            return ApiResponse.error('parent_id not found for this task', 404).to_response()

    user = get_current_user()
    log = TaskLog(
        task_id=task_id,
        actor_type=TaskLogActorType.HUMAN,
        actor_user_id=user.id if user else None,
        content=content,
        content_type='text/markdown',
        parent_id=parent_id,
    )
    db.session.add(log)
    db.session.commit()

    # 前端任务房间实时刷新（与 agent 发送侧对称）
    from api.user_websocket import push_to_task_room
    push_to_task_room(task_id, 'task_comment', {
        'task_id': task_id,
        'message_id': log.id,
        'actor_type': 'human',
        'actor_user_id': user.id if user else None,
        'content': content,
    })

    # 交互式会话：任务有在途 attempt 时把留言实时转发给执行 agent。
    # CLI 引擎（一次性 prompt 模式）无法中途注入，daemon 侧会收下并
    # 在下一轮执行（--resume 续跑）时经 chat 游标拉取注入 prompt。
    try:
        from api.agent_runtime_websocket import find_active_attempt_agent_id, send_event_to_agent
        agent_id = find_active_attempt_agent_id(task_id)
        if agent_id is not None:
            send_event_to_agent(agent_id, 'user_message', {
                'task_id': task_id,
                'message_id': log.id,
                'content': content,
                'sender_user_id': user.id if user else None,
                'sender_name': (user.nickname or user.username) if user else None,
            })
    except Exception:  # noqa: BLE001 — 下行通知失败不影响留言落库
        pass

    return ApiResponse.created(data=log.to_dict()).to_response()
