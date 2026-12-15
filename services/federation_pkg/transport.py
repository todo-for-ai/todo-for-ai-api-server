"""联邦传输层：入站验签（HMAC + 防重放）与出站签名调用。"""

import json
import urllib.error
import urllib.request
from datetime import datetime
from typing import Optional

from models import (
    db,
    FederationPeer,
    FederationPeerStatus,
    FederationSignatureNonce,
)
from services.federation_signing import (
    FederationSignatureError,
    build_signature_headers,
    json_body_bytes,
    verify_signature,
)

from ._common import (
    DEFAULT_CALL_TIMEOUT,
    FEDERATION_VERSION,
    FederationAuthError,
    FederationError,
    _decrypt,
)
from .site import get_or_create_site




def _shared_secret_for_inbound(peer: FederationPeer) -> str:
    """对端→我方：用我发给它的 peer_key 校验。"""
    if not peer.peer_key:
        raise FederationAuthError('Peer has no inbound key on file')
    return peer.peer_key


def _shared_secret_for_outbound(peer: FederationPeer) -> str:
    """我方→对端：用对端给我的密钥（解密）签名。"""
    secret = _decrypt(peer.remote_inbound_key_encrypted)
    if not secret:
        raise FederationError('Peer has no outbound credential; complete the pairing handshake')
    return secret


def authenticate_inbound(request) -> FederationPeer:
    """校验一个入站联邦请求：解析发送方 site_id → 找对端 → 验签 → 防重放。

    失败抛 FederationAuthError/FederationSignatureError；成功返回 peer 并刷新
    last_seen_at，同时登记 nonce（非事务内提交由调用方统一 commit）。
    """
    headers = request.headers
    claimed_site = (headers.get('X-Federation-Site') or '').strip()
    if not claimed_site:
        raise FederationAuthError('missing X-Federation-Site')
    peer = FederationPeer.query.filter_by(peer_site_id=claimed_site).first()
    if not peer:
        raise FederationAuthError('untrusted site')
    if peer.status == FederationPeerStatus.REVOKED:
        raise FederationAuthError('peer revoked')

    raw_body = request.get_data(cache=True) or b''
    # 查询串必须用**线上原始字节**参与签名：两端都以 wire 形态计算，
    # 避免 urlencode 的编码差异（+ 与 %20 等）破坏签名。
    query = request.query_string.decode('utf-8', errors='replace')
    path = request.path or '/'
    nonce = verify_signature(
        _shared_secret_for_inbound(peer),
        request.method, path, query, raw_body, headers,
    )

    now = datetime.utcnow()
    # 防重放：同一 nonce 只能出现一次（唯一约束兜底并发）
    exists = FederationSignatureNonce.query.filter_by(
        peer_site_id=claimed_site, nonce=nonce).first()
    if exists:
        raise FederationAuthError('replayed nonce')
    db.session.add(FederationSignatureNonce(
        peer_site_id=claimed_site, nonce=nonce, seen_at=now, created_by='system'))

    peer.last_seen_at = now
    return peer


class CalledSiteResponse:
    """出站调用结果（结构化，不抛 HTTP 异常）。"""

    def __init__(self, ok: bool, status: int, payload: Optional[dict] = None,
                 error: Optional[str] = None):
        self.ok = ok
        self.status = status
        self.payload = payload or {}
        self.error = error


