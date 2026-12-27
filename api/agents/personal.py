
"""兼容注册：把历史用户视角端点挂回 ``agents_bp``（路径/端点名不变）。

实现已迁到独立包 ``personal-agent``；完整路由定义在
``personal_agent.platform.routes``，本文件只做「注册 + 宿主认证/错误形状」。
"""

from __future__ import annotations

from flask import request

from ._shared import (
    agents_bp,
    ApiResponse,
    AuditLog,
    _client_ip,
    get_current_user,
    unified_auth_required,
)
from .. import personal_agent_host as host
from services import personal_agent as pa  # noqa: F401  (旧调用面兼容)


def _svc():
    return host.get_service()


def _caller():
    return host.user_caller_from_request()


def _error(exc):
    return host.personal_error_response(exc)


def _query_int(name, default=None):
    value = request.args.get(name)
    if value is None or value == '':
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _body():
    payload = request.get_json(silent=True) if request.is_json else None
    return payload if isinstance(payload, dict) else {}


def _unknown(payload, allowed):
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        return ApiResponse.error(f"Unknown fields: {', '.join(unknown)}", 400).to_response()
    return None


def _int_field(payload, key, required=True):
    if key not in payload or payload[key] is None:
        return None if not required else False
    try:
        return int(payload[key])
    except (TypeError, ValueError):
        return False


def _message_id_field(payload, key):
    """消息发送专用：接受正整数（含数字字符串），拒绝 bool/非正数/小数。"""
    raw = payload.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(key)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(key)
    if isinstance(raw, float) and raw != value:
        raise ValueError(key)
    if value <= 0:
        raise ValueError(key)
    return value


def _audit(action, resource_id, **detail):
    """审计：resource_id 必填（与历史实现一致，便于按资源回溯）。"""
    user = get_current_user()
    AuditLog.record(
        action=action, resource_type='agent', resource_id=resource_id,
        actor_type='user', actor_user_id=user.id if user else None,
        detail=detail, ip_address=_client_ip(),
    )


# ───────────────────────── 我的 Personal Agent ─────────────────────

@agents_bp.route('/personal', methods=['GET'])
@unified_auth_required
def get_my_personal_agent():
    try:
        identity, created = _svc().provision(
            _caller(), workspace_id=_query_int('workspace_id'))
        data = identity.to_dict()
        data['created'] = created
        data.update(_svc().profile_extras(_caller()) or {})
        data['push'] = _push_view(_caller())
        return ApiResponse.success(data, 'Personal Agent ready').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal', methods=['PUT'])
@unified_auth_required
def update_my_personal_agent():
    try:
        payload = _body()
        own = _unknown(payload, set(_svc().update_profile_fields()))
        if own is not None:
            return own
        if 'settings' in payload:
            from api.personal_agent_settings import normalize_agent_settings
            cleaned, err = normalize_agent_settings(payload.get('settings'))
            if err:
                return ApiResponse.error(err, 400).to_response()
            payload = dict(payload)
            payload['settings'] = cleaned
        identity = _svc().update_profile(_caller(), payload)
        data = identity.to_dict()
        data.update(_svc().profile_extras(_caller()) or {})
        data['push'] = _push_view(_caller())
        _audit('personal_agent.profile.updated', identity.profile_id,
               fields=sorted(payload))
        return ApiResponse.success(data, 'Personal Agent updated').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


def _push_view(caller) -> dict:
    """当前用户主动推送的生效视图：设置值 + 线程是否在跑 + 上次推送时间。"""
    from api import personal_agent_digest as digest
    from api import personal_agent_host as pa_host
    _, profile = pa_host.get_service()._owner_profile(caller, provision=True)
    settings = digest.push_settings(profile)
    in_process = digest.is_running()
    result = {
        'enabled': bool(settings['enabled']),
        'interval_minutes': settings['interval_minutes'],
        # 线程没起（多 worker / 运维关停）时不代表用户设置被忽略：
        # 手动 POST /agents/personal/chat/digest 与 GET /reminders 仍会补发
        'scheduler_running': in_process,
        'effective': bool(settings['enabled']) and in_process,
    }
    last = digest.last_push_at(profile)
    result['last_push_at'] = last.isoformat() if last else None
    return result


