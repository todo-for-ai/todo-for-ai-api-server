"""
站点联邦签名协议（HMAC-SHA256 + 时间窗 + nonce 防重放）。

为什么不用 JWTs / mTLS：联邦对端可能是一台家用笔记本跑的小实例，部署成本越
低越好。**共享密钥 + 每次请求签名** 是最小可行且足够安全的方案：密钥从不随
请求传输，签名覆盖方法/路径/查询/时间戳/nonce/body 摘要，任何一位被改动都会
验签失败。

签名规范（两端必须逐字节一致）::

    canonical = METHOD + "\\n"
              + PATH + "\\n"
              + QUERY + "\\n"
              + TIMESTAMP + "\\n"
              + NONCE + "\\n"
              + sha256_hex(raw_body)

    X-Federation-Site:    <发送方 site_id>
    X-Federation-Timestamp: <unix 秒>
    X-Federation-Nonce:   <32+ 位随机串>
    X-Federation-Signature: hmac_sha256(shared_key, canonical).hexdigest()

验签方按发送方 site_id 找到该对端的共享密钥（即配对时发给它的 peer_key），
校验时间窗（默认 ±5 分钟）与 nonce 唯一性（落库，见 FederationSignatureNonce）。

共享密钥的取法按**方向**区分（详见 services/federation.py）：
- 对端 → 我方（回调/接收我的委托时出示）用 ``FederationPeer.peer_key``；
- 我方 → 对端（我出站派活）用 ``remote_inbound_key`` 的明文。
"""

import hashlib
import hmac
import secrets
import time
from typing import Optional, Tuple

# 签名时间窗。跨云/跨机房实例的时钟常有分钟级漂移，5 分钟在真实部署里偏紧
# （一漂移就表现为「signature outside window」的 401，很难排查）。放宽到 15 分钟，
# 重放防护仍由 nonce 唯一性兜底，不依赖窗口长短。
DEFAULT_TIME_WINDOW_SECONDS = 15 * 60
NONCE_MIN_LENGTH = 16
NONCE_MAX_LENGTH = 128


class FederationSignatureError(Exception):
    """验签失败（调用方映射为 401/409）。"""

    def __init__(self, reason: str, status_code: int = 401):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


def new_site_key() -> str:
    """生成站点/对端密钥（URL 安全随机串，可直接复制粘贴配对）。"""
    return f"fsite_{secrets.token_urlsafe(36)}"


def new_nonce() -> str:
    return secrets.token_urlsafe(24)


def _digest_body(body: bytes) -> str:
    return hashlib.sha256(body or b'').hexdigest()


def canonical_string(method: str, path: str, query: str, timestamp: str, nonce: str,
                     body: bytes) -> str:
    """规范化待签名串。path/query 必须在两端以**完全一致**的形态出现。"""
    return "\n".join([
        (method or 'GET').upper(),
        path or '/',
        query or '',
        str(timestamp),
        nonce,
        _digest_body(body),
    ])


def sign_payload(shared_key: str, method: str, path: str, query: str, timestamp: str,
                 nonce: str, body: bytes) -> str:
    message = canonical_string(method, path, query, timestamp, nonce, body)
    return hmac.new(shared_key.encode(), message.encode(), hashlib.sha256).hexdigest()


def build_signature_headers(site_id: str, shared_key: str, method: str, path: str,
                            query: str, body: bytes,
                            timestamp: Optional[int] = None,
                            nonce: Optional[str] = None) -> dict:
    """构造签名头（出站调用用）。"""
    ts = str(timestamp if timestamp is not None else int(time.time()))
    n = nonce or new_nonce()
    signature = sign_payload(shared_key, method, path, query, ts, n, body)
    return {
        'X-Federation-Site': site_id,
        'X-Federation-Timestamp': ts,
        'X-Federation-Nonce': n,
        'X-Federation-Signature': signature,
    }


def verify_signature(shared_key: str, method: str, path: str, query: str, body: bytes,
                     headers, now: Optional[int] = None,
                     time_window_seconds: int = DEFAULT_TIME_WINDOW_SECONDS) -> str:
    """校验签名头；通过返回 nonce（调用方落库防重放），失败抛 FederationSignatureError。

    headers 取值兼容 Flask ``request.headers``（不区分大小写）与普通 dict。
    """
    def get(name):
        try:
            return headers.get(name)
        except Exception:  # noqa: BLE001
            return None

    site_id = (get('X-Federation-Site') or '').strip()
    ts_raw = (get('X-Federation-Timestamp') or '').strip()
    nonce = (get('X-Federation-Nonce') or '').strip()
    signature = (get('X-Federation-Signature') or '').strip().lower()

    if not site_id:
        raise FederationSignatureError('missing X-Federation-Site')
    if not signature:
        raise FederationSignatureError('missing X-Federation-Signature')
    if not ts_raw.isdigit():
        raise FederationSignatureError('invalid X-Federation-Timestamp')
    if len(nonce) < NONCE_MIN_LENGTH or len(nonce) > NONCE_MAX_LENGTH:
        raise FederationSignatureError('invalid X-Federation-Nonce')

    now_ts = int(now if now is not None else time.time())
    skew = int(ts_raw) - now_ts
    if abs(skew) > time_window_seconds:
        raise FederationSignatureError(
            f'签名时间戳超出允许窗口（本机与对方时钟相差约 {abs(skew)} 秒，'
            f'允许 {time_window_seconds} 秒）；请检查两台机器的 NTP 同步',
            status_code=401)

    expected = sign_payload(shared_key, method, path, query, ts_raw, nonce, body)
    if not hmac.compare_digest(expected, signature):
        raise FederationSignatureError('signature mismatch', status_code=401)
    return nonce


def split_query(query_string: str) -> str:
    """查询串原样返回（两端必须一致：调用方用 url 里的 query 原文）。"""
    return query_string or ''


def json_body_bytes(body) -> Tuple[bytes, dict]:
    """把 dict 编成稳定字节（与签名一致），返回 (bytes, 可复用对象)。

    用紧凑分隔符与保序 dict 序列化，避免两端 JSON 空白差异破坏签名。
    """
    import json

    try:
        payload = body if isinstance(body, dict) else {}
        raw = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode()
        return raw, payload
    except Exception:  # noqa: BLE001 — 不可序列化时退化为空体（上层会拒绝）
        return b'', {}
