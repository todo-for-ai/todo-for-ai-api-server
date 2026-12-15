"""Personal Agent API —— 个人代理的配置、上下文、同侪发现与协作。

端点（blueprint 前缀 ``/agents``）：
- GET/PUT  /personal                      取回（不存在则自动创建）/ 更新我的 Personal Agent
- GET      /personal/context              身份+人格+记忆+在办任务上下文包（供 runtime 注入）
- GET      /personal/inbox                运行时轮询包：未读私信+待处理委托+活跃分配
- GET      /personal/discover             发现同工作区其他用户的 Personal Agent
- GET/POST /personal/memories             个人记忆检索 / 写入
- DELETE   /personal/memories/<id>        遗忘一条个人记忆（软删）
- POST     /personal/message              我的 Personal Agent → 对方 Personal Agent 私信
- GET      /personal/messages             私信收件箱/发件箱（分页、未读过滤）
- POST     /personal/messages/<id>/read   标记单条已读
- POST     /personal/messages/read        批量已读（按 id/对端/全部）
- GET/POST /personal/delegations          委托列表 / 发起任务委托
- POST     /personal/delegations/<id>/accept|decline|cancel  委托决策
"""

from flask import request

from ._shared import (
    agents_bp,
    ApiResponse,
    get_current_user,
    unified_auth_required,
    db,
    AgentStatus,
    AuditLog,
    _client_ip,
    _queue_sse,
    flush_sse_notifications,
    validate_json_request,
)
from services import personal_agent as pa
from services import personal_agent_inbox as pa_inbox


def _error_response(exc):
    if isinstance(exc, pa.PersonalAgentAccessError):
        return ApiResponse.forbidden(str(exc)).to_response()
    return ApiResponse.error(str(exc), 400).to_response()


def _get_target_profile(to_user_id=None, to_agent_id=None):
    if to_user_id is not None:
        try:
            to_user_id = int(to_user_id)
        except (TypeError, ValueError):
            raise pa.PersonalAgentError('to_user_id must be an integer')
        return pa.PersonalAgentProfile.query.filter_by(user_id=to_user_id).first()
    if to_agent_id is not None:
        try:
            to_agent_id = int(to_agent_id)
        except (TypeError, ValueError):
            raise pa.PersonalAgentError('to_agent_id must be an integer')
        return pa.get_profile_by_agent(to_agent_id)
    raise pa.PersonalAgentError('to_user_id or to_agent_id is required')


def _share_workspace(user, target_profile) -> bool:
    if not target_profile.workspace_id:
        return False
    return int(target_profile.workspace_id) in pa.active_workspace_ids(user)


# ---------------------------------------------------------------------------
# 我的 Personal Agent
# ---------------------------------------------------------------------------

@agents_bp.route('/personal', methods=['GET'])
@unified_auth_required
def get_my_personal_agent():
    try:
        user = get_current_user()
        profile, created = pa.provision(user, request.args.get('workspace_id', type=int))
        data = profile.to_dict(include_agent=True, include_owner=True)
        data['created'] = created
        return ApiResponse.success(data, 'Personal Agent ready').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to provision Personal Agent: {e}', 500).to_response()


@agents_bp.route('/personal', methods=['PUT'])
@unified_auth_required
def update_my_personal_agent():
    try:
        user = get_current_user()
        profile, _ = pa.provision(user)
        data = validate_json_request(optional_fields=sorted(pa.ALLOWED_UPDATE_FIELDS))
        if not isinstance(data, dict):
            return data
        # validate_json_request 会静默丢弃白名单外字段，这里显式报错，避免拼写错误被吞掉
        unknown = sorted(set(request.get_json(silent=True) or {}) - pa.ALLOWED_UPDATE_FIELDS)
        if unknown:
            return ApiResponse.error(
                f"Unknown fields: {', '.join(unknown)}", 400,
            ).to_response()
        profile = pa.update_profile(profile, data)
        return ApiResponse.success(
            profile.to_dict(include_agent=True, include_owner=True),
            'Personal Agent updated',
        ).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to update Personal Agent: {e}', 500).to_response()