@agents_bp.route('/personal/push', methods=['GET'])
@unified_auth_required
def get_personal_agent_push():
    """查看主动推送是否生效（设置、线程状态、上次推送时间）。"""
    try:
        return ApiResponse.success(_push_view(_caller()),
                                   'Personal Agent push settings').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/push/history', methods=['GET'])
@unified_auth_required
def get_personal_agent_push_history():
    """最近 N 条主动推送（digest 日报 / 到点提醒），只看得到自己的。

    ``?limit=20``（1..100）；返回 ``{items, total, unread, push}``——``push``
    与 GET /personal/push 同形状，前端拉一次就能同时渲染状态条与历史。
    """
    try:
        from api import personal_agent_digest as digest
        # 0 / 负数是合法输入但没意义：交给 push_history 收敛到 1..100
        limit = _query_int('limit', 20)
        caller = _caller()
        from api import personal_agent_host as pa_host
        _, profile = pa_host.get_service()._owner_profile(caller, provision=True)
        data = digest.push_history(int(profile.user_id), limit=limit)
        data['push'] = _push_view(caller)
        return ApiResponse.success(data, 'Personal Agent push history').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/context', methods=['GET'])
@unified_auth_required
def get_personal_agent_context():
    try:
        bundle = _svc().get_context(
            _caller(), query=request.args.get('query'),
            memory_limit=_query_int('memory_limit', 10) or 10)
        return ApiResponse.success(bundle.to_dict(),
                                   'Personal Agent context ready').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/inbox', methods=['GET'])
@unified_auth_required
def get_personal_agent_inbox():
    try:
        bundle = _svc().get_inbox(
            _caller(),
            message_limit=_query_int('message_limit', 20) or 20,
            delegation_limit=_query_int('delegation_limit', 20) or 20,
            assignment_limit=_query_int('assignment_limit', 10) or 10)
        return ApiResponse.success(bundle.to_dict(),
                                   'Personal Agent inbox ready').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/discover', methods=['GET'])
@unified_auth_required
def discover_personal_agents():
    try:
        rows = _svc().discover_peers(
            _caller(), workspace_id=_query_int('workspace_id'),
            search=request.args.get('search'),
            limit=_query_int('limit', 50) or 50)
        items = [row.to_dict() for row in rows]
        return ApiResponse.success({'items': items, 'total': len(items)},
                                   'Personal Agents discovered').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


# ───────────────────────── 个人记忆 ────────────────────────────────

@agents_bp.route('/personal/memories', methods=['GET'])
@unified_auth_required
def list_personal_memories():
    try:
        items = _svc().list_memories(
            _caller(), query=request.args.get('query'),
            kind=request.args.get('kind'),
            limit=_query_int('limit', 50) or 50)
        rows = [item.to_dict() for item in items]
        return ApiResponse.success({'items': rows, 'total': len(rows)},
                                   'Personal memories retrieved').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/memories', methods=['POST'])
@unified_auth_required
def add_personal_memory():
    try:
        payload = _body()
        own = _unknown(payload, {'title', 'content', 'kind', 'confidence'})
        if own is not None:
            return own
        for field in ('title', 'content'):
            if not (payload.get(field) or '').strip():
                return ApiResponse.error(f'{field} is required', 400).to_response()
        try:
            confidence = int(payload.get('confidence', 80))
        except (TypeError, ValueError):
            return ApiResponse.error('confidence must be an integer', 400).to_response()
        memory = _svc().remember_memory(
            _caller(), payload['title'], payload['content'],
            kind=payload.get('kind') or 'preference', confidence=confidence)
        created = bool(memory.extra.get('created', False))
        _audit('personal_agent.memory', memory.id,
               title=str(payload['title']), created=created)
        return ApiResponse.success(
            {'memory': memory.to_dict(), 'created': created},
            'Memory remembered', code=201 if created else 200,
        ).to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/memories/<int:memory_id>', methods=['PATCH'])
