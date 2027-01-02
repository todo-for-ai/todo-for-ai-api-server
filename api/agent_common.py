"""
Agent API 公共工具
"""

import hmac
import hashlib
import os
import secrets
from datetime import datetime
from functools import wraps
from typing import Any, Optional
from flask import g, has_request_context, request
from sqlalchemy import inspect
from models import (
    db,
    Agent,
    AgentSession,
    AgentAuditEvent,
    AgentActivityEvent,
    Organization,
    Task,
)
from .base import ApiResponse


_AGENT_ACTIVITY_EVENTS_TABLE_AVAILABLE: Optional[bool] = None


def now_utc():
    return datetime.utcnow()


def generate_id(prefix):
    return f"{prefix}_{secrets.token_urlsafe(12)}"


def sign_link_payload(payload):
    secret = os.environ.get('AGENT_LINK_SIGNING_SECRET') or os.environ.get('SECRET_KEY', 'todo-for-ai-agent-secret')
    digest = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return digest


def get_workspace_or_404(workspace_id):
    workspace = db.session.get(Organization, workspace_id)
    if not workspace:
        return None, ApiResponse.not_found('Workspace not found').to_response()
    return workspace, None


def ensure_workspace_access(user, workspace):
    """访问判定委托 ``services.workspace_access.can_access_workspace``。

    HTTP 层只负责把布尔结果翻译成 403，规则本身不在 api 层。
    """
    from services.workspace_access import can_access_workspace

    if not can_access_workspace(user, workspace):
        return ApiResponse.forbidden('Access denied').to_response()
    return None


def ensure_agent_manage_access(user, agent):
    """能否管理该 Agent：Agent 归属用户本人，或所在工作区的 owner/admin。

    Agent 归属走 ``Agent.effective_owner_user_id()``（owner_id 优先、
    回退 creator_user_id），与其它调用点保持同一解析口径。
    """
    from services.workspace_access import can_manage_workspace

    if not user:
        return ApiResponse.forbidden('Access denied').to_response()

    if agent.effective_owner_user_id() == user.id:
        return None

    if can_manage_workspace(user, getattr(agent, 'workspace', None)):
        return None

    return ApiResponse.forbidden('Access denied').to_response()


def ensure_workspace_manage_access(user, workspace):
    """管理工作区（批量操作等）：委托 ``services.workspace_access.can_manage_workspace``。"""
    from services.workspace_access import can_manage_workspace

    if not can_manage_workspace(user, workspace):
        return ApiResponse.forbidden('Access denied').to_response()
    return None


def _to_int_optional(raw_value: Any) -> Optional[int]:
    if raw_value in (None, ''):
        return None
    try:
        return int(str(raw_value).strip())
    except Exception:
        return None


def _to_text_optional(raw_value: Any) -> Optional[str]:
    text = str(raw_value or '').strip()
    return text or None


def _derive_audit_level(risk_score: int, payload: dict) -> str:
    explicit = str(payload.get('audit_level') or payload.get('level') or '').strip().lower()
    if explicit in {'info', 'warn', 'error'}:
        return explicit
    if risk_score >= 50:
        return 'error'
    if risk_score >= 20:
        return 'warn'
    return 'info'


def _agent_activity_events_table_exists() -> bool:
    global _AGENT_ACTIVITY_EVENTS_TABLE_AVAILABLE
    if _AGENT_ACTIVITY_EVENTS_TABLE_AVAILABLE is not None:
        return _AGENT_ACTIVITY_EVENTS_TABLE_AVAILABLE
    try:
        _AGENT_ACTIVITY_EVENTS_TABLE_AVAILABLE = bool(
            inspect(db.engine).has_table('agent_activity_events')
        )
    except Exception:
        _AGENT_ACTIVITY_EVENTS_TABLE_AVAILABLE = False
    return _AGENT_ACTIVITY_EVENTS_TABLE_AVAILABLE


def _derive_primary_agent_id(
    actor_agent_id: Optional[int],
    target_agent_id: Optional[int],
    actor_type: Any,
    actor_id: Any,
    target_type: Any,
    target_id: Any,
) -> Optional[int]:
    if actor_agent_id is not None:
        return actor_agent_id
    if target_agent_id is not None:
        return target_agent_id

    actor_type_text = str(actor_type or '').strip().lower()
    target_type_text = str(target_type or '').strip().lower()
    if actor_type_text == 'agent':
        return _to_int_optional(actor_id)
    if target_type_text == 'agent':
        return _to_int_optional(target_id)
    return None


def _build_activity_message(event_type: Any, actor_type: Any, actor_id: Any, target_type: Any, target_id: Any) -> str:
    event_text = str(event_type or 'event').strip()
    actor_text = f"{str(actor_type or '').strip() or 'unknown'}:{str(actor_id or '').strip() or '-'}"
    target_text = f"{str(target_type or '').strip() or 'unknown'}:{str(target_id or '').strip() or '-'}"
    return f"{event_text} {actor_text} -> {target_text}"