@agents_bp.route('/personal/context', methods=['GET'])
@unified_auth_required
def get_personal_agent_context():
    try:
        user = get_current_user()
        profile, _ = pa.provision(user)
        query = request.args.get('query')
        try:
            memory_limit = int(request.args.get('memory_limit') or 10)
        except (TypeError, ValueError):
            memory_limit = 10
        data = pa.context_bundle(profile, user, query=query, memory_limit=memory_limit)
        return ApiResponse.success(data, 'Personal Agent context ready').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to build context: {e}', 500).to_response()


@agents_bp.route('/personal/inbox', methods=['GET'])
@unified_auth_required
def get_personal_agent_inbox():
    try:
        user = get_current_user()
        profile, _ = pa.provision(user)
        data = pa_inbox.inbox_bundle(
            profile, user,
            message_limit=request.args.get('message_limit', type=int) or 20,
            delegation_limit=request.args.get('delegation_limit', type=int) or 20,
            assignment_limit=request.args.get('assignment_limit', type=int) or 10,
        )
        return ApiResponse.success(data, 'Personal Agent inbox ready').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to build inbox: {e}', 500).to_response()


@agents_bp.route('/personal/discover', methods=['GET'])
@unified_auth_required
def discover_personal_agents():
    try:
        user = get_current_user()
        rows = pa.peer_rows(
            user,
            workspace_id=request.args.get('workspace_id', type=int),
            search=request.args.get('search'),
            limit=request.args.get('limit', type=int) or 50,
        )
        return ApiResponse.success({'items': rows, 'total': len(rows)},
                                   'Personal Agents discovered').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)


# ---------------------------------------------------------------------------
# 个人记忆
# ---------------------------------------------------------------------------

@agents_bp.route('/personal/memories', methods=['GET'])
@unified_auth_required
def list_personal_memories():
    try:
        user = get_current_user()
        profile, _ = pa.provision(user)
        items = pa.list_memories(
            profile,
            query=request.args.get('query'),
            kind=request.args.get('kind'),
            limit=request.args.get('limit', type=int) or 50,
        )
        return ApiResponse.success({'items': items, 'total': len(items)},
                                   'Personal memories retrieved').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)


@agents_bp.route('/personal/memories', methods=['POST'])
@unified_auth_required
def add_personal_memory():
    try:
        user = get_current_user()
        profile, _ = pa.provision(user)
        data = validate_json_request(
            required_fields=['title', 'content'],
            optional_fields=['kind', 'confidence'],
        )
        if not isinstance(data, dict):
            return data
        try:
            confidence = int(data.get('confidence', 80))
        except (TypeError, ValueError):
            return ApiResponse.error('confidence must be an integer', 400).to_response()
        result = pa.remember_memory(
            profile,
            title=data.get('title'),
            content=data.get('content'),
            kind=(data.get('kind') or 'preference'),
            confidence=confidence,
        )
        status = 201 if result['created'] else 200
        return ApiResponse.success(result, 'Personal memory saved', code=status).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to save memory: {e}', 500).to_response()


@agents_bp.route('/personal/memories/<int:memory_id>', methods=['DELETE'])
@unified_auth_required
def forget_personal_memory(memory_id):
    try:
        user = get_current_user()
        profile, _ = pa.provision(user)
        if not pa.forget_memory(profile, memory_id):
            return ApiResponse.not_found('Personal memory not found').to_response()
        return ApiResponse.success({'id': memory_id, 'forgotten': True},
                                   'Personal memory forgotten').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)


# ---------------------------------------------------------------------------
# Personal Agent 间私信
# ---------------------------------------------------------------------------