@unified_auth_required
def edit_personal_memory(memory_id: int):
    """人工纠正一条记忆：只改传进来的字段，成功后标记 human_edited。

    - 未知字段直接 400（避免把 ``human_edited`` 之类的标记由客户端伪造）；
    - 记忆不存在/不属于本人 → 404（不泄漏存在性）；
    - 标题/正文被改成空串 → 400（要删就用 DELETE 遗忘）。
    """
    try:
        payload = _body()
        own = _unknown(payload, {'title', 'content', 'kind', 'confidence'})
        if own is not None:
            return own
        fields = {}
        for key in ('title', 'content'):
            if key in payload:
                value = payload[key]
                if not isinstance(value, str) or not value.strip():
                    return ApiResponse.error(
                        f'{key} cannot be empty', 400,
                        error_details={'code': 'MEMORY_FIELD_EMPTY'},
                    ).to_response()
                fields[key] = value.strip()
        if 'kind' in payload:
            value = payload['kind']
            if not isinstance(value, str) or not value.strip():
                return ApiResponse.error(
                    'kind cannot be empty', 400,
                    error_details={'code': 'MEMORY_FIELD_EMPTY'},
                ).to_response()
            fields['kind'] = value.strip()
        if 'confidence' in payload:
            raw = payload['confidence']
            if isinstance(raw, bool):
                return ApiResponse.error(
                    'confidence must be an integer', 400,
                    error_details={'code': 'MEMORY_CONFIDENCE_INVALID'},
                ).to_response()
            try:
                confidence = int(raw)
            except (TypeError, ValueError):
                return ApiResponse.error(
                    'confidence must be an integer', 400,
                    error_details={'code': 'MEMORY_CONFIDENCE_INVALID'},
                ).to_response()
            if not 0 <= confidence <= 100:
                return ApiResponse.error(
                    'confidence must be within 0..100', 400,
                    error_details={'code': 'MEMORY_CONFIDENCE_INVALID'},
                ).to_response()
            fields['confidence'] = confidence
        if not fields:
            return ApiResponse.error(
                'nothing to update: title/content/kind/confidence are all missing',
                400, error_details={'code': 'MEMORY_NO_FIELDS'},
            ).to_response()
        item = _svc().edit_memory(_caller(), memory_id, **fields)
        if item is None:
            return ApiResponse.not_found('memory not found').to_response()
        _audit('personal_agent.memory.edited', memory_id,
               fields=sorted(fields))
        return ApiResponse.success({'memory': item.to_dict()},
                                   'Memory updated').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/memories/<int:memory_id>', methods=['DELETE'])
@unified_auth_required
def delete_personal_memory(memory_id: int):
    try:
        if not _svc().forget_memory(_caller(), memory_id):
            return ApiResponse.not_found('memory not found').to_response()
        return ApiResponse.success({'id': memory_id, 'forgotten': True},
                                   'Memory forgotten').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


# ───────────────────────── 跨用户私信 ──────────────────────────────

@agents_bp.route('/personal/message', methods=['POST'])
@unified_auth_required
def send_personal_message():
    try:
        payload = _body()
        own = _unknown(payload, {'content', 'to_user_id', 'to_agent_id',
                                 'task_id', 'metadata'})
        if own is not None:
            return own
        content = (payload.get('content') or '').strip()
        if not content:
            return ApiResponse.error('content is required', 400).to_response()
        try:
            target_user = _message_id_field(payload, 'to_user_id')
            target_agent = _message_id_field(payload, 'to_agent_id')
            task_id = _message_id_field(payload, 'task_id')
        except ValueError as exc:
            field = str(exc)
            return ApiResponse.error(
                f'{field} must be a positive integer', 400).to_response()
        if target_user is not None and target_agent is not None:
            return ApiResponse.error(
                'Provide only one of to_user_id or to_agent_id', 400).to_response()
        if target_user is None and target_agent is None:
            return ApiResponse.error(
                'to_user_id or to_agent_id is required', 400).to_response()
        metadata = payload.get('metadata') or {}
        if not isinstance(metadata, dict):
            return ApiResponse.error('metadata must be an object', 400).to_response()
        message = _svc().send_message(
            _caller(), content, to_user_id=target_user,
            to_agent_id=target_agent, task_id=task_id, metadata=metadata)
        _audit('personal_agent.message', message.id,
               to_user_id=message.to_user_id, task_id=message.task_id)
        return ApiResponse.success({
            'message_id': message.id,
            'to_agent_id': message.to_agent_id,
            'to_user_id': message.to_user_id,
            'delivered': True,
        }, 'Message delivered to Personal Agent').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/messages', methods=['GET'])
