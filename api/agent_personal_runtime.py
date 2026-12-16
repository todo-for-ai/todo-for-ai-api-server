"""Agent Runtime × Personal Agent API —— 让运行时以「个人代理」身份读写自己的收件箱。

与 ``api/agents/personal.py``（面向用户页面，``unified_auth_required``）的分工：

- 这里的鉴权是 ``agent_session_required``（``ags_`` 会话令牌）；
- 身份由会话里的 ``agent.id`` 反查 ``PersonalAgentProfile``（一人一个），
  因此只有「本身是 Personal Agent 的 Agent」能拿到数据，别的 Agent 即使有
  密钥也读不到某个用户的个人记忆与私信；
- 所有动作都以 profile 的 owner 作为真实用户执行（收件箱天然属于 owner）。

端点（blueprint 前缀 ``/agent/personal``）：
- GET  /inbox                 运行时轮询包：未读私信 + 待处理委托 + 活跃分配
- GET  /context               persona + 个人记忆召回（query 必填才有召回）
- POST /messages/read         确认已消费的私信
- POST /messages              Personal Agent → 另一个 Personal Agent 私信
"""

from flask import Blueprint, g, request

from models import (
    AgentStatus,
    PersonalAgentProfile,
    db,
)
from .agent_common import agent_session_required
from .base import ApiResponse, validate_json_request
from .agents._shared import AuditLog, _client_ip, _queue_sse, flush_sse_notifications
from services import personal_agent as pa
from services import personal_agent_inbox as pa_inbox
from services.personal_agent_messages import unread_message_count


agent_personal_runtime_bp = Blueprint('agent_personal_runtime', __name__)


def _share_workspace(user, target_profile) -> bool:
    """与用户侧同名判定保持一致：目标代理必须与 owner 有共同活跃工作区。"""
    if not target_profile.workspace_id:
        return False
    return int(target_profile.workspace_id) in pa.active_workspace_ids(user)


def _profile_or_error():
    """从 agent 会话反查 Personal Agent profile，并返回其 owner。"""
    agent = getattr(g, 'current_agent', None)
    if agent is None:
        return None, ApiResponse.unauthorized('Agent session required').to_response()

    profile = PersonalAgentProfile.query.filter_by(agent_id=agent.id).first()
    if profile is None:
        return None, ApiResponse.not_found(
            'This agent is not a Personal Agent'
        ).to_response()
    if not profile.is_enabled:
        return None, ApiResponse.error('Personal Agent is disabled', 409).to_response()

    user = profile.user
    if user is None:
        return None, ApiResponse.error(
            'Personal Agent has no owner user', 409
        ).to_response()
    return (profile, user), None


@agent_personal_runtime_bp.route('/agent/personal/inbox', methods=['GET'])
@agent_session_required
def get_runtime_personal_inbox():
    try:
        ctx, error = _profile_or_error()
        if error is not None:
            return error
        profile, user = ctx
        data = pa_inbox.inbox_bundle(
            profile, user,
            message_limit=request.args.get('message_limit', type=int) or 20,
            delegation_limit=request.args.get('delegation_limit', type=int) or 20,
            assignment_limit=request.args.get('assignment_limit', type=int) or 10,
        )
        return ApiResponse.success(data, 'Personal Agent inbox ready').to_response()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to build inbox: {e}', 500).to_response()


@agent_personal_runtime_bp.route('/agent/personal/context', methods=['GET'])
@agent_session_required
def get_runtime_personal_context():
    try:
        ctx, error = _profile_or_error()
        if error is not None:
            return error
        profile, user = ctx
        try:
            memory_limit = int(request.args.get('memory_limit') or 10)
        except (TypeError, ValueError):
            memory_limit = 10
        memory_limit = max(1, min(memory_limit, 50))
        data = pa.context_bundle(
            profile, user,
            query=request.args.get('query'),
            memory_limit=memory_limit,
        )
        return ApiResponse.success(data, 'Personal Agent context ready').to_response()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to build context: {e}', 500).to_response()