@agents_bp.route('/personal/message', methods=['POST'])
@unified_auth_required
def message_personal_agent():
    try:
        user = get_current_user()
        sender, _ = pa.provision(user)
        data = validate_json_request(
            required_fields=['content'],
            optional_fields=['to_user_id', 'to_agent_id', 'task_id', 'metadata'],
        )
        if not isinstance(data, dict):
            return data

        content = (data.get('content') or '').strip()
        if not content:
            return ApiResponse.error('content is required', 400).to_response()

        target = _get_target_profile(data.get('to_user_id'), data.get('to_agent_id'))
        if not target:
            return ApiResponse.not_found('Target Personal Agent not found').to_response()
        if target.user_id == user.id:
            return ApiResponse.error('Cannot message your own Personal Agent', 400).to_response()
        if not target.is_enabled or not target.agent or target.agent.status != AgentStatus.ACTIVE:
            return ApiResponse.error('Target Personal Agent is not active', 400).to_response()
        if not _share_workspace(user, target):
            return ApiResponse.forbidden('Target Personal Agent is not in a shared workspace').to_response()

        task_id = data.get('task_id')
        task = None
        if task_id is not None:
            task = pa.user_accessible_task(user, task_id)
            if task is None:
                return ApiResponse.not_found('Task not found or not accessible').to_response()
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
                    'task_id': task_id, 'content_length': len(content)},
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
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to deliver message: {e}', 500).to_response()


@agents_bp.route('/personal/messages', methods=['GET'])
@unified_auth_required
def list_personal_agent_messages():
    try:
        user = get_current_user()
        unread_only = (request.args.get('unread_only') or '').lower() in (
            '1', 'true', 'yes', 'on',
        )
        data = pa.list_messages(
            user,
            direction=request.args.get('direction') or 'incoming',
            peer_user_id=request.args.get('peer_user_id', type=int),
            task_id=request.args.get('task_id', type=int),
            unread_only=unread_only,
            page=request.args.get('page', type=int) or 1,
            per_page=request.args.get('per_page', type=int) or 20,
        )
        return ApiResponse.success(data, 'Personal Agent messages retrieved').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)


@agents_bp.route('/personal/messages/<int:message_id>/read', methods=['POST'])
@unified_auth_required
def read_personal_agent_message(message_id):
    try:
        user = get_current_user()
        row = pa.mark_message_read(user, message_id)
        if row is None:
            return ApiResponse.not_found('Message not found').to_response()
        return ApiResponse.success(
            row.to_dict(viewer_user_id=user.id),
            'Message marked as read',
        ).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return _error_response(e)


@agents_bp.route('/personal/messages/read', methods=['POST'])
@unified_auth_required
def read_personal_agent_messages():
    try:
        user = get_current_user()
        data = {}
        if request.is_json:
            payload = request.get_json(silent=True)
            if payload is not None and not isinstance(payload, dict):
                return ApiResponse.error(
                    'Request body must be a JSON object', 400).to_response()
            data = payload or {}
            unknown = sorted(set(data) - {'message_ids', 'peer_user_id', 'all'})
            if unknown:
                return ApiResponse.error(
                    f"Unknown fields: {', '.join(unknown)}", 400).to_response()

        updated = pa.mark_messages_read(
            user,
            message_ids=data.get('message_ids'),
            peer_user_id=data.get('peer_user_id'),
            mark_all=bool(data.get('all')),
        )
        return ApiResponse.success(
            {'updated': updated, 'unread_count': pa.unread_message_count(user.id)},
            'Messages marked as read',
        ).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to mark messages read: {e}', 500).to_response()


# ---------------------------------------------------------------------------
# 任务委托
# ---------------------------------------------------------------------------