def check_peer_health(peer: FederationPeer) -> dict:
    """对端连通性自检：签名调用它的 /federation/status，给出可操作结论。

    为什么值得有：跨机器协作里「不通」是最常见的失败，用户在此之前只能
    派一个任务失败后才知道。自检在**不产生副作用**的端点上验证签名与配对
    是否真的成立，并把失败原因翻译成下一步该做什么。

    返回：
    - reachable: 网络层是否到达（连不上/超时 → False）
    - trusted: 对端是否认可我们的签名（False 说明密钥不匹配）
    - status_code / error / hint
    """
    result = call_peer(peer, 'GET', '/todo-for-ai/api/v1/federation/status')
    info = {
        'peer_id': peer.id,
        'peer_site_id': peer.peer_site_id,
        'peer_url': peer.peer_url,
        'peer_status': peer.status,
        'reachable': bool(result.status),
        'trusted': False,
        'status_code': result.status,
        'error': result.error,
        'hint': '',
    }
    if not result.status:
        from .delegations import _delivery_failure_hint
        info['hint'] = _delivery_failure_hint(peer, result)
        return info
    if result.status == 200:
        payload = result.payload or {}
        data = payload.get('data') or payload
        info['trusted'] = True
        info['remote_site_id'] = data.get('my_site_id')
        info['remote_configured'] = data.get('configured')
        # 对端重装会生成新的 site_id。我们能签通说明密钥仍匹配（说明它保留了我们
        # 发给它的 inbound_key），但身份已变——此前记录的对端 site_id 就不再准确，
        # 后续以 site_id 关联的委托/日志会对不上。给个明确提示而不是装作没事。
        observed = str(data.get('my_site_id') or '')
        recorded = str(peer.peer_site_id or '')
        if recorded and observed and recorded != observed:
            info['site_id_mismatch'] = True
            info['hint'] = (
                f'对端站点身份已变化（记录为 {recorded}，实际为 {observed}）：'
                '可能是对端重装/重建实例。请确认后把对端记录更新为新的站点 ID，'
                '否则按 site_id 关联的委托会错配。')
        else:
            info['hint'] = '双向可达，可以派发任务'
        return info
    from .delegations import _delivery_failure_hint
    info['hint'] = _delivery_failure_hint(peer, result)
    return info


def call_peer(peer: FederationPeer, method: str, path: str, body: Optional[dict] = None,
              timeout: int = DEFAULT_CALL_TIMEOUT) -> CalledSiteResponse:
    """签名调用对端 API。path 以 ``/`` 开头（相对 peer_url）。

    对端 API 基址约定与本地一致（``/todo-for-ai/api/v1/...``），只追加本模块
    的联邦路径，保证两个实例互相理解。
    """
    site = get_or_create_site()
    secret = _shared_secret_for_outbound(peer)
    raw_bytes, payload = json_body_bytes(body or {})
    url = peer.peer_url.rstrip('/') + path

    headers = build_signature_headers(
        site_id=site.site_id, shared_key=secret,
        method=method, path=path, query='', body=raw_bytes,
    )
    headers['Content-Type'] = 'application/json'
    headers['X-Federation-Version'] = FEDERATION_VERSION
    if raw_bytes:
        headers['Content-Length'] = str(len(raw_bytes))

    req = urllib.request.Request(url, data=(raw_bytes or None), method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode('utf-8', errors='replace')
            try:
                parsed = json.loads(text) if text else {}
            except Exception:  # noqa: BLE001
                parsed = {'raw': text[:2000]}
            return CalledSiteResponse(ok=True, status=resp.status, payload=parsed)
    except urllib.error.HTTPError as e:
        try:
            parsed = json.loads(e.read().decode('utf-8', errors='replace') or '{}')
        except Exception:  # noqa: BLE001
            parsed = {}
        # 把对端响应体里的 message 带出来：对端常常已经解释了「为什么拒绝」
        # （例如「没有可用项目」），只报 HTTP 409 会让发起方无从排查。
        remote_message = ''
        if isinstance(parsed, dict):
            remote_message = str(parsed.get('message') or parsed.get('error') or '').strip()
        return CalledSiteResponse(
            ok=False, status=e.code, payload=parsed,
            error=f'HTTP {e.code}{": " + remote_message[:300] if remote_message else ""}')
    except Exception as e:  # noqa: BLE001 — 网络异常归为一次可重试失败
        return CalledSiteResponse(ok=False, status=0, error=str(e)[:300])


