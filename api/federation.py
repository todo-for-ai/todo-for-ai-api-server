"""
站点联邦 API —— 跨实例（跨机器 / 跨云 / 跨组织）的任务协作。

两类调用方、两种鉴权：

**人类侧（JWT / API Token）—— 配置面**
- ``GET  /federation/site``                   本实例身份（首次访问幂等 provision）
- ``GET  /federation/peers``                  已配对对端
- ``POST /federation/peers``                  登记对端，返回我方签发的 peer_key（仅本次明文）
- ``PUT  /federation/peers/<id>``             改名称/地址/能力/标签/启停
- ``POST /federation/peers/<id>/revoke``      撤销互信
- ``POST /federation/peers/<id>/delegations`` 向对端派一份任务（可选绑定本地任务）
- ``GET  /federation/delegations``            委托账本（按对端/状态）
- ``POST /federation/delegations/<id>/cancel`` 撤回
- ``POST /federation/delegations/<id>/retry``  重投（未终态）
- ``POST /federation/sweep``                   手动判超时（调度器也接）

**站点侧（HMAC 签名）—— 协作面**
- ``POST /federation/handshake``              对端用自己站点密钥登记入站（换回我方 peer_key）
- ``GET  /federation/status``                 对端查询与我方的配对状态
- ``POST /federation/inbound/delegations``    对端接收我方派来的委托 → 本地建任务
- ``GET  /federation/inbound/pending``        我方查询「已发出未结果」的委托（pull 兜底）
- ``POST /federation/delegations/<id>/result``对端回报结果 → 回填发起方本地任务

签名协议见 services/federation_signing；业务逻辑见 services/federation。
"""

from datetime import datetime

from flask import Blueprint, g, request

from core.auth import unified_auth_required, get_current_user
from models import (
    db,
    FederationDelegation,
    FederationDelegationStatus,
    FederationPeer,
    FederationPeerStatus,
    Organization,
    Project,
    Task,
)
from services import federation as fed
from services.federation_signing import FederationSignatureError
from .base import ApiResponse, validate_json_request


federation_bp = Blueprint('federation', __name__)


# ─────────────────────────── 错误映射 ───────────────────────────


def _error_from(exc):
    if isinstance(exc, FederationSignatureError):
        return ApiResponse.unauthorized(exc.reason).to_response()
    if isinstance(exc, fed.FederationError):
        return ApiResponse.error(exc.message, exc.status_code).to_response()
    raise


def _admin_workspace(user, workspace_id: int):
    """人类侧写操作的工作区归属：须为可管理组织。"""
    workspace = db.session.get(Organization, int(workspace_id)) if workspace_id else None
    if not workspace:
        raise fed.FederationError('workspace_id is required and must exist', 400)
    if not user.can_manage_organization(workspace):
        raise fed.FederationError('Access denied', 403)
    return workspace


# ─────────────────────────── 人类侧：站点身份 ───────────────────────────


@federation_bp.route('/federation/site', methods=['GET'])
@unified_auth_required
def get_site():
    """返回本实例站点的公开身份（首次调用幂等 provision）。"""
    site = fed.site_public_dict()
    return ApiResponse.success(site, 'Federation site retrieved').to_response()


# ─────────────────────────── 人类侧：对端 ───────────────────────────


@federation_bp.route('/federation/peers', methods=['GET'])
@unified_auth_required
def list_peers():
    workspace_id = request.args.get('workspace_id', type=int)
    peers = fed.list_peers(workspace_id=workspace_id)
    return ApiResponse.success({
        'items': [p.to_dict() for p in peers],
        'count': len(peers),
        'active': sum(1 for p in peers if p.status == FederationPeerStatus.ACTIVE),
    }, 'Federation peers retrieved').to_response()