@agents_bp.route('/personal/delegations', methods=['POST'])
@unified_auth_required
def create_personal_agent_delegation():
    try:
        user = get_current_user()
        sender, _ = pa.provision(user)
        data = validate_json_request(
            required_fields=['task_id'],
            optional_fields=['to_user_id', 'to_agent_id', 'note'],
        )
        if not isinstance(data, dict):
            return data

        task = pa.user_accessible_task(user, data.get('task_id'))
        if task is None:
            return ApiResponse.not_found('Task not found or not accessible').to_response()

        target = _get_target_profile(data.get('to_user_id'), data.get('to_agent_id'))
        if not target:
            return ApiResponse.not_found('Target Personal Agent not found').to_response()
        if not target.is_enabled or not target.agent or target.agent.status != AgentStatus.ACTIVE:
            return ApiResponse.error('Target Personal Agent is not active', 400).to_response()
        if not _share_workspace(user, target):
            return ApiResponse.forbidden('Target Personal Agent is not in a shared workspace').to_response()

        delegation, created = pa.create_delegation(
            task, sender, target, note=data.get('note'))

        auto_accepted = delegation.status == pa.DelegationStatus.ACCEPTED
        _queue_sse(
            target.user_id,
            'personal_agent.delegation_accepted' if auto_accepted
            else 'personal_agent.delegation_requested',
            {
                'delegation_id': delegation.id,
                'task': {'id': task.id, 'title': task.title},
                'from_user_id': user.id,
                'from_agent': {'id': sender.agent_id,
                               'name': sender.agent.name if sender.agent else sender.display_name},
                'auto_accepted': auto_accepted,
            },
        )
        flush_sse_notifications()

        status = 201 if created else 200
        return ApiResponse.success(delegation.to_dict(), 'Delegation requested',
                                   code=status).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to create delegation: {e}', 500).to_response()


@agents_bp.route('/personal/delegations', methods=['GET'])
@unified_auth_required
def list_personal_agent_delegations():
    try:
        user = get_current_user()
        data = pa.list_delegations(
            user,
            direction=request.args.get('direction') or 'incoming',
            status=request.args.get('status'),
            page=request.args.get('page', type=int) or 1,
            per_page=request.args.get('per_page', type=int) or 20,
        )
        return ApiResponse.success(data, 'Delegations retrieved').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        return _error_response(e)


@agents_bp.route('/personal/delegations/<int:delegation_id>/accept', methods=['POST'])
@unified_auth_required
def accept_personal_agent_delegation(delegation_id):
    return _decide_delegation(delegation_id, accept=True)


@agents_bp.route('/personal/delegations/<int:delegation_id>/decline', methods=['POST'])
@unified_auth_required
def decline_personal_agent_delegation(delegation_id):
    return _decide_delegation(delegation_id, accept=False)


def _decide_delegation(delegation_id, accept):
    try:
        user = get_current_user()
        delegation = pa.get_delegation(delegation_id)
        if not delegation:
            return ApiResponse.not_found('Delegation not found').to_response()
        # note 可选：无请求体 / 空 JSON 都按空备注处理，不应阻断接受/拒绝
        data = {}
        if request.is_json:
            payload = request.get_json(silent=True)
            if payload is not None and not isinstance(payload, dict):
                return ApiResponse.error(
                    'Request body must be a JSON object', 400).to_response()
            data = payload or {}
            unknown = sorted(set(data) - {'note'})
            if unknown:
                return ApiResponse.error(
                    f"Unknown fields: {', '.join(unknown)}", 400).to_response()
        delegation, assignment = pa.decide_delegation(
            delegation, user, accept=accept, note=data.get('note'))

        event = 'personal_agent.delegation_accepted' if accept else 'personal_agent.delegation_declined'
        _queue_sse(delegation.from_user_id, event, {
            'delegation_id': delegation.id,
            'task_id': delegation.task_id,
            'assignment_id': delegation.assignment_id,
            'decided_by_user_id': user.id,
        })
        flush_sse_notifications()

        payload = delegation.to_dict()
        if assignment is not None:
            payload['assignment_id'] = assignment.id
        return ApiResponse.success(
            payload,
            'Delegation accepted' if accept else 'Delegation declined',
        ).to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to decide delegation: {e}', 500).to_response()


@agents_bp.route('/personal/delegations/<int:delegation_id>/cancel', methods=['POST'])
@unified_auth_required
def cancel_personal_agent_delegation(delegation_id):
    try:
        user = get_current_user()
        delegation = pa.get_delegation(delegation_id)
        if not delegation:
            return ApiResponse.not_found('Delegation not found').to_response()
        delegation = pa.cancel_delegation(delegation, user)
        return ApiResponse.success(delegation.to_dict(), 'Delegation cancelled').to_response()
    except (pa.PersonalAgentError, pa.PersonalAgentAccessError) as e:
        db.session.rollback()
        return _error_response(e)
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return ApiResponse.error(f'Failed to cancel delegation: {e}', 500).to_response()
