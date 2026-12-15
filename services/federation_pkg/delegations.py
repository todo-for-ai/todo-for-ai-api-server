"""委托账本（发起方视角）：派出、重投、终态落账、超时、撤回。"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from models import (
    db,
    FederationDelegation,
    FederationDelegationStatus,
    FederationPeer,
    FederationPeerStatus,
    Task,
    TaskStatus,
)
from ._common import (
    FederationError,
    FederationNotFoundError,
)
from .site import get_or_create_site, get_peer
from .transport import CalledSiteResponse, call_peer




def _new_delegation_id() -> str:
    import secrets
    return f"fed_{secrets.token_urlsafe(14)}"


def _delegation_public_dict(d: FederationDelegation) -> Dict[str, Any]:
    data = d.to_dict()
    data['peer'] = {
        'id': d.peer_id,
        'site_id': d.peer_site_id,
    }
    return data


def _delivery_failure_hint(peer: FederationPeer, result) -> str:
    """把裸网络错误翻译成「接下来该查什么」。

    跨机器协作最劝退的失败是「对端连不上」，而原始报错是
    `<urlopen error [Errno 111] Connection refused>` 这类只有开发者看得懂的文字。
    """
    target = peer.peer_url
    err = (result.error or '') if result else ''
    # 对端明确解释了拒绝原因（如「没有可用项目」）时，原样带出最重要
    if result and result.status and ': ' in err and err.startswith(f'HTTP {result.status}'):
        remote = err.split(': ', 1)[1]
        if remote:
            return f'对端拒绝本次委托（HTTP {result.status}）：{remote}'
    if result and result.status:
        if result.status == 401:
            return ('对端拒绝了我们的签名（401）。请确认双方已完成配对：'
                    '对端需在它自己的实例里用你给它的 inbound_key 验收，'
                    f'且 A 侧保存了对端的最新站点密钥。目标：{target}')
        if result.status == 404:
            return (f'对端没有这个接口（404），可能是版本过旧或地址带了多余路径。'
                    f'请确认 peer_url 只写到域名/端口（如 https://b.example.com），目标：{target}')
        return f'对端返回 HTTP {result.status}，目标：{target}'
    lowered = err.lower()
    if 'refused' in lowered or 'errno 111' in lowered:
        return (f'对端端口未开放或服务没启动（Connection refused）。'
                f'请确认对端进程在跑、防火墙放行，且 peer_url 正确：{target}')
    if 'timed out' in lowered or 'timeout' in lowered:
        return (f'连接对端超时。请确认网络可达（VPN/安全组/域名），目标：{target}')
    if 'name or service not known' in lowered or 'nodename' in lowered or 'dns' in lowered:
        return f'对端域名解析失败。请检查 peer_url 的域名/IP 是否正确：{target}'
    if not err:
        return f'投递失败，目标：{target}'
    return f'投递到对端失败：{err}（目标：{target}）'


def dispatch_delegation(*, peer_id: int, title: str, instructions: str = '',
                        local_task_id: Optional[int] = None,
                        workspace_id: Optional[int] = None,
                        required_capabilities: Optional[list] = None,
                        placement: Optional[dict] = None,
                        payload: Optional[dict] = None,
                        dod: Optional[list] = None,
                        created_by_user_id: Optional[int] = None,
                        lease_seconds: int = 3600) -> FederationDelegation:
    """把一份任务快照发给对端（先落本地账本，再签名投递）。"""
    peer = get_peer(peer_id)
    if peer.status != FederationPeerStatus.ACTIVE:
        raise FederationError('Peer is not active; complete the handshake first', 409)

    now = datetime.utcnow()
    delegation = FederationDelegation(
        delegation_id=_new_delegation_id(),
        peer_id=peer.id,
        peer_site_id=peer.peer_site_id,
        local_task_id=local_task_id,
        workspace_id=workspace_id,
        created_by_user_id=created_by_user_id,
        title=(title or '')[:500] or 'Untitled delegated task',
        instructions=instructions or '',
        required_capabilities=[str(c) for c in (required_capabilities or [])],
        placement=placement or {},
        payload=payload or {},
        dod=dod or [],
        status=FederationDelegationStatus.DISPATCHED,
        dispatched_at=now,
        expires_at=now + timedelta(seconds=max(60, int(lease_seconds or 3600))),
        attempts=1,
        created_by=f'user:{created_by_user_id}' if created_by_user_id else 'system',
    )
    db.session.add(delegation)
    db.session.flush()

    outbound_body = {
        'delegation_id': delegation.delegation_id,
        'from_site_id': get_or_create_site().site_id,
        'title': delegation.title,
        'instructions': delegation.instructions,
        'required_capabilities': delegation.required_capabilities,
        'placement': delegation.placement,
        'payload': delegation.payload,
        'dod': delegation.dod,
        'lease_seconds': lease_seconds,
    }
    result = call_peer(peer, 'POST', '/todo-for-ai/api/v1/federation/inbound/delegations',
                       outbound_body)
    if result.ok:
        delegation.status = FederationDelegationStatus.ACCEPTED
        delegation.accepted_at = datetime.utcnow()

        # 对端接收时已告诉我们「它那边缺哪些能力」。如果不把这条带出来，
        # 委托会一直悬到超时，用户完全不知道对端根本没有能跑它的 Agent。
        body = result.payload or {}
        data = body.get('data') if isinstance(body.get('data'), dict) else body
        missing = (data or {}).get('required_capabilities_missing') or []
        if missing:
            outcome = dict(delegation.outcome or {})
            outcome['required_capabilities_missing'] = list(missing)
            outcome['warning'] = (
                '对端当前没有具备这些能力的活跃 Agent，任务可能无法执行：'
                + ', '.join(str(m) for m in missing)
            )
            delegation.outcome = outcome
    else:
        # 投递失败保留 dispatched（可 retry 重投），并记住错因（审计/前端展示）
        delegation.attempts = 1
        db.session.commit()
        raise FederationError(_delivery_failure_hint(peer, result), 502)
    db.session.commit()
    return delegation


def retry_delegation(delegation_id: str) -> FederationDelegation:
    """重投未终态/投递失败的委托（幂等：终态委托拒绝重投）。"""
    d = FederationDelegation.query.filter_by(delegation_id=delegation_id).first()
    if not d:
        raise FederationNotFoundError('Delegation not found')
    if d.is_terminal:
        raise FederationError('Delegation already finished; create a new one', 409)
    peer = get_peer(d.peer_id)
    body = {
        'delegation_id': d.delegation_id,
        'from_site_id': get_or_create_site().site_id,
        'title': d.title,
        'instructions': d.instructions,
        'required_capabilities': d.required_capabilities,
        'placement': d.placement,
        'payload': d.payload,
        'dod': d.dod,
    }
    d.attempts = (d.attempts or 0) + 1
    result = call_peer(peer, 'POST', '/todo-for-ai/api/v1/federation/inbound/delegations', body)
    if result.ok:
        d.status = FederationDelegationStatus.ACCEPTED
        d.accepted_at = datetime.utcnow()
        body_resp = result.payload or {}
        data = body_resp.get('data') if isinstance(body_resp.get('data'), dict) else body_resp
        missing = (data or {}).get('required_capabilities_missing') or []
        outcome = dict(d.outcome or {})
        if missing:
            outcome['required_capabilities_missing'] = list(missing)
            outcome['warning'] = (
                '对端当前没有具备这些能力的活跃 Agent，任务可能无法执行：'
                + ', '.join(str(m) for m in missing)
            )
        else:
            outcome.pop('required_capabilities_missing', None)
            outcome.pop('warning', None)
        d.outcome = outcome
    db.session.commit()
    if not result.ok:
        raise FederationError(f'Retry failed: {result.error or result.status}', 502)
    return d


def record_delegation_progress(peer_site_id: str, delegation_id: str,
                               percent: int, note: str = '') -> FederationDelegation:
    """对端执行进度回报（非终态）。

    跨站任务如果只有「已派出 / 已出结果」两个点，发起方几十分钟里完全不知道
    对端有没有动。这个入口让对端的 Agent 定期把百分比与一句话状态送回来，
    账本的 progress_* 字段驱动前端时间线。幂等：只前进不后退（乱序到达的
    旧进度不会把数字拉低）。
    """
    d = FederationDelegation.query.filter_by(
        delegation_id=delegation_id, peer_site_id=peer_site_id).first()
    if not d:
        raise FederationNotFoundError('Delegation not found')
    if d.is_terminal:
        # 已终态：进度已无意义，按幂等成功返回
        return d
    try:
        value = max(0, min(int(percent), 100))
    except (TypeError, ValueError):
        raise FederationError('percent must be an integer 0-100')

    d.progress_count = int(d.progress_count or 0) + 1
    if value >= int(d.progress_percent or 0):
        d.progress_percent = value
    d.progress_note = (str(note)[:500] or None)
    d.progress_at = datetime.utcnow()
    if d.status == FederationDelegationStatus.DISPATCHED:
        # 第一次进度回报等价于「对端已确认开始执行」
        d.status = FederationDelegationStatus.ACCEPTED
        d.accepted_at = d.accepted_at or d.progress_at
    db.session.commit()
    return d


def record_delegation_result(peer_site_id: str, delegation_id: str, status: str,
                             outcome: Optional[dict] = None,
                             failure_reason: Optional[str] = None) -> FederationDelegation:
    """对端回报结果：终态落账本并回填本地任务（若有 local_task_id）。"""
    d = FederationDelegation.query.filter_by(
        delegation_id=delegation_id, peer_site_id=peer_site_id).first()
    if not d:
        raise FederationNotFoundError('Delegation not found')
    if d.is_terminal:
        # 幂等：重复回报同一终态视为成功
        return d
    normalized = str(status or '').lower()
    mapping = {
        'succeeded': FederationDelegationStatus.SUCCEEDED,
        'failed': FederationDelegationStatus.FAILED,
        'rejected': FederationDelegationStatus.REJECTED,
    }
    if normalized not in mapping:
        raise FederationError('status must be succeeded|failed|rejected')
    d.status = mapping[normalized]
    d.outcome = outcome or {'failure_reason': failure_reason}
    d.finished_at = datetime.utcnow()

    if d.local_task_id:
        _reconcile_local_task(d)
    db.session.commit()
    return d


def _reconcile_local_task(d: FederationDelegation) -> None:
    """按委托结果回填发起方本地任务的产出/状态（失败不影响委托账本）。"""
    task = db.session.get(Task, int(d.local_task_id))
    if not task:
        # 发起方的本地任务在结果回来之前被删了：结果不能就这样静默消失，
        # 至少在账本的 outcome 里记一笔，让人能查到「结果到了但任务没了」。
        outcome = dict(d.outcome or {})
        outcome.setdefault('local_task_missing', True)
        outcome.setdefault(
            'reconcile_note', 'origin task was deleted before the result arrived')
        d.outcome = outcome
        return
    try:
        from services.task_content import append_agent_section
        if d.status == FederationDelegationStatus.SUCCEEDED:
            output = (d.outcome or {}).get('output') or (d.outcome or {}).get('summary') or ''
            if output:
                label = f'remote:{d.peer_site_id}'
                task.content = append_agent_section(task.content, str(output), agent_label=label,
                                                    agent_metadata={'federation': d.to_dict()})
            if task.status not in (TaskStatus.DONE, TaskStatus.CANCELLED):
                task.status = TaskStatus.DONE
                task.completed_at = datetime.utcnow()
        elif d.status == FederationDelegationStatus.FAILED:
            if task.status not in (TaskStatus.DONE, TaskStatus.CANCELLED):
                task.status = TaskStatus.REVIEW
    except Exception:  # noqa: BLE001 — 回填失败不破坏委托终态
        db.session.rollback()


def cancel_delegation(delegation_id: str, reason: str = '') -> FederationDelegation:
    """撤回委托并通知对端停掉本地任务（通知失败不阻断撤回）。"""
    d = FederationDelegation.query.filter_by(delegation_id=delegation_id).first()
    if not d:
        raise FederationNotFoundError('Delegation not found')
    if d.is_terminal:
        raise FederationError('Delegation already finished', 409)
    d.status = FederationDelegationStatus.CANCELLED
    d.outcome = {'cancel_reason': reason} if reason else {}
    d.finished_at = datetime.utcnow()
    db.session.commit()

    # 关键：告诉对端「别跑了」。不传播的话对端会继续执行到完成。
    # 用 already-terminal/succeeded 的情形在服务端幂等处理，失败只记录不抛。
    notify = {'sent': False, 'reason': ''}
    try:
        peer = db.session.get(FederationPeer, d.peer_id)
        if peer and peer.status == FederationPeerStatus.ACTIVE:
            # 必须打到对端的**入站**端点：/federation/delegations/<id>/cancel 是
            # 对端自己的「发起方撤回」入口，对端的账本里没有这条委托（那是我们这边
            # 的账本），会直接 404，B 的任务也就不会停。
            result = call_peer(
                peer, 'POST',
                f"/todo-for-ai/api/v1/federation/inbound/delegations/{d.delegation_id}/cancel",
                {'reason': reason})
            notify = {'sent': bool(result.ok),
                      'reason': '' if result.ok else (result.error or str(result.status))}
        else:
            notify = {'sent': False, 'reason': 'PEER_NOT_ACTIVE'}
    except Exception as exc:  # noqa: BLE001 — 撤回本身已落库
        notify = {'sent': False, 'reason': str(exc)[:200]}
    return d


def sweep_timeouts(now: Optional[datetime] = None) -> int:
    """把超过窗口仍无结果的委托标记 TIMEOUT；返回变更数（调度器接入点）。"""
    now = now or datetime.utcnow()
    rows = FederationDelegation.query.filter(
        FederationDelegation.status.in_((FederationDelegationStatus.DISPATCHED,
                                         FederationDelegationStatus.ACCEPTED)),
        FederationDelegation.expires_at.isnot(None),
        FederationDelegation.expires_at < now,
    ).all()
    for d in rows:
        d.status = FederationDelegationStatus.TIMEOUT
        d.outcome = {'reason': 'no_result_within_window'}
        d.finished_at = now
        if d.local_task_id:
            _reconcile_local_task(d)
    if rows:
        db.session.commit()

    # 超时同样要通知对端停掉：否则发起方已经判超时，对端还在白跑，
    # 甚至过一会儿把结果回传到一个已终态的委托上。失败只记录不抛。
    notified = 0
    for d in rows:
        peer = db.session.get(FederationPeer, d.peer_id)
        if not peer or peer.status != FederationPeerStatus.ACTIVE:
            continue
        try:
            result = call_peer(
                peer, 'POST',
                f"/todo-for-ai/api/v1/federation/inbound/delegations/{d.delegation_id}/cancel",
                {'reason': 'execution window expired on origin site'})
            if result.ok:
                notified += 1
        except Exception:  # noqa: BLE001 — 超时判定已经落库
            continue
    return len(rows)


def delegation_views(*, peer_id: Optional[int] = None,
                     status: Optional[str] = None,
                     limit: int = 50,
                     before_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """委托账本：按 id 倒序。``before_id`` 是游标分页（翻更早的记录）。

    用 id 游标而不是 offset：跨站委托在持续新增，offset 分页会漏／重。
    """
    query = FederationDelegation.query
    if peer_id:
        query = query.filter_by(peer_id=int(peer_id))
    if status:
        query = query.filter_by(status=status)
    if before_id:
        query = query.filter(FederationDelegation.id < int(before_id))
    rows = query.order_by(FederationDelegation.id.desc()).limit(max(1, min(limit, 200))).all()
    return [_delegation_public_dict(d) for d in rows]


def inbound_pending(peer_site_id: str) -> List[Dict[str, Any]]:
    """对端查询「还有哪些我发给你但没回报结果」的委托（pull 兜底用）。"""
    rows = FederationDelegation.query.filter_by(peer_site_id=peer_site_id).filter(
        FederationDelegation.status.in_((FederationDelegationStatus.DISPATCHED,
                                         FederationDelegationStatus.ACCEPTED))
    ).order_by(FederationDelegation.id.asc()).limit(100).all()
    return [_delegation_public_dict(d) for d in rows]