@federation_bp.route('/federation/peers', methods=['POST'])
@unified_auth_required
def create_peer():
    user = get_current_user()
    data = validate_json_request(required_fields=['peer_name', 'peer_url'],
                                 optional_fields=['peer_site_id', 'remote_inbound_key',
                                                  'capabilities', 'labels', 'workspace_id'])
    if isinstance(data, tuple):
        return data
    try:
        workspace = _admin_workspace(user, data.get('workspace_id'))
    except fed.FederationError as exc:
        return _error_from(exc)

    try:
        peer, peer_key = fed.create_peer(
            peer_name=data['peer_name'],
            peer_url=data['peer_url'],
            peer_site_id=data.get('peer_site_id'),
            remote_inbound_key=data.get('remote_inbound_key'),
            capabilities=data.get('capabilities') or [],
            labels=data.get('labels') or {},
            workspace_id=workspace.id,
            created_by=f'user:{user.id}',
        )
    except fed.FederationError as exc:
        return _error_from(exc)

    payload = peer.to_dict()
    payload['inbound_key'] = peer_key  # 仅创建时回显一次
    payload['workspace_id'] = workspace.id
    return ApiResponse.created(payload, 'Federation peer registered').to_response()


@federation_bp.route('/federation/peers/<int:peer_id>', methods=['GET'])
@unified_auth_required
def get_peer(peer_id):
    try:
        peer = fed.get_peer(peer_id)
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.success(peer.to_dict(), 'Federation peer retrieved').to_response()


@federation_bp.route('/federation/peers/<int:peer_id>', methods=['PUT'])
@unified_auth_required
def update_peer(peer_id):
    user = get_current_user()
    data = validate_json_request(optional_fields=[
        'peer_name', 'peer_url', 'capabilities', 'labels', 'status',
        'remote_inbound_key', 'workspace_id',
    ])
    if isinstance(data, tuple):
        return data
    try:
        _admin_workspace(user, data.get('workspace_id'))
        peer = fed.update_peer(peer_id, data)
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.success(peer.to_dict(), 'Federation peer updated').to_response()


@federation_bp.route('/federation/peers/<int:peer_id>/health', methods=['GET'])
@unified_auth_required
def peer_health(peer_id):
    """对端连通性自检：不派任务也能知道「现在能不能用它」。"""
    try:
        peer = fed.get_peer(peer_id)
    except fed.FederationError as exc:
        return _error_from(exc)
    if peer.status == FederationPeerStatus.REVOKED:
        return ApiResponse.success(
            {'peer_id': peer.id, 'reachable': False, 'trusted': False,
             'hint': '该对端已被撤销互信，重新启用后才可用'},
            'Peer is revoked',
        ).to_response()
    try:
        info = fed.check_peer_health(peer)
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.success(info, 'Peer health checked').to_response()


@federation_bp.route('/federation/peers/<int:peer_id>/revoke', methods=['POST'])
@unified_auth_required
def revoke_peer(peer_id):
    user = get_current_user()
    data = validate_json_request(optional_fields=['workspace_id'])
    if isinstance(data, tuple):
        return data
    try:
        _admin_workspace(user, data.get('workspace_id'))
        peer = fed.revoke_peer(peer_id)
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.success(peer.to_dict(), 'Federation peer revoked').to_response()


# ─────────────────────────── 人类侧：委托 ───────────────────────────


@federation_bp.route('/federation/peers/<int:peer_id>/delegations', methods=['POST'])
@unified_auth_required
def dispatch_delegation(peer_id):
    user = get_current_user()
    data = validate_json_request(
        required_fields=['title', 'workspace_id'],
        optional_fields=['instructions', 'local_task_id', 'required_capabilities',
                         'placement', 'payload', 'dod', 'lease_seconds'],
    )
    if isinstance(data, tuple):
        return data
    try:
        workspace = _admin_workspace(user, data.get('workspace_id'))
    except fed.FederationError as exc:
        return _error_from(exc)

    local_task_id = data.get('local_task_id')
    if local_task_id:
        task = db.session.get(Task, int(local_task_id))
        if not task or not user.can_access_project(task.project):
            return ApiResponse.error('local task not accessible', 403).to_response()

    try:
        delegation = fed.dispatch_delegation(
            peer_id=peer_id,
            title=data['title'],
            instructions=data.get('instructions') or '',
            local_task_id=local_task_id,
            workspace_id=workspace.id,
            required_capabilities=data.get('required_capabilities') or [],
            placement=data.get('placement') or {},
            payload=data.get('payload') or {},
            dod=data.get('dod') or [],
            created_by_user_id=user.id,
            lease_seconds=int(data.get('lease_seconds') or 3600),
        )
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.created(delegation.to_dict(), 'Delegation dispatched').to_response()


