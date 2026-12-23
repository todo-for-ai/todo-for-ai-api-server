"""Agent Runtime × Personal Agent API（运行时视角）。

实现与业务规则都在独立包 ``personal-agent`` 里；本文件只负责：

1. 定义运行时端点（``/agent/personal/inbox|context|messages|messages/read``）；
2. 鉴权用 ``agent_session_required``（``ags_`` 会话令牌），
   身份由 ``g.current_agent.owner_id`` 映射成 ``CallerContext``；
3. 契约错误折成本平台 ``ApiResponse`` 形状；
4. runtime 动作的审计（写在端点外层，不渗进实现包）。

普通 Agent（没有 Personal Agent profile）访问收件箱返回 404；禁用个人代理
会连带把 Agent 置 DISABLED，会话鉴权直接 401。
"""

from __future__ import annotations

from flask import Blueprint, g, request

from .agent_common import agent_session_required
from .base import ApiResponse
from .agents._shared import AuditLog, _client_ip
from . import personal_agent_host as host

agent_personal_runtime_bp = Blueprint('agent_personal_runtime', __name__)


def _caller():
    return host.agent_caller_from_request()


def _svc():
    return host.get_service()


def _error(exc):
    return host.personal_error_response(exc)


def _query_int(name, default):
    value = request.args.get(name)
    if value is None or value == '':
        return default
    try:
        return max(1, min(int(value), 100))
    except (TypeError, ValueError):
        return default


def _body():
    payload = request.get_json(silent=True) if request.is_json else None
    return payload if isinstance(payload, dict) else {}


def _audit(action, detail):
    agent = getattr(g, 'current_agent', None)
    AuditLog.record(
        action=action, resource_type='agent',
        resource_id=agent.id if agent else None,
        actor_type='agent', actor_agent_id=agent.id if agent else None,
        actor_user_id=getattr(agent, 'owner_id', None),
        detail=detail, ip_address=_client_ip(),
    )


@agent_personal_runtime_bp.route('/agent/personal/inbox', methods=['GET'])
@agent_session_required
def get_runtime_personal_inbox():
    try:
        bundle = _svc().get_inbox(
            _caller(),
            message_limit=_query_int('message_limit', 20),
            delegation_limit=_query_int('delegation_limit', 20),
            assignment_limit=_query_int('assignment_limit', 10),
        )
        return ApiResponse.success(bundle.to_dict(),
                                   'Personal Agent inbox ready').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agent_personal_runtime_bp.route('/agent/personal/context', methods=['GET'])
@agent_session_required
def get_runtime_personal_context():
    try:
        bundle = _svc().get_context(
            _caller(),
            query=request.args.get('query'),
            memory_limit=_query_int('memory_limit', 10),
        )
        return ApiResponse.success(bundle.to_dict(),
                                   'Personal Agent context ready').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agent_personal_runtime_bp.route('/agent/personal/messages/read', methods=['POST'])
@agent_session_required
def read_runtime_personal_messages():
    try:
        payload = _body()
        unknown = sorted(set(payload) - {'message_ids', 'all'})
        if unknown:
            return ApiResponse.error(
                f"Unknown fields: {', '.join(unknown)}", 400).to_response()
        ids = payload.get('message_ids')
        if ids is not None and not isinstance(ids, (list, tuple)):
            return ApiResponse.error('message_ids must be an array', 400).to_response()
        updated = _svc().mark_messages_read(
            _caller(), message_ids=ids, all_=payload.get('all') is True)
        _audit('personal_agent.messages_read', {'updated': updated})
        unread = _svc().unread_after()
        return ApiResponse.success(
            {'updated': updated, 'unread_count': int(unread or 0)},
            'Messages marked as read').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agent_personal_runtime_bp.route('/agent/personal/messages', methods=['POST'])
@agent_session_required
def send_runtime_personal_message():
    try:
        payload = _body()
        unknown = sorted(set(payload) - {'content', 'to_user_id', 'to_agent_id',
                                         'task_id', 'metadata'})
        if unknown:
            return ApiResponse.error(
                f"Unknown fields: {', '.join(unknown)}", 400).to_response()
        content = (payload.get('content') or '').strip()
        if not content:
            return ApiResponse.error('content is required', 400).to_response()
        metadata = payload.get('metadata') or {}
        if not isinstance(metadata, dict):
            return ApiResponse.error('metadata must be an object', 400).to_response()
        if (payload.get('to_user_id') is not None
                and payload.get('to_agent_id') is not None):
            return ApiResponse.error(
                'Provide only one of to_user_id or to_agent_id', 400).to_response()
        for key in ('to_user_id', 'to_agent_id', 'task_id'):
            raw = payload.get(key)
            if raw is None:
                continue
            if isinstance(raw, bool):
                return ApiResponse.error(
                    f'{key} must be a positive integer', 400).to_response()
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return ApiResponse.error(
                    f'{key} must be a positive integer', 400).to_response()
            if isinstance(raw, float) and raw != value:
                return ApiResponse.error(
                    f'{key} must be a positive integer', 400).to_response()
            if value <= 0:
                return ApiResponse.error(
                    f'{key} must be a positive integer', 400).to_response()
            payload[key] = value
        message = _svc().send_message(
            _caller(), content,
            to_user_id=payload.get('to_user_id'),
            to_agent_id=payload.get('to_agent_id'),
            task_id=payload.get('task_id'), metadata=metadata,
        )
        _audit('personal_agent.message', {
            'message_id': message.id, 'to_user_id': message.to_user_id,
            'task_id': message.task_id, 'content_length': len(content),
            'via': 'agent_runtime',
        })
        return ApiResponse.success({
            'delivered': True, 'message_id': message.id,
            'to_agent_id': message.to_agent_id, 'to_user_id': message.to_user_id,
        }, 'Message delivered to Personal Agent').to_response()
    except host.PersonalAgentError as e:
        return _error(e)
