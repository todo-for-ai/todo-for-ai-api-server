"""
Client Sessions API.

接收外部编码客户端（Claude Code / Codex / OpenCode 等）通过
``agent_clients`` hooks / reporter 上报的会话生命周期与进度事件，
并为前端「会话看板」提供查询端点。

端点（挂载在 /todo-for-ai/api/v1 下，路由前缀 /client-sessions）：
- POST /client-sessions/register
- POST /client-sessions/<session_key>/heartbeat
- POST /client-sessions/<session_key>/progress
- POST /client-sessions/<session_key>/end
- POST /client-sessions/<session_key>/usage
- GET  /client-sessions/<session_key>/events
- POST /client-sessions/<session_key>/commands   (用户在平台侧下发接管指令)
- GET  /client-sessions/<session_key>/commands   (本地客户端轮询 / 用户查看)
- POST /client-sessions/<session_key>/commands/<id>/ack
- GET  /client-sessions
- GET  /client-sessions/clients
- GET  /client-sessions/<session_key>
"""

import os
from datetime import datetime
from functools import wraps

from flask import Blueprint, g, request

from core.auth import unified_auth_required
from models import (
    Agent,
    AgentSession,
    ApiToken,
    CLIENT_SESSION_BUDGET_POLICIES,
    CLIENT_SESSION_COMMAND_KINDS,
    CLIENT_SESSION_COMMAND_STATUSES,
    CLIENT_SESSION_STATES,
    CLIENT_SESSION_TERMINAL_STATES,
    ClientSession,
    ClientSessionCommand,
    ClientSessionEvent,
    Project,
    ProjectMember,
    Task,
    User,
    db,
)
from .base import ApiResponse

try:  # 独立包；缺失时降级为纯字符串 client key
    from agent_clients import list_adapters as _list_adapters
    from agent_clients import canonical_key as _canonical_key
except Exception:  # pragma: no cover - 仅缺包时触发
    _list_adapters = None
    _canonical_key = None


client_sessions_bp = Blueprint('client_sessions', __name__)


def _bearer_token():
    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith('Bearer '):
        return auth_header.split(' ', 1)[1].strip()
    return request.args.get('token')