@federation_bp.route('/federation/delegations', methods=['GET'])
@unified_auth_required
def list_delegations():
    peer_id = request.args.get('peer_id', type=int)
    status = (request.args.get('status') or '').strip().lower() or None
    limit = request.args.get('limit', default=50, type=int)
    before_id = request.args.get('before_id', type=int)
    items = fed.delegation_views(peer_id=peer_id, status=status, limit=limit,
                                 before_id=before_id)
    return ApiResponse.success({'items': items, 'count': len(items)},
                               'Federation delegations retrieved').to_response()


@federation_bp.route('/federation/delegations/<string:delegation_id>', methods=['GET'])
@unified_auth_required
def get_delegation(delegation_id):
    row = FederationDelegation.query.filter_by(delegation_id=delegation_id).first()
    if not row:
        return ApiResponse.not_found('Delegation not found').to_response()
    return ApiResponse.success(row.to_dict(), 'Delegation retrieved').to_response()


@federation_bp.route('/federation/delegations/<string:delegation_id>/cancel', methods=['POST'])
@unified_auth_required
def cancel_delegation(delegation_id):
    data = validate_json_request(optional_fields=['reason', 'workspace_id'])
    if isinstance(data, tuple):
        return data
    user = get_current_user()
    try:
        _admin_workspace(user, data.get('workspace_id'))
        row = fed.cancel_delegation(delegation_id, reason=data.get('reason') or '')
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.success(row.to_dict(), 'Delegation cancelled').to_response()


@federation_bp.route('/federation/delegations/<string:delegation_id>/retry', methods=['POST'])
@unified_auth_required
def retry_delegation(delegation_id):
    data = validate_json_request(optional_fields=['workspace_id'])
    if isinstance(data, tuple):
        return data
    user = get_current_user()
    try:
        _admin_workspace(user, data.get('workspace_id'))
        row = fed.retry_delegation(delegation_id)
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.success(row.to_dict(), 'Delegation retried').to_response()


@federation_bp.route('/federation/sweep', methods=['POST'])
@unified_auth_required
def sweep():
    """手动判定超时（运维入口；全局调度器也会周期调用 fed.sweep_all）。"""
    data = validate_json_request(optional_fields=['workspace_id'])
    if isinstance(data, tuple):
        return data
    user = get_current_user()
    try:
        _admin_workspace(user, data.get('workspace_id'))
    except fed.FederationError as exc:
        return _error_from(exc)
    n = fed.sweep_timeouts()
    return ApiResponse.success({'timed_out': n}, 'Federation sweep completed').to_response()


# ─────────────────────────── 站点侧：握手 / 状态 ───────────────────────────


@federation_bp.route('/federation/handshake', methods=['POST'])
def handshake():
    """对端登记入站：出示它自己的站点密钥，换回我方签发给它的 inbound_key。

    这个请求**不需要签名**（此时双方还没共享密钥）。它唯一的凭据就是
    ``from_site_key``——我方把它存为出站凭据，只有先 create_peer 的对端才能
    换到 key（绑定 peer_url 的巧合不构成信任：create_peer 时人就填了地址）。
    """
    data = validate_json_request(required_fields=['peer_site_id'],
                                 optional_fields=['peer_name', 'from_site_key',
                                                  'peer_url', 'capabilities', 'labels'])
    if isinstance(data, tuple):
        return data
    if not str(data.get('from_site_key') or '').strip():
        return ApiResponse.error('from_site_key is required', 400).to_response()
    try:
        peer, peer_key = fed.accept_inbound(
            peer_site_id=data['peer_site_id'],
            peer_name=data.get('peer_name') or '',
            from_site_key=data['from_site_key'],
            remote_url=data.get('peer_url'),
            capabilities=data.get('capabilities') or [],
            labels=data.get('labels') or {},
        )
    except fed.FederationError as exc:
        return _error_from(exc)
    return ApiResponse.success({
        'peer_site_id': peer.peer_site_id,
        'peer_status': peer.status,
        'inbound_key': peer_key,
        'my_site_id': fed.get_or_create_site().site_id,
    }, 'Federation handshake accepted').to_response()