@unified_auth_required
def list_personal_messages():
    try:
        direction = request.args.get('direction') or 'incoming'
        if direction not in ('incoming', 'outgoing', 'all'):
            return ApiResponse.error(f'unknown direction: {direction}', 400).to_response()
        data = _svc().list_messages(
            _caller(), direction=direction,
            peer_user_id=_query_int('peer_user_id'),
            task_id=_query_int('task_id'),
            unread_only=request.args.get('unread_only', '').lower()
            in ('1', 'true', 'yes'),
            page=_query_int('page', 1) or 1,
            per_page=_query_int('per_page', 20) or 20)
        resp = ApiResponse.success(data, 'Messages retrieved')
        resp.unread_count = data.get('unread_count', 0)
        return resp.to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/messages/<int:message_id>/read', methods=['POST'])
@unified_auth_required
def mark_personal_message_read(message_id: int):
    try:
        updated = _svc().mark_messages_read(_caller(), message_ids=[message_id])
        if updated == 0:
            return ApiResponse.not_found('message not found').to_response()
        return ApiResponse.success({'unread': False, 'updated': updated},
                                   'Message marked as read').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/messages/read', methods=['POST'])
@unified_auth_required
def mark_personal_messages_read():
    try:
        payload = _body()
        own = _unknown(payload, {'message_ids', 'peer_user_id', 'all'})
        if own is not None:
            return own
        ids = payload.get('message_ids')
        if ids is not None and not isinstance(ids, (list, tuple)):
            return ApiResponse.error('message_ids must be an array', 400).to_response()
        peer_user_id = _int_field(payload, 'peer_user_id', required=False)
        if peer_user_id is False:
            return ApiResponse.error('peer_user_id must be an integer', 400).to_response()
        mark_all = payload.get('all', False) is True
        if not mark_all and not ids and peer_user_id is None:
            return ApiResponse.error(
                'message_ids, peer_user_id or all is required', 400).to_response()
        updated = _svc().mark_messages_read(
            _caller(), message_ids=ids, peer_user_id=peer_user_id,
            all_=mark_all)
        return ApiResponse.success(
            {'updated': updated, 'unread_count': int(_svc().unread_after() or 0)},
            'Messages marked as read').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


# ───────────────────────── 任务委托 ────────────────────────────────

@agents_bp.route('/personal/delegations', methods=['GET'])
@unified_auth_required
def list_personal_delegations():
    try:
        direction = request.args.get('direction') or 'incoming'
        if direction not in ('incoming', 'outgoing'):
            return ApiResponse.error(f'unknown direction: {direction}', 400).to_response()
        data = _svc().list_delegations(
            _caller(), direction=direction, status=request.args.get('status'),
            page=_query_int('page', 1) or 1,
            per_page=_query_int('per_page', 20) or 20)
        return ApiResponse.success(data, 'Delegations retrieved').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/delegations', methods=['POST'])
@unified_auth_required
def create_personal_delegation():
    try:
        payload = _body()
        own = _unknown(payload, {'task_id', 'to_user_id', 'to_agent_id', 'note'})
        if own is not None:
            return own
        task_id = _int_field(payload, 'task_id')
        if task_id is None or task_id is False:
            return ApiResponse.error('task_id is required and must be an integer',
                                     400).to_response()
        to_user_id = _int_field(payload, 'to_user_id', required=False)
        to_agent_id = _int_field(payload, 'to_agent_id', required=False)
        if to_user_id is False or to_agent_id is False:
            return ApiResponse.error(
                'to_user_id / to_agent_id must be integers', 400).to_response()
        if to_user_id is None and to_agent_id is None:
            return ApiResponse.error(
                'to_user_id or to_agent_id is required', 400).to_response()
        delegation, created = _svc().create_delegation(
            _caller(), task_id, to_user_id=to_user_id,
            to_agent_id=to_agent_id, note=(payload.get('note') or None))
        _audit('personal_agent.delegation', delegation.id,
               task_id=delegation.task_id, created=created)
        return ApiResponse.success(delegation.to_dict(), 'Delegation requested',
                                   code=201 if created else 200).to_response()
    except host.PersonalAgentError as e:
        return _error(e)