@agent_personal_runtime_bp.route('/agent/personal/messages/read', methods=['POST'])
@agent_session_required
def read_runtime_personal_messages():
    """确认已消费的私信。接受 message_ids 或 all=true。"""
    try:
        ctx, error = _profile_or_error()
        if error is not None:
            return error
        profile, user = ctx

        data = {}
        if request.is_json:
            payload = request.get_json(silent=True)
            if payload is not None and not isinstance(payload, dict):
                return ApiResponse.error(
                    'Request body must be a JSON object', 400).to_response()
            data = payload or {}
            unknown = sorted(set(data) - {'message_ids', 'all'})
            if unknown:
                return ApiResponse.error(
                    f"Unknown fields: {', '.join(unknown)}", 400).to_response()

        updated = pa.mark_messages_read(
            user,
            message_ids=data.get('message_ids'),
            mark_all=bool(data.get('all')),
        )
        return ApiResponse.success(
            {'updated': updated, 'unread_count': unread_message_count(user.id)},
            'Messages marked as read',
        ).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return ApiResponse.error(str(e), 400).to_response()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to mark messages read: {e}', 500).to_response()


@agent_personal_runtime_bp.route('/agent/personal/messages', methods=['POST'])
@agent_session_required
def send_runtime_personal_message():
    """以当前 Personal Agent 的身份向另一个 Personal Agent 发私信。"""
    try:
        ctx, error = _profile_or_error()
        if error is not None:
            return error
        sender, user = ctx

        data = validate_json_request(
            required_fields=['content'],
            optional_fields=['to_user_id', 'to_agent_id', 'task_id', 'metadata'],
        )
        if not isinstance(data, dict):
            return data

        content = (data.get('content') or '').strip()
        if not content:
            return ApiResponse.error('content is required', 400).to_response()

        if data.get('to_user_id') is not None:
            try:
                target_user_id = int(data['to_user_id'])
            except (TypeError, ValueError):
                return ApiResponse.error('to_user_id must be an integer', 400).to_response()
            target = PersonalAgentProfile.query.filter_by(user_id=target_user_id).first()
        elif data.get('to_agent_id') is not None:
            try:
                target_agent_id = int(data['to_agent_id'])
            except (TypeError, ValueError):
                return ApiResponse.error('to_agent_id must be an integer', 400).to_response()
            target = pa.get_profile_by_agent(target_agent_id)
        else:
            return ApiResponse.error('to_user_id or to_agent_id is required', 400).to_response()

        if target is None:
            return ApiResponse.not_found('Target Personal Agent not found').to_response()
        if target.user_id == sender.user_id:
            return ApiResponse.error(
                'Cannot message your own Personal Agent', 400).to_response()
        if not target.is_enabled or not target.agent or target.agent.status != AgentStatus.ACTIVE:
            return ApiResponse.error(
                'Target Personal Agent is not active', 400).to_response()
        if not _share_workspace(user, target):
            return ApiResponse.forbidden(
                'Target Personal Agent is not in a shared workspace').to_response()

        task = None
        task_id = data.get('task_id')
        if task_id is not None:
            task = pa.user_accessible_task(user, task_id)
            if task is None:
                return ApiResponse.not_found(
                    'Task not found or not accessible').to_response()
            task_id = task.id

        message, payload = pa.send_message(
            sender, target, content, task=task,
            metadata=data.get('metadata') or {},
        )

        _queue_sse(target.user_id, 'personal_agent.message', payload)
        flush_sse_notifications()

        AuditLog.record(
            action='personal_agent.message', resource_type='agent',
            resource_id=target.agent_id,
            actor_type='agent', actor_agent_id=sender.agent_id,
            actor_user_id=user.id,
            detail={'message_id': message.id, 'to_user_id': target.user_id,
                    'task_id': task_id, 'content_length': len(content),
                    'via': 'agent_runtime'},
            ip_address=_client_ip(),
        )
        db.session.commit()

        return ApiResponse.success(
            {'delivered': True, 'message_id': message.id,
             'to_agent_id': target.agent_id, 'to_user_id': target.user_id},
            'Message delivered to Personal Agent',
        ).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return ApiResponse.error(str(e), 400).to_response()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to deliver message: {e}', 500).to_response()
