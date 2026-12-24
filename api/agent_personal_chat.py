"""Personal Agent 对话运行时端点（agent 会话鉴权）。

与用户视角共用同一套会话/消息/引擎；区别只有：调用者必须是个人代理的
agent 会话，且默认**关闭工具**（避免「助手去动手」的递归，运行时本来就
在替 owner 干活）。路径挂在平台既有前缀 ``/todo-for-ai/api/v1`` 下::

    POST /agent/personal/chat      以个人代理身份往会话里发言
"""

from __future__ import annotations

from flask import Blueprint, g, request

from api.base import ApiResponse
from api.agent_common import agent_session_required
from api.base import ApiResponse as _ApiResponse  # noqa: F401 — 形状一致

from personal_agent.contracts import ErrorCode, PersonalAgentError
from personal_agent.contracts_chat import ChatTurn

from . import personal_agent_chat_host as chat_host
from .agents import personal as _personal

agent_personal_chat_bp = Blueprint('agent_personal_chat', __name__)


def _body():
    payload = request.get_json(silent=True) if request.is_json else None
    return payload if isinstance(payload, dict) else {}


def _int_field(payload, name):
    if payload.get(name) is None:
        return None
    try:
        return int(payload[name])
    except (TypeError, ValueError):
        raise PersonalAgentError(f'{name} must be an integer')


@agent_personal_chat_bp.route('/agent/personal/chat', methods=['POST'])
@agent_session_required
def agent_personal_chat():
    try:
        payload = _body()
        unknown = sorted(set(payload) - {'text', 'conversation_id', 'task_id',
                                         'project_id', 'metadata', 'attachments'})
        if unknown:
            raise PersonalAgentError(f'unknown fields: {", ".join(unknown)}')
        text = (payload.get('text') or '').strip()
        if not text:
            raise PersonalAgentError('text is required')
        attachments = payload.get('attachments') or []
        if not isinstance(attachments, list):
            raise PersonalAgentError('attachments must be an array')
        agent = g.current_agent
        owner_id = getattr(agent, 'owner_id', None)
        if owner_id is None:
            raise PersonalAgentError('agent has no owner', ErrorCode.NOT_FOUND)
        from models import db, User
        owner = db.session.get(User, int(owner_id))
        if owner is None:
            raise PersonalAgentError('owner not found', ErrorCode.NOT_FOUND)
        meta = payload.get('metadata') or {}
        if not isinstance(meta, dict):
            raise PersonalAgentError('metadata must be an object')
        turn = ChatTurn(
            text=text,
            conversation_id=_int_field(payload, 'conversation_id'),
            task_id=_int_field(payload, 'task_id'),
            project_id=_int_field(payload, 'project_id'),
            attachments=attachments,
            metadata=meta,
        )
        reply = chat_host.service_for(owner).send(owner, turn, with_tools=False)
        return ApiResponse.success(reply.to_dict(), 'Agent reply generated').to_response()
    except PersonalAgentError as exc:
        return _personal._error(exc)