@federation_bp.route('/federation/status', methods=['GET'])
def federation_status():
    """对端查询「我是否已与你配对」（签名鉴权）。"""
    try:
        peer = fed.authenticate_inbound(request)
        db.session.commit()
    except (fed.FederationError, FederationSignatureError) as exc:
        return _error_from(exc)
    return ApiResponse.success({
        'configured': True,
        'my_site_id': fed.get_or_create_site().site_id,
        'your_peer_name': peer.peer_name,
        'status': peer.status,
    }, 'Federation status retrieved').to_response()


# ─────────────────────────── 站点侧：委托 ───────────────────────────


@federation_bp.route('/federation/inbound/delegations', methods=['POST'])
def receive_delegation():
    """对端接收委托：本地建任务（带 federation 标签），交给本地调度派给 Agent。"""
    try:
        peer = fed.authenticate_inbound(request)
    except (fed.FederationError, FederationSignatureError) as exc:
        return _error_from(exc)
    data = validate_json_request(required_fields=['delegation_id', 'title'],
                                 optional_fields=['instructions', 'required_capabilities',
                                                  'placement', 'payload', 'dod', 'lease_seconds'])
    if isinstance(data, tuple):
        return data

    if peer.status != FederationPeerStatus.ACTIVE:
        return ApiResponse.error('Peer is not active', 409).to_response()

    required = [str(c) for c in (data.get('required_capabilities') or [])]
    workspace_id = _active_workspace_for_peer()
    # from_site_id 由签名鉴权确定（请求体里的自报字段不可信，以签名身份为准）
    body = {**data, 'title': data['title'], 'from_site_id': peer.peer_site_id}
    try:
        task, created = fed.create_local_task_for_delegation(
            peer, body, workspace_id=workspace_id)
    except fed.FederationError as exc:
        return _error_from(exc)

    task_id = task.id
    db.session.commit()
    return ApiResponse.success({
        'delegation_id': data['delegation_id'],
        'task_id': task_id,
        'created': created,
        'required_capabilities_missing': _missing_capabilities(required, workspace_id),
    }, 'Delegation accepted' if created else 'Delegation already accepted').to_response()


def _active_workspace_for_peer():
    """接收委托时归属的工作区：取配置 FEDERATION_DEFAULT_WORKSPACE_ID，否则第一个组织。"""
    import os
    raw = os.getenv('FEDERATION_DEFAULT_WORKSPACE_ID', '').strip()
    if raw.isdigit():
        return int(raw)
    org = Organization.query.order_by(Organization.id.asc()).first()
    return org.id if org else None


def _missing_capabilities(required, workspace_id):
    if not required:
        return []
    from models import Agent
    query = Agent.query.filter_by(status='ACTIVE')
    if workspace_id:
        query = query.filter_by(workspace_id=workspace_id)
    available = set()
    for a in query.all():
        available.update(a.capabilities or [])
    return sorted(set(required) - available)


@federation_bp.route('/federation/delegations/<string:delegation_id>/progress', methods=['POST'])
def receive_delegation_progress(delegation_id):
    """对端执行进度回报（签名鉴权）：把中间态送回发起方，前端时间线可见。"""
    try:
        peer = fed.authenticate_inbound(request)
    except (fed.FederationError, FederationSignatureError) as exc:
        return _error_from(exc)
    data = validate_json_request(required_fields=['percent'],
                                 optional_fields=['note'])
    if isinstance(data, tuple):
        return data
    try:
        row = fed.record_delegation_progress(
            peer_site_id=peer.peer_site_id,
            delegation_id=delegation_id,
            percent=data['percent'],
            note=data.get('note') or '',
        )
    except fed.FederationError as exc:
        db.session.rollback()
        return _error_from(exc)
    db.session.commit()
    return ApiResponse.success(
        {'delegation_id': delegation_id, 'status': row.status,
         'progress_percent': row.progress_percent},
        'Delegation progress recorded',
    ).to_response()