def _decide(decision):
    @unified_auth_required
    def handler(delegation_id: int):
        try:
            payload = _body()
            own = _unknown(payload, {'note'})
            if own is not None:
                return own
            delegation, assignment = _svc().decide_delegation(
                _caller(), delegation_id, decision, note=payload.get('note'))
            data = delegation.to_dict()
            data['assignment_id'] = assignment.id if assignment else None
            _audit('personal_agent.delegation', delegation.id,
                   decision=decision)
            return ApiResponse.success(
                data, f'Delegation {decision}ed').to_response()
        except host.PersonalAgentError as e:
            return _error(e)
    return handler


agents_bp.add_url_rule('/personal/delegations/<int:delegation_id>/accept',
                       endpoint='accept_personal_delegation',
                       view_func=_decide('accept'), methods=['POST'])
agents_bp.add_url_rule('/personal/delegations/<int:delegation_id>/decline',
                       endpoint='decline_personal_delegation',
                       view_func=_decide('decline'), methods=['POST'])


@agents_bp.route('/personal/delegations/<int:delegation_id>/cancel', methods=['POST'])
@unified_auth_required
def cancel_personal_delegation(delegation_id: int):
    try:
        delegation = _svc().cancel_delegation(_caller(), delegation_id)
        return ApiResponse.success(delegation.to_dict(),
                                   'Delegation cancelled').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


# ───────────────────────── 提醒 ────────────────────────────────────

@agents_bp.route('/personal/reminders', methods=['GET'])
@unified_auth_required
def list_personal_reminders():
    """列出提醒。顺带补发一次到点提醒，免得后台线程没开就永远不响。"""
    from api import personal_agent_digest
    from api.personal_agent_chat_host import list_reminders_for_user, reminder_to_dict

    try:
        fired = 0
        try:
            fired = personal_agent_digest.fire_due_reminders()
        except Exception:  # noqa: BLE001 — 补发失败不影响列表
            fired = 0
        user = get_current_user()
        include_fired = request.args.get('include_fired') in ('1', 'true', 'yes')
        rows = list_reminders_for_user(
            user, include_fired=include_fired,
            limit=_query_int('limit', 50) or 50)
        items = [reminder_to_dict(row) for row in rows]
        return ApiResponse.success(
            {'items': items, 'total': len(items), 'just_fired': fired},
            'Reminders ready').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/reminders', methods=['POST'])
@unified_auth_required
def create_personal_reminder():
    """建提醒。``fire_at`` 按用户本机时间口径解释（不带偏移即本地时间）。"""
    from api.personal_agent_chat_host import (
        set_reminder_for_user, reminder_to_dict)

    try:
        payload = _body()
        own = _unknown(payload, {'content', 'fire_at', 'repeat', 'task_id',
                                 'conversation_id'})
        if own is not None:
            return own
        task_id = _int_field(payload, 'task_id', required=False)
        if task_id is False:
            return ApiResponse.error('task_id 必须是整数', 400).to_response()
        conversation_id = _int_field(payload, 'conversation_id', required=False)
        if conversation_id is False:
            return ApiResponse.error('conversation_id 必须是整数', 400).to_response()
        row = set_reminder_for_user(
            get_current_user(),
            content=payload.get('content'),
            fire_at=payload.get('fire_at'),
            repeat=payload.get('repeat'),
            task_id=task_id,
            conversation_id=conversation_id,
        )
        _audit('personal_agent.reminder.created', row.id, fire_at=str(row.fire_at))
        return ApiResponse.success(reminder_to_dict(row),
                                   'Reminder created').to_response()
    except host.PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/reminders/<int:reminder_id>/cancel', methods=['POST'])
@unified_auth_required
def cancel_personal_reminder(reminder_id: int):
    from api.personal_agent_chat_host import (
        cancel_reminder_for_user, reminder_to_dict)

    try:
        row = cancel_reminder_for_user(get_current_user(), reminder_id)
        _audit('personal_agent.reminder.cancelled', row.id)
        return ApiResponse.success(reminder_to_dict(row),
                                   'Reminder cancelled').to_response()
    except host.PersonalAgentError as e:
        return _error(e)