def client_sessions_auth_required(f):
    """客户端会话鉴权：API Token / AgentSession（ags_）/ JWT。

    AgentSession 令牌来自 agent-runtime 等宿主，按 Agent 的 owner_id
    （回退 creator_user_id）归属到用户，使宿主托管的 Claude Code 进程
    可以上报到该用户的会话看板，而无需把用户 API Token 暴露给子进程。
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        token = _bearer_token()
        if token:
            api_token = ApiToken.verify_token(token)
            if api_token:
                g.current_token = api_token
                g.current_user = api_token.user
                g.auth_method = 'api_token'
                return f(*args, **kwargs)
            agent_session = AgentSession.verify_session_token(token)
            if agent_session is not None:
                agent = db.session.get(Agent, agent_session.agent_id)
                status = str(getattr(agent.status, 'value', agent.status)).lower() if agent else ''
                if agent is not None and status == 'active':
                    owner_id = agent.owner_id or agent.creator_user_id
                    user = db.session.get(User, owner_id) if owner_id else None
                    if user is not None and user.is_active():
                        g.current_token = None
                        g.current_user = user
                        g.current_agent = agent
                        g.current_agent_session = agent_session
                        g.auth_method = 'agent_session'
                        return f(*args, **kwargs)
        # 其余情况交给统一鉴权（JWT / API Token / 401）
        return unified_auth_required(f)(*args, **kwargs)

    return decorated_function

_TERMINAL_STATES = set(CLIENT_SESSION_TERMINAL_STATES)
_VALID_STATES = set(CLIENT_SESSION_STATES)
_VALID_COMMAND_KINDS = set(CLIENT_SESSION_COMMAND_KINDS)
_VALID_COMMAND_STATUSES = set(CLIENT_SESSION_COMMAND_STATUSES)
_ACK_STATUSES = {'done', 'failed', 'ignored'}
_VALID_BUDGET_POLICIES = set(CLIENT_SESSION_BUDGET_POLICIES)
_BUDGET_INT_KEYS = ('time_budget_seconds', 'token_budget')
_BUDGET_FLOAT_KEYS = ('cost_budget_usd',)
_BUDGET_ADD_KEYS = ('add_time_seconds', 'add_tokens', 'add_cost_usd')
_BUDGET_KEYS = set(_BUDGET_INT_KEYS + _BUDGET_FLOAT_KEYS + _BUDGET_ADD_KEYS + ('budget_policy',))
_MAX_MESSAGE_LENGTH = 20000


def _utcnow():
    return datetime.utcnow()


def _stale_seconds():
    try:
        from flask import current_app
        return int(current_app.config.get(
            'REMOTE_ONLINE_WINDOW_SECONDS',
            os.environ.get('REMOTE_ONLINE_WINDOW_SECONDS', '90'),
        ))
    except Exception:
        return int(os.environ.get('REMOTE_ONLINE_WINDOW_SECONDS', '90'))


def _current_user_id():
    user = getattr(g, 'current_user', None)
    return getattr(user, 'id', None) if user is not None else None


def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _normalize_client(value):
    raw = str(value or 'claude_code').strip().lower()
    if not raw:
        raw = 'claude_code'
    if _canonical_key is not None:
        try:
            found = _canonical_key(raw)
            if found:
                return found[:32]
        except Exception:
            pass
    return raw.replace(' ', '_')[:32]


def _normalize_state(value, default=None):
    if value is None:
        return default, None
    state = str(value).strip().lower()
    if state not in _VALID_STATES:
        return None, f"invalid state: {value}"
    return state, None


def _clamp_percent(value):
    if value is None:
        return None
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, number))


def _project_accessible(user_id, project_id):
    project = Project.query.get(project_id)
    if project is None:
        return None, 'project not found'
    if project.owner_id == user_id:
        return project, None
    member = ProjectMember.query.filter_by(
        project_id=project_id, user_id=user_id,
    ).first()
    if member is not None and str(getattr(member.status, 'value', member.status)).lower() == 'active':
        return project, None
    return None, 'access denied'


def _validate_task_project(user_id, task_id, project_id):
    """校验 task/project 归属，返回 (task, project, error_response_or_None)。"""
    project = None
    if project_id is not None:
        project, err = _project_accessible(user_id, project_id)
        if err == 'project not found':
            return None, None, ApiResponse.not_found('Project not found').to_response()
        if err:
            return None, None, ApiResponse.forbidden('Access denied to project').to_response()
    task = None
    if task_id is not None:
        task = Task.query.get(task_id)
        if task is None:
            return None, None, ApiResponse.not_found('Task not found').to_response()
        if project is not None and task.project_id != project.id:
            return None, None, ApiResponse.error('Task does not belong to project', code=400).to_response()
        if project is None:
            project, err = _project_accessible(user_id, task.project_id)
            if err:
                return None, None, ApiResponse.forbidden('Access denied to task').to_response()
    return task, project, None


def _find_session(user_id, session_key):
    return ClientSession.query.filter_by(
        user_id=user_id, session_key=session_key,
    ).first()


def _apply_fields(session, data, now):
    """把请求体中出现的字段写入会话，返回错误信息或 None。"""
    if 'title' in data and data.get('title') is not None:
        session.title = str(data.get('title'))[:255]
    if 'cwd' in data and data.get('cwd') is not None:
        session.cwd = str(data.get('cwd'))[:512]
    if 'pid' in data and data.get('pid') is not None:
        try:
            session.pid = int(data.get('pid'))
        except (TypeError, ValueError):
            pass
    if 'model' in data and data.get('model') is not None:
        session.model = str(data.get('model'))[:128]
    if 'parent_session_key' in data and data.get('parent_session_key') is not None:
        session.parent_session_key = str(data.get('parent_session_key'))[:128]
    if 'state' in data and data.get('state') is not None:
        state, err = _normalize_state(data.get('state'))
        if err:
            return err
        session.state = state
        if state in _TERMINAL_STATES:
            session.ended_at = session.ended_at or now
        else:
            session.ended_at = None
    if 'progress_percent' in data and data.get('progress_percent') is not None:
        pct = _clamp_percent(data.get('progress_percent'))
        if pct is not None:
            session.progress_percent = pct
    if 'progress_note' in data and data.get('progress_note') is not None:
        session.progress_note = str(data.get('progress_note'))[:512]
    if 'metadata' in data and isinstance(data.get('metadata'), dict):
        merged = dict(session.extra or {})
        merged.update(data.get('metadata'))
        session.extra = merged
    return _apply_budget_fields(session, data)


def _budget_source(data):
    """预算字段既支持平铺在请求体，也支持放在 ``budget`` 子对象里。"""
    source = {}
    nested = data.get('budget')
    if isinstance(nested, dict):
        source.update(nested)
    for key in _BUDGET_KEYS:
        if key in data:
            source[key] = data[key]
    return source


def _parse_non_negative_int(value, field):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None, f'invalid {field}'
    if number < 0:
        return None, f'{field} must be >= 0'
    return number, None


def _parse_non_negative_float(value, field):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, f'invalid {field}'
    if number < 0 or number != number:  # NaN
        return None, f'{field} must be >= 0'
    return number, None


def _apply_budget_fields(session, data):
    """把请求体中出现的预算字段写入会话，返回错误信息或 None。"""
    source = _budget_source(data)
    if not source:
        return None
    for key in _BUDGET_INT_KEYS:
        if key in source:
            if source[key] is None:
                setattr(session, key, None)
            else:
                number, err = _parse_non_negative_int(source[key], key)
                if err:
                    return err
                setattr(session, key, number)
    for key in _BUDGET_FLOAT_KEYS:
        if key in source:
            if source[key] is None:
                setattr(session, key, None)
            else:
                number, err = _parse_non_negative_float(source[key], key)
                if err:
                    return err
                setattr(session, key, number)
    add_map = (
        ('add_time_seconds', 'time_budget_seconds', 'used_seconds'),
        ('add_tokens', 'token_budget', 'used_tokens'),
        ('add_cost_usd', 'cost_budget_usd', 'used_cost_usd'),
    )
    for add_key, limit_key, used_key in add_map:
        if add_key in source and source[add_key] is not None:
            if limit_key in ('time_budget_seconds', 'token_budget'):
                delta, err = _parse_non_negative_int(source[add_key], add_key)
            else:
                delta, err = _parse_non_negative_float(source[add_key], add_key)
            if err:
                return err
            current = getattr(session, limit_key)
            if current is None:
                current = getattr(session, used_key) or 0
            setattr(session, limit_key, current + delta)
    if 'budget_policy' in source and source['budget_policy'] is not None:
        policy = str(source['budget_policy']).strip().lower()
        if policy not in _VALID_BUDGET_POLICIES:
            return 'budget_policy must be one of pause/stop'
        session.budget_policy = policy
    return None


def _has_budget_fields(payload):
    return bool(_budget_source(payload))


def _budget_summary(payload):
    parts = []
    if payload.get('time_budget_seconds') is not None:
        parts.append(f"时间 {payload['time_budget_seconds']}s")
    if payload.get('token_budget') is not None:
        parts.append(f"Token {payload['token_budget']}")
    if payload.get('cost_budget_usd') is not None:
        parts.append(f"费用 ${payload['cost_budget_usd']}")
    if payload.get('budget_policy'):
        parts.append(f"策略 {payload['budget_policy']}")
    return '、'.join(parts) or '清空预算'


def _budget_command_payload(session):
    return {
        'time_budget_seconds': session.time_budget_seconds,
        'token_budget': session.token_budget,
        'cost_budget_usd': session.cost_budget_usd,
        'budget_policy': session.budget_policy or 'pause',
    }


@client_sessions_bp.route('/client-sessions/register', methods=['POST'])
@client_sessions_auth_required
def register_client_session():
    user_id = _current_user_id()
    data = _json_body()
    session_key = str(data.get('session_key') or '').strip()
    if not session_key:
        return ApiResponse.error('session_key is required', code=400).to_response()
    if len(session_key) > 128:
        return ApiResponse.error('session_key too long (max 128)', code=400).to_response()

    task_id = data.get('task_id')
    project_id = data.get('project_id')
    try:
        task_id = int(task_id) if task_id is not None else None
    except (TypeError, ValueError):
        return ApiResponse.error('invalid task_id', code=400).to_response()
    try:
        project_id = int(project_id) if project_id is not None else None
    except (TypeError, ValueError):
        return ApiResponse.error('invalid project_id', code=400).to_response()

    task, project, err_resp = _validate_task_project(user_id, task_id, project_id)
    if err_resp is not None:
        return err_resp

    now = _utcnow()
    session = _find_session(user_id, session_key)
    if session is None:
        session = ClientSession(
            user_id=user_id,
            session_key=session_key,
            client=_normalize_client(data.get('client')),
            state='running',
            progress_percent=0,
            started_at=now,
            last_heartbeat_at=now,
            created_by=str(user_id),
        )
        db.session.add(session)
    else:
        if data.get('client'):
            session.client = _normalize_client(data.get('client'))
        if session.started_at is None:
            session.started_at = now
    if task is not None:
        session.task_id = task.id
    if project is not None:
        session.project_id = project.id
    session.last_heartbeat_at = now
    error = _apply_fields(session, data, now)
    if error:
        db.session.rollback()
        return ApiResponse.error(error, code=400).to_response()
    if 'state' not in data or data.get('state') is None:
        session.state = 'running'
        session.ended_at = None
    db.session.commit()
    return ApiResponse.success(
        session.to_client_dict(stale_seconds=_stale_seconds()),
        message='Session registered',
    ).to_response()


@client_sessions_bp.route('/client-sessions/<session_key>/heartbeat', methods=['POST'])
@client_sessions_auth_required
def heartbeat_client_session(session_key):
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    data = _json_body()
    now = _utcnow()
    session.last_heartbeat_at = now
    error = _apply_fields(session, data, now)
    if error:
        db.session.rollback()
        return ApiResponse.error(error, code=400).to_response()
    db.session.commit()
    return ApiResponse.success(
        session.to_client_dict(stale_seconds=_stale_seconds()),
        message='Heartbeat recorded',
    ).to_response()


@client_sessions_bp.route('/client-sessions/<session_key>/progress', methods=['POST'])
@client_sessions_auth_required
def progress_client_session(session_key):
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    data = _json_body()
    now = _utcnow()

    state, state_err = _normalize_state(data.get('state'))
    if state_err:
        return ApiResponse.error(state_err, code=400).to_response()
    percent = _clamp_percent(data.get('percent'))
    kind = str(data.get('kind') or 'note').strip()[:32] or 'note'
    message = data.get('message')
    message = str(message) if message is not None else None
    tool_name = data.get('tool_name')
    tool_name = str(tool_name)[:128] if tool_name is not None else None
    tool_input = data.get('tool_input') if isinstance(data.get('tool_input'), dict) else None
    usage = data.get('usage') if isinstance(data.get('usage'), dict) else None

    event = ClientSessionEvent(
        session_id=session.id,
        session_key=session.session_key,
        user_id=user_id,
        kind=kind,
        message=message,
        percent=percent,
        state=state or session.state,
        tool_name=tool_name,
        tool_input=tool_input,
        usage=usage,
        created_by=str(user_id),
    )
    db.session.add(event)

    session.last_heartbeat_at = now
    if percent is not None:
        session.progress_percent = percent
    if state:
        session.state = state
        if state in _TERMINAL_STATES:
            session.ended_at = session.ended_at or now
        else:
            session.ended_at = None
    if message is not None:
        session.progress_note = message[:512]
    db.session.commit()
    return ApiResponse.success(
        {'event': event.to_dict(), 'session': session.to_client_dict(
            stale_seconds=_stale_seconds())},
        message='Progress recorded',
    ).to_response()


@client_sessions_bp.route('/client-sessions/<session_key>/end', methods=['POST'])
@client_sessions_auth_required
def end_client_session(session_key):
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    data = _json_body()
    state = str(data.get('state') or 'completed').strip().lower()
    if state not in _TERMINAL_STATES:
        return ApiResponse.error(
            'state must be one of completed/failed/stopped', code=400,
        ).to_response()
    now = _utcnow()
    session.state = state
    session.ended_at = now
    session.last_heartbeat_at = now
    if data.get('progress_note') is not None:
        session.progress_note = str(data.get('progress_note'))[:512]
    if data.get('progress_percent') is not None:
        pct = _clamp_percent(data.get('progress_percent'))
        if pct is not None:
            session.progress_percent = pct
    if data.get('metadata') is not None:
        _apply_fields(session, {'metadata': data.get('metadata')}, now)
    db.session.commit()
    return ApiResponse.success(
        session.to_client_dict(stale_seconds=_stale_seconds()),
        message='Session ended',
    ).to_response()


@client_sessions_bp.route('/client-sessions/<session_key>/usage', methods=['POST'])
@client_sessions_auth_required
def report_client_session_usage(session_key):
    """客户端上报用量增量（tokens / 活跃秒数 / 费用），用于预算控制。"""
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    data = _json_body()
    mode = str(data.get('mode') or 'delta').strip().lower()
    if mode not in ('delta', 'set'):
        return ApiResponse.error('mode must be delta or set', code=400).to_response()

    parsed = {}
    for key in ('input_tokens', 'output_tokens', 'cache_read_input_tokens',
                'cache_creation_input_tokens', 'tokens', 'billable_tokens'):
        if key in data and data.get(key) is not None:
            number, err = _parse_non_negative_int(data[key], key)
            if err:
                return ApiResponse.error(err, code=400).to_response()
            parsed[key] = number
    cost, err = _parse_non_negative_float(data.get('cost_usd', 0) or 0, 'cost_usd')
    if err:
        return ApiResponse.error(err, code=400).to_response()
    elapsed, err = _parse_non_negative_float(
        data.get('elapsed_seconds', 0) or 0, 'elapsed_seconds')
    if err:
        return ApiResponse.error(err, code=400).to_response()

    if 'billable_tokens' in parsed:
        billable = parsed['billable_tokens']
    elif 'tokens' in parsed:
        billable = parsed['tokens']
    else:
        billable = parsed.get('input_tokens', 0) + parsed.get('output_tokens', 0)

    now = _utcnow()
    extra = dict(session.extra or {})
    breakdown = dict(extra.get('usage') or {}) if mode == 'delta' else {}
    for key in ('input_tokens', 'output_tokens',
                'cache_read_input_tokens', 'cache_creation_input_tokens'):
        breakdown[key] = int(breakdown.get(key, 0) or 0) + int(parsed.get(key, 0))
    extra['usage'] = breakdown

    if mode == 'set':
        session.used_tokens = billable
        session.used_seconds = int(round(elapsed))
        session.used_cost_usd = cost
    else:
        session.used_tokens = int(session.used_tokens or 0) + billable
        session.used_seconds = int(session.used_seconds or 0) + int(round(elapsed))
        session.used_cost_usd = float(session.used_cost_usd or 0) + cost
    session.extra = extra
    session.last_heartbeat_at = now
    db.session.commit()
    return ApiResponse.success({
        'session': session.to_client_dict(stale_seconds=_stale_seconds()),
        'budget': session.budget_dict(),
    }, message='Usage recorded').to_response()


@client_sessions_bp.route('/client-sessions/<session_key>/events', methods=['GET'])
@client_sessions_auth_required
def list_client_session_events(session_key):
    """按 id 增量拉取会话事件流（前端时间线轮询）。"""
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    try:
        after_id = max(int(request.args.get('after_id', 0)), 0)
    except (TypeError, ValueError):
        after_id = 0
    try:
        limit = int(request.args.get('limit', 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 200))
    rows = (
        ClientSessionEvent.query
        .filter(ClientSessionEvent.session_id == session.id,
                ClientSessionEvent.id > after_id)
        .order_by(ClientSessionEvent.id.asc())
        .limit(limit + 1)
        .all()
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    return ApiResponse.success({
        'items': [e.to_dict() for e in rows],
        'last_id': rows[-1].id if rows else after_id,
        'has_more': has_more,
    }).to_response()


@client_sessions_bp.route('/client-sessions/<session_key>/commands', methods=['POST'])
@client_sessions_auth_required
def create_client_session_command(session_key):
    """平台用户向本地会话下发接管指令：message/interrupt/stop/resume/takeover/handback/budget。"""
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    if session.is_terminal:
        return ApiResponse.error(
            f'session is {session.state}; cannot accept commands', code=409,
        ).to_response()
    data = _json_body()
    kind = str(data.get('kind') or '').strip().lower()
    if kind not in _VALID_COMMAND_KINDS:
        return ApiResponse.error(
            'kind must be one of message/interrupt/stop/resume/takeover/handback/budget', code=400,
        ).to_response()
    raw_payload = data.get('payload')
    if raw_payload is None:
        raw_payload = {}
    if not isinstance(raw_payload, dict):
        return ApiResponse.error('payload must be an object', code=400).to_response()

    now = _utcnow()
    payload = {}
    event_kind = 'command'
    event_message = None
    if kind == 'message':
        text = raw_payload.get('text')
        if text is None:
            text = data.get('message') or data.get('content')
        text = str(text or '').strip()
        if not text:
            return ApiResponse.error('payload.text is required', code=400).to_response()
        if len(text) > _MAX_MESSAGE_LENGTH:
            return ApiResponse.error(
                f'payload.text too long (max {_MAX_MESSAGE_LENGTH})', code=400,
            ).to_response()
        payload = {'text': text}
        event_kind = 'user_message'
        event_message = text
    elif kind == 'budget':
        if not _has_budget_fields(raw_payload):
            return ApiResponse.error(
                'budget command requires budget fields', code=400,
            ).to_response()
        err = _apply_budget_fields(session, raw_payload)
        if err:
            db.session.rollback()
            return ApiResponse.error(err, code=400).to_response()
        payload = _budget_command_payload(session)
        event_message = f"平台更新预算：{_budget_summary(payload)}"
    elif kind in ('interrupt', 'stop', 'resume', 'takeover', 'handback'):
        reason = raw_payload.get('reason') or raw_payload.get('text')
        if reason:
            payload = {'reason': str(reason)[:500]}
        if kind == 'takeover' and raw_payload.get('interrupt'):
            payload['interrupt'] = True
        event_message = {
            'interrupt': '平台发送中断指令',
            'stop': '平台发送停止指令',
            'resume': '平台发送恢复指令',
            'takeover': '平台发送人类接管指令',
            'handback': '平台发送交还自动模式指令',
        }[kind]
        if payload.get('interrupt'):
            event_message += "（并中断当前轮次）"
        if payload.get('reason'):
            event_message = f"{event_message}：{payload['reason']}"

    command = ClientSessionCommand(
        session_id=session.id,
        session_key=session.session_key,
        user_id=user_id,
        kind=kind,
        payload=payload,
        status='pending',
        created_by=str(user_id),
    )
    db.session.add(command)
    event = ClientSessionEvent(
        session_id=session.id,
        session_key=session.session_key,
        user_id=user_id,
        kind=event_kind,
        message=event_message,
        percent=session.progress_percent,
        state=session.state,
        created_by=str(user_id),
    )
    db.session.add(event)
    db.session.commit()
    return ApiResponse.success({
        'command': command.to_dict(),
        'event': event.to_dict(),
        'session': session.to_client_dict(stale_seconds=_stale_seconds()),
    }, message='Command queued').to_response()


@client_sessions_bp.route('/client-sessions/<session_key>/commands', methods=['GET'])
@client_sessions_auth_required
def list_client_session_commands(session_key):
    """查询指令历史。``consume=1`` 供本地客户端拉取并标记 pending 为 delivered。"""
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    try:
        after_id = max(int(request.args.get('after_id', 0)), 0)
    except (TypeError, ValueError):
        after_id = 0
    try:
        limit = int(request.args.get('limit', 50))
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))
    consume = request.args.get('consume', '').lower() in ('1', 'true', 'yes')
    status_filter = (request.args.get('status') or '').strip().lower() or None

    query = ClientSessionCommand.query.filter_by(
        session_id=session.id, user_id=user_id,
    ).filter(ClientSessionCommand.id > after_id)
    if consume:
        query = query.filter(ClientSessionCommand.status == 'pending')
    elif status_filter in _VALID_COMMAND_STATUSES:
        query = query.filter(ClientSessionCommand.status == status_filter)
    rows = query.order_by(ClientSessionCommand.id.asc()).limit(limit + 1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    if consume and rows:
        now = _utcnow()
        for row in rows:
            row.status = 'delivered'
            row.delivered_at = now
        db.session.commit()
    return ApiResponse.success({
        'items': [c.to_dict() for c in rows],
        'last_id': rows[-1].id if rows else after_id,
        'has_more': has_more,
    }).to_response()


@client_sessions_bp.route(
    '/client-sessions/<session_key>/commands/<int:command_id>/ack', methods=['POST'])
@client_sessions_auth_required
def ack_client_session_command(session_key, command_id):
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    command = ClientSessionCommand.query.filter_by(
        id=command_id, session_id=session.id, user_id=user_id,
    ).first()
    if command is None:
        return ApiResponse.not_found('Command not found').to_response()
    data = _json_body()
    status = str(data.get('status') or 'done').strip().lower()
    if status not in _ACK_STATUSES:
        return ApiResponse.error('status must be one of done/failed/ignored', code=400).to_response()
    command.status = status
    if data.get('result') is not None:
        command.result = str(data.get('result'))[:4000]
    command.completed_at = _utcnow()
    db.session.commit()
    return ApiResponse.success({'command': command.to_dict()}, message='Command acked').to_response()


@client_sessions_bp.route('/client-sessions', methods=['GET'])
@client_sessions_auth_required
def list_client_sessions():
    user_id = _current_user_id()
    stale_seconds = _stale_seconds()
    query = ClientSession.query.filter_by(user_id=user_id)

    client_filter = request.args.get('client')
    if client_filter:
        query = query.filter(ClientSession.client == _normalize_client(client_filter))
    task_id = request.args.get('task_id', type=int)
    if task_id is not None:
        query = query.filter(ClientSession.task_id == task_id)
    project_id = request.args.get('project_id', type=int)
    if project_id is not None:
        query = query.filter(ClientSession.project_id == project_id)

    state_filter = (request.args.get('state') or '').strip().lower() or None
    active_only = request.args.get('active_only', '').lower() in ('1', 'true', 'yes')
    include_ended = request.args.get('include_ended', '').lower() in ('1', 'true', 'yes')
    if include_ended:
        active_only = False
    if state_filter in _VALID_STATES:
        query = query.filter(ClientSession.state == state_filter)

    rows = query.order_by(ClientSession.last_heartbeat_at.desc(),
                          ClientSession.id.desc()).all()
    now = _utcnow()
    summary = {}
    filtered = []
    for row in rows:
        eff = row.effective_state(now=now, stale_seconds=stale_seconds)
        summary[eff] = summary.get(eff, 0) + 1
        if active_only and row.is_terminal:
            continue
        if state_filter and state_filter not in _VALID_STATES and eff != state_filter:
            continue
        filtered.append(row)

    total = len(filtered)
    try:
        offset = max(int(request.args.get('offset', 0)), 0)
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(request.args.get('limit', 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 500))
    page_rows = filtered[offset:offset + limit]
    return ApiResponse.success({
        'items': [s.to_client_dict(now=now, stale_seconds=stale_seconds)
                  for s in page_rows],
        'total': total,
        'offset': offset,
        'limit': limit,
        'summary': summary,
        'stale_seconds': stale_seconds,
    }).to_response()


@client_sessions_bp.route('/client-sessions/clients', methods=['GET'])
@client_sessions_auth_required
def list_client_catalog():
    user_id = _current_user_id()
    counts = {}
    for row in ClientSession.query.filter_by(user_id=user_id).all():
        counts[row.client] = counts.get(row.client, 0) + 1
    items = []
    if _list_adapters is not None:
        for adapter in _list_adapters():
            items.append({
                'key': adapter.key,
                'display_name': adapter.display_name,
                'aliases': list(getattr(adapter, 'aliases', ()) or ()),
                'base_command': getattr(adapter, 'base_command', ''),
                'capabilities': adapter.capabilities.to_dict(),
                'session_count': counts.get(adapter.key, 0),
            })
    return ApiResponse.success({'items': items}).to_response()


@client_sessions_bp.route('/client-sessions/<session_key>', methods=['GET'])
@client_sessions_auth_required
def get_client_session(session_key):
    user_id = _current_user_id()
    session = _find_session(user_id, session_key)
    if session is None:
        return ApiResponse.not_found('Client session not found').to_response()
    try:
        event_limit = int(request.args.get('event_limit', 50))
    except (TypeError, ValueError):
        event_limit = 50
    return ApiResponse.success(
        session.to_client_dict(
            include_events=True,
            event_limit=event_limit,
            stale_seconds=_stale_seconds(),
        )
    ).to_response()
