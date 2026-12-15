"""站点身份与对端配对（谁可以和我协作）。"""

import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import or_

from models import (
    db,
    FederationPeer,
    FederationPeerStatus,
    FederationSite,
    FederationSiteStatus,
)
from services.federation_signing import new_site_key

from ._common import (
    FEDERATION_VERSION,
    SITE_ROW_ID,
    FederationError,
    FederationNotFoundError,
    FederationPointConflictError,
    _decrypt,
    _encrypt,
)


def get_or_create_site(site_name: str = '', site_url: Optional[str] = None) -> FederationSite:
    """幂等获取本实例站点身份；首次调用生成 site_id 与主密钥。"""
    site = db.session.get(FederationSite, SITE_ROW_ID)
    if site:
        changed = False
        if site_name and site.site_name != site_name:
            site.site_name = site_name
            changed = True
        if site_url and site.site_url != site_url:
            site.site_url = site_url
            changed = True
        if changed:
            db.session.commit()
        return site

    site = FederationSite(
        id=SITE_ROW_ID,
        site_id=f"site_{new_site_key()[6:][:24]}",
        site_name=(site_name or os.getenv('FEDERATION_SITE_NAME') or 'Todo4AI').strip()[:255],
        site_url=(site_url or os.getenv('FEDERATION_SITE_URL') or None),
        site_key_encrypted=_encrypt(new_site_key()),
        status=FederationSiteStatus.ACTIVE,
        meta={'federation_version': FEDERATION_VERSION, 'created_by': 'system'},
        created_by='system',
    )
    db.session.add(site)
    db.session.commit()
    return site


def site_public_dict(site: Optional[FederationSite] = None) -> Dict[str, Any]:
    site = site or get_or_create_site()
    out = site.to_dict()
    out['federation_version'] = FEDERATION_VERSION
    out['enabled'] = site.status == FederationSiteStatus.ACTIVE
    return out






def _normalize_url(url: str) -> str:
    url = (url or '').strip().rstrip('/')
    if not url:
        raise FederationError('peer_url is required')
    if not (url.startswith('http://') or url.startswith('https://')):
        raise FederationError('peer_url must start with http:// or https://')
    return url


def create_peer(*, peer_name: str, peer_url: str,
                peer_site_id: Optional[str] = None,
                remote_inbound_key: Optional[str] = None,
                capabilities: Optional[list] = None,
                labels: Optional[dict] = None,
                workspace_id: Optional[int] = None,
                created_by: str = 'human') -> Tuple[FederationPeer, str]:
    """登记一个对端并生成我方签发给它的 peer_key。

    ``remote_inbound_key`` 是对端已有站点身份时它给我的凭据；若先由我方 create
    peer（对端随后在自己的实例里调用 ``inbound`` 登记），可先不填，对端在
    首次握手时回传它的 ``federation_site_key``（见 accept_inbound）。
    返回 (peer, 我方签发的明文 peer_key)。
    """
    peer_url = _normalize_url(peer_url)
    if FederationPeer.query.filter_by(peer_url=peer_url).first():
        raise FederationPointConflictError('A peer with this URL already exists')
    if peer_site_id and FederationPeer.query.filter_by(peer_site_id=peer_site_id).first():
        raise FederationPointConflictError('A peer with this site_id already exists')

    peer_key = new_site_key()
    peer = FederationPeer(
        peer_site_id=(peer_site_id or '').strip() or None,
        peer_name=(peer_name or peer_url)[:255],
        peer_url=peer_url,
        peer_key=peer_key,
        remote_inbound_key_encrypted=_encrypt(remote_inbound_key) if remote_inbound_key else None,
        workspace_id=workspace_id,
        status=FederationPeerStatus.ACTIVE if remote_inbound_key else FederationPeerStatus.PENDING,
        capabilities=[str(c) for c in (capabilities or [])],
        labels={str(k): str(v) for k, v in (labels or {}).items()},
        meta={'created_via': 'create_peer'},
        created_by=created_by,
    )
    db.session.add(peer)
    db.session.commit()
    return peer, peer_key