def _write_agent_activity_event(
    *,
    workspace_id: Any,
    event_type: Any,
    level: str,
    actor_type: Any,
    actor_id: Any,
    target_type: Any,
    target_id: Any,
    source: str,
    payload_data: dict,
    task_id: Optional[int],
    project_id: Optional[int],
    run_id: Optional[str],
    attempt_id: Optional[str],
    correlation_id: Optional[str],
    request_id: Optional[str],
    actor_agent_id: Optional[int],
    target_agent_id: Optional[int],
) -> None:
    if not _agent_activity_events_table_exists():
        return
    workspace_id_int = _to_int_optional(workspace_id)
    if workspace_id_int is None:
        return

    event = AgentActivityEvent(
        workspace_id=workspace_id_int,
        agent_id=_derive_primary_agent_id(
            actor_agent_id=actor_agent_id,
            target_agent_id=target_agent_id,
            actor_type=actor_type,
            actor_id=actor_id,
            target_type=target_type,
            target_id=target_id,
        ),
        source=str(source or 'agent_audit')[:32],
        event_type=str(event_type or 'event')[:64],
        level=str(level or 'info')[:16],
        message=_build_activity_message(event_type, actor_type, actor_id, target_type, target_id)[:512],
        payload=payload_data,
        occurred_at=now_utc(),
        task_id=task_id,
        project_id=project_id,
        run_id=run_id,
        attempt_id=attempt_id,
        correlation_id=correlation_id,
        request_id=request_id,
        actor_type=_to_text_optional(actor_type),
        actor_id=_to_text_optional(actor_id),
        target_type=_to_text_optional(target_type),
        target_id=_to_text_optional(target_id),
    )
    db.session.add(event)


def _request_header(name):
    """读请求头；无请求上下文（后台线程/调度器/ORM 直写路径）时返回 None。

    修复：此前直接访问 request.headers，后台路径调用 write_agent_audit
    会抛 RuntimeError 且事件静默丢失。
    """
    if not has_request_context():
        return None
    return request.headers.get(name)


def write_agent_audit(event_type, actor_type, actor_id, target_type, target_id, workspace_id, payload=None, risk_score=0):
    payload_data = dict(payload or {}) if isinstance(payload, dict) else {}
    if payload and not isinstance(payload, dict):
        payload_data['raw_payload'] = str(payload)

    source = str(payload_data.get('audit_source') or payload_data.get('source') or 'api').strip().lower() or 'api'
    correlation_id = _to_text_optional(
        payload_data.get('correlation_id')
        or payload_data.get('trace_id')
        or _request_header('X-Correlation-ID')
        or _request_header('X-Trace-ID')
    )
    request_id = _to_text_optional(
        payload_data.get('request_id')
        or _request_header('X-Request-ID')
    )
    run_id = _to_text_optional(payload_data.get('run_id'))
    attempt_id = _to_text_optional(payload_data.get('attempt_id'))
    task_id = _to_int_optional(payload_data.get('task_id'))
    if task_id is None and str(target_type or '').strip().lower() == 'task':
        # task 目标事件的 target_id 就是任务 ID（历史调用方大量只传 target_id）
        task_id = _to_int_optional(target_id) or None
    project_id = _to_int_optional(payload_data.get('project_id'))
    if project_id is None and task_id is not None:
        # 项目详情页「最近动态」按 project_id/task_id 召回审计事件；
        # 调用方通常不带 project_id，这里按主键派生一次，保证项目维度可召回
        try:
            project_id = db.session.query(Task.project_id).filter(Task.id == task_id).scalar()
        except Exception:
            project_id = None
    duration_ms = _to_int_optional(payload_data.get('duration_ms'))
    error_code = _to_text_optional(payload_data.get('error_code'))

    actor_agent_id = _to_int_optional(payload_data.get('actor_agent_id'))
    if actor_agent_id is None and str(actor_type or '').strip().lower() == 'agent':
        actor_agent_id = _to_int_optional(actor_id)

    target_agent_id = _to_int_optional(payload_data.get('target_agent_id'))
    if target_agent_id is None and str(target_type or '').strip().lower() == 'agent':
        target_agent_id = _to_int_optional(target_id)

    event = AgentAuditEvent(
        workspace_id=workspace_id,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=str(actor_id),
        target_type=target_type,
        target_id=str(target_id),
        source=source,
        level=_derive_audit_level(int(risk_score or 0), payload_data),
        risk_score=risk_score,
        correlation_id=correlation_id,
        request_id=request_id,
        run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        project_id=project_id,
        actor_agent_id=actor_agent_id,
        target_agent_id=target_agent_id,
        duration_ms=duration_ms,
        error_code=error_code,
        payload=payload_data,
        ip=(request.remote_addr if has_request_context() else None),
        user_agent=(_request_header('User-Agent') or ''),
        occurred_at=now_utc(),
    )
    db.session.add(event)
    try:
        _write_agent_activity_event(
            workspace_id=workspace_id,
            event_type=event_type,
            level=_derive_audit_level(int(risk_score or 0), payload_data),
            actor_type=actor_type,
            actor_id=actor_id,
            target_type=target_type,
            target_id=target_id,
            source=source,
            payload_data=payload_data,
            task_id=task_id,
            project_id=project_id,
            run_id=run_id,
            attempt_id=attempt_id,
            correlation_id=correlation_id,
            request_id=request_id,
            actor_agent_id=actor_agent_id,
            target_agent_id=target_agent_id,
        )
    except Exception:
        # Keep legacy audit write non-blocking when new unified event table is unavailable.
        pass


def agent_session_required(f):
    """Agent 运行时鉴权：Bearer <agent_session_token>"""

    @wraps(f)
    def wrapped(*args, **kwargs):
        auth_header = request.headers.get('Authorization', '')
        if not auth_header.startswith('Bearer '):
            return ApiResponse.unauthorized('Missing or invalid authorization header').to_response()

        raw_token = auth_header.split(' ', 1)[1]
        session = AgentSession.verify_session_token(raw_token)
        if not session:
            return ApiResponse.unauthorized('Invalid or expired agent session token').to_response()

        agent = db.session.get(Agent, session.agent_id)
        if not agent:
            return ApiResponse.unauthorized('Agent is inactive').to_response()

        status_value = agent.status.value if hasattr(agent.status, 'value') else str(agent.status).lower()
        if status_value != 'active':
            return ApiResponse.unauthorized('Agent is inactive').to_response()

        g.current_agent = agent
        g.current_agent_session = session
        return f(*args, **kwargs)

    return wrapped