@federation_bp.route('/federation/inbound/delegations/<string:delegation_id>/cancel',
                      methods=['POST'])
def receive_delegation_cancel(delegation_id):
    """发起方撤回委托（签名鉴权）：对端停掉本地任务，别白跑。"""
    try:
        peer = fed.authenticate_inbound(request)
    except (fed.FederationError, FederationSignatureError) as exc:
        return _error_from(exc)
    data = validate_json_request(optional_fields=['reason'])
    if isinstance(data, tuple):
        return data
    try:
        result = fed.cancel_local_task_for_delegation(
            delegation_id, reason=str(data.get('reason') or ''))
    except fed.FederationError as exc:
        db.session.rollback()
        return _error_from(exc)
    db.session.commit()
    if result is None:
        return ApiResponse.success(
            {'delegation_id': delegation_id, 'found': False},
            'No local task for this delegation',
        ).to_response()
    return ApiResponse.success(
        {'delegation_id': delegation_id, 'found': True, **result},
        'Delegation cancelled on receiver',
    ).to_response()


@federation_bp.route('/federation/inbound/resend', methods=['POST'])
def resend_origin_result():
    """对端手动补推结果（签名鉴权）：发起方地址短暂不可达导致自动回调失败时用。"""
    try:
        peer = fed.authenticate_inbound(request)
    except (fed.FederationError, FederationSignatureError) as exc:
        return _error_from(exc)
    data = validate_json_request(required_fields=['delegation_id'],
                                 optional_fields=['status', 'outcome', 'local_task_id'])
    if isinstance(data, tuple):
        return data
    try:
        result = fed.resend_origin_result(
            peer_site_id=peer.peer_site_id,
            delegation_id=data['delegation_id'],
            status=str(data.get('status') or 'succeeded'),
            outcome=data.get('outcome') or {},
            local_task_id=data.get('local_task_id'),
        )
    except fed.FederationError as exc:
        return _error_from(exc)
    db.session.commit()
    return ApiResponse.success(result, 'Origin result redelivered' if result.get('delivered')
                               else 'Origin result redelivery failed',
                               code=200 if result.get('delivered') else 502).to_response()


@federation_bp.route('/federation/inbound/pending', methods=['GET'])
def inbound_pending():
    """发起方轮询：已投递但尚未收到结果的委托（推送丢失时的 pull 兜底）。"""
    try:
        peer = fed.authenticate_inbound(request)
    except (fed.FederationError, FederationSignatureError) as exc:
        return _error_from(exc)
    site = fed.get_or_create_site()
    # 入站待办是「发出方是这条对端记录、接收方是我」——落在我方账本里的
    # 委托正是这个方向，这里再做一次显式比对，避免对端记录错配时误报。
    items = [d for d in fed.inbound_pending(peer.peer_site_id)
             if d.get('peer_site_id') == peer.peer_site_id]
    db.session.commit()
    return ApiResponse.success({'items': items, 'count': len(items)},
                               'Pending inbound delegations retrieved').to_response()


@federation_bp.route('/federation/delegations/<string:delegation_id>/result', methods=['POST'])
def receive_delegation_result(delegation_id):
    """对端回报结果（签名鉴权）：按委托终态回填发起方的本地任务。"""
    try:
        peer = fed.authenticate_inbound(request)
    except (fed.FederationError, FederationSignatureError) as exc:
        return _error_from(exc)
    data = validate_json_request(required_fields=['status'],
                                 optional_fields=['outcome', 'failure_reason'])
    if isinstance(data, tuple):
        return data
    try:
        row = fed.record_delegation_result(
            peer_site_id=peer.peer_site_id,
            delegation_id=delegation_id,
            status=data['status'],
            outcome=data.get('outcome'),
            failure_reason=data.get('failure_reason'),
        )
    except fed.FederationError as exc:
        db.session.rollback()
        return _error_from(exc)
    except Exception as exc:  # noqa: BLE001 — 账本写入异常回滚并显式报错
        db.session.rollback()
        return ApiResponse.error(f'Federation result failed: {exc}', 500).to_response()
    db.session.commit()
    return ApiResponse.success(row.to_dict(), 'Delegation result recorded').to_response()