def accept_inbound(*, peer_site_id: str, peer_name: str,
                   from_site_key: Optional[str],
                   remote_url: Optional[str] = None,
                   capabilities: Optional[list] = None,
                   labels: Optional[dict] = None,
                   created_by: str = 'system') -> Tuple[FederationPeer, str]:
    """对端在我方 create_peer 后在这里「登记入站」：交换我方发给它的 peer_key。

    调用方（对端）出示它自己的站点密钥 ``from_site_key``——我们存下来当
    ``remote_inbound_key``（我方出站调用时出示），后续回调也用它来验签。
    幂等：同一 site_id 重复调用返回既有行并刷新凭据。
    """
    peer_site_id = (peer_site_id or '').strip()
    if not peer_site_id:
        raise FederationError('peer_site_id is required')
    if peer_site_id == get_or_create_site().site_id:
        raise FederationError('Cannot register yourself as a peer')

    peer = FederationPeer.query.filter(
        or_(
            FederationPeer.peer_site_id == peer_site_id,
            FederationPeer.peer_url == (_normalize_url(remote_url) if remote_url else None),
        )
    ).first()
    if not peer:
        raise FederationError('No local peer entry matches this site; create a peer first', 404)

    if peer.status == FederationPeerStatus.REVOKED:
        raise FederationError('This peer has been revoked', 403)

    if from_site_key:
        peer.remote_inbound_key_encrypted = _encrypt(from_site_key)
    peer.peer_site_id = peer_site_id
    if peer_name:
        peer.peer_name = peer_name[:255]
    if capabilities:
        peer.capabilities = [str(c) for c in capabilities]
    if labels:
        peer.labels = {str(k): str(v) for k, v in labels.items()}
    peer.status = FederationPeerStatus.ACTIVE
    peer.last_seen_at = datetime.utcnow()
    db.session.commit()
    return peer, (peer.peer_key or '')


def inbound_status(peer_site_id: str) -> Dict[str, Any]:
    """对端查询「我是否已与这个发起方配对」（无副作用，仅返回查得到的状态）。"""
    site = get_or_create_site()
    if peer_site_id == site.site_id:
        return {'configured': False, 'reason': 'SELF'}
    peer = FederationPeer.query.filter_by(peer_site_id=peer_site_id).first()
    if not peer:
        return {'configured': False, 'reason': 'UNKNOWN_PEER', 'my_site_id': site.site_id}
    return {
        'configured': peer.status == FederationPeerStatus.ACTIVE,
        'reason': 'OK' if peer.status == FederationPeerStatus.ACTIVE else peer.status.upper(),
        'peer_name': peer.peer_name,
        'peer_status': peer.status,
        'my_site_id': site.site_id,
    }


def list_peers(workspace_id: Optional[int] = None) -> List[FederationPeer]:
    query = FederationPeer.query
    if workspace_id is not None:
        query = query.filter_by(workspace_id=workspace_id)
    return query.order_by(FederationPeer.created_at.desc()).all()


def get_peer(peer_id: int) -> FederationPeer:
    peer = db.session.get(FederationPeer, peer_id)
    if not peer:
        raise FederationNotFoundError('Peer not found')
    return peer


def update_peer(peer_id: int, data: Dict[str, Any]) -> FederationPeer:
    peer = get_peer(peer_id)
    if peer.status == FederationPeerStatus.REVOKED and not data.get('status'):
        raise FederationError('Peer is revoked; re-enable it before updating', 403)
    for field in ('peer_name', 'peer_url'):
        if data.get(field):
            setattr(peer, field, str(data[field])[:500].strip())
    if data.get('peer_url'):
        peer.peer_url = _normalize_url(peer.peer_url)
    if isinstance(data.get('capabilities'), list):
        peer.capabilities = [str(c) for c in data['capabilities']]
    if isinstance(data.get('labels'), dict):
        peer.labels = {str(k): str(v) for k, v in data['labels'].items()}
    if data.get('status') in (FederationPeerStatus.ACTIVE, FederationPeerStatus.REVOKED):
        peer.status = data['status']
    if data.get('remote_inbound_key'):
        peer.remote_inbound_key_encrypted = _encrypt(str(data['remote_inbound_key']))
    db.session.commit()
    return peer


def revoke_peer(peer_id: int) -> FederationPeer:
    peer = get_peer(peer_id)
    peer.status = FederationPeerStatus.REVOKED
    db.session.commit()
    return peer


