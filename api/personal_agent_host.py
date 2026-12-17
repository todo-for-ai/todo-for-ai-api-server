"""Personal Agent 宿主适配（api 层）。

把独立包 ``personal-agent`` 接到本平台：ORM/记忆绑定、服务单例、
认证上下文映射、SSE/审计副作用、契约错误 → ``ApiResponse`` 形状。

放在 api 层而不是 services 层：它需要读取请求上下文（``g``）并调用
``api.*`` 的响应/推送工具，而 services 层不得 import api 层。
纯业务规则都在独立包里，这里没有个人代理的领域逻辑。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from flask import g

from models import db

from personal_agent.contracts import (
    AgentIdentity,
    CallerContext,
    ErrorCode,
    PersonalAgentAccessError,
    PersonalAgentError,
)
from personal_agent.platform import PlatformPersonalAgentService, bind
from personal_agent.platform import service as pa_service
from personal_agent.platform.http import error_status_code

import models as _models
from services.memory import store as memory_store


def caller_from_user(user) -> CallerContext:
    """真实 ``User`` 行 → ``CallerContext``（旧调用面/路由共用）。"""
    return CallerContext(user_id=int(user.id), kind='user')


def user_caller_from_request() -> CallerContext:
    """用户视角：``unified_auth_required`` 之后调用。"""
    from .agents._shared import get_current_user
    user = get_current_user()
    if user is None:
        raise PersonalAgentError('authentication required', ErrorCode.UNAUTHENTICATED)
    return caller_from_user(user)


def agent_caller_from_request() -> CallerContext:
    """运行时视角：``g.current_agent`` 由 ``agent_session_required`` 填充。"""
    agent = getattr(g, 'current_agent', None)
    if agent is None:
        raise PersonalAgentError('Agent session required', ErrorCode.UNAUTHENTICATED)
    owner_id = getattr(agent, 'owner_id', None)
    if owner_id is None:
        raise PersonalAgentError('Agent has no owner', ErrorCode.NOT_FOUND)
    return CallerContext(user_id=int(owner_id), agent_id=int(agent.id), kind='agent')


# ── 服务单例 + 宿主副作用 hooks ─────────────────────────────────────

_SERVICE = PlatformPersonalAgentService()


def get_service() -> PlatformPersonalAgentService:
    return _SERVICE


def _queue_message_sse(target_profile, message_row, payload):
    from .agents._shared import _queue_sse, flush_sse_notifications
    _queue_sse(target_profile.user_id, 'personal_agent.message', payload)
    flush_sse_notifications()


def _after_delegation(delegation_row):
    from .agents._shared import _queue_sse, flush_sse_notifications
    payload = dict(getattr(delegation_row, 'payload', {}) or {})
    _queue_sse(delegation_row.to_user_id, 'personal_agent.delegation',
               payload or {'delegation_id': delegation_row.id})
    flush_sse_notifications()


_SERVICE.add_hook('after_message', _queue_message_sse)
_SERVICE.add_hook('after_delegation', _after_delegation)


# ── 一次性绑定（ORM + 记忆服务）────────────────────────────────────

bind(db, _models, memory_store)


# ── 错误形状 ───────────────────────────────────────────────────────

def personal_error_response(exc: PersonalAgentError):
    """契约错误 → 本平台 ``ApiResponse`` 形状（历史报文不变）。"""
    from .base import ApiResponse
    status = getattr(exc, 'http_status', None) or error_status_code(exc)
    message = str(exc) or exc.code.value
    if exc.code is ErrorCode.UNAUTHENTICATED:
        return ApiResponse.unauthorized(message).to_response()
    if exc.code is ErrorCode.ACCESS_DENIED:
        return ApiResponse.forbidden(message).to_response()
    if exc.code is ErrorCode.NOT_FOUND and status == 404:
        return ApiResponse.not_found(message).to_response()
    return ApiResponse.error(message, status).to_response()


# ── pull 下发个人代理身份 ─────────────────────────────────────────

def build_personal_agent_ref(agent) -> Optional[Dict[str, Any]]:
    """若该 Agent 绑定了 Personal Agent profile，返回运行时身份；否则 None。"""
    profile = pa_service.get_profile_by_agent(agent.id)
    if profile is None:
        return None
    return {
        'profile_id': profile.id,
        'user_id': profile.user_id,
        'workspace_id': profile.workspace_id,
        'display_name': profile.display_name,
        'persona': profile.persona or '',
        'language': profile.language,
        'timezone': profile.timezone,
        'auto_accept_delegations': bool(profile.auto_accept_delegations),
        'inbox_enabled': bool(profile.is_enabled),
        'inbox_path': '/agent/personal/inbox',
        'context_path': '/agent/personal/context',
    }


__all__ = [
    'AgentIdentity',
    'CallerContext',
    'PersonalAgentAccessError',
    'PersonalAgentError',
    'agent_caller_from_request',
    'build_personal_agent_ref',
    'caller_from_user',
    'get_service',
    'personal_error_response',
    'user_caller_from_request',
]
