"""首页看板分析接口缓存（Redis L2 + 进程内 L1 回退）。

设计要点：
- 缓存键按用户隔离（``dashboard:user:{user_id}:analytics:{namespace}:{hash}``），
  复用 ``invalidate_user_caches(user_id, invalidate_dashboard=True)`` 的清理前缀；
- 请求参数规范化后进入 key（排除凭证 ``token``），避免过滤条件之间串数据；
- Redis 不可用/运行期异常时静默回退到进程内短 TTL 缓存，不影响接口可用性；
- 只缓存 GET 且 HTTP 200 的 JSON 响应；大响应（> 1MB）跳过缓存；
- 默认 TTL 60 秒，看板类分析数据允许短暂陈旧以换取响应速度。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from functools import wraps
from typing import Any, Optional

from flask import Response, current_app, g, request

from core.redis_client import get_json as redis_get_json, set_json as redis_set_json

DASHBOARD_ANALYTICS_CACHE_TTL_SECONDS = 60
SECURITY_EVENTS_CACHE_TTL_SECONDS = 30
LOCAL_CACHE_TTL_SECONDS = 60
LOCAL_CACHE_MAX_ENTRIES = 2048
MAX_CACHEABLE_RESPONSE_BYTES = 1024 * 1024

_local_cache: "OrderedDict[str, dict]" = OrderedDict()
_local_lock = threading.RLock()


def _cache_enabled() -> bool:
    try:
        return bool(current_app.config.get("DASHBOARD_CACHE_ENABLED", True))
    except RuntimeError:
        return True


def _build_keys(user_id: int, namespace: str, identifier: str) -> tuple[str, str]:
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:24]
    local_key = f"user:{int(user_id)}:analytics:{namespace}:{digest}"
    redis_key = f"dashboard:{local_key}"
    return local_key, redis_key


def _local_get(local_key: str) -> Any:
    now = time.time()
    with _local_lock:
        entry = _local_cache.get(local_key)
        if not entry:
            return None
        if entry["expires_at"] <= now:
            _local_cache.pop(local_key, None)
            return None
        _local_cache.move_to_end(local_key)
        return entry["value"]


def _local_set(local_key: str, value: Any, ttl_seconds: int) -> None:
    ttl = max(1, int(ttl_seconds))
    with _local_lock:
        _local_cache[local_key] = {
            "value": value,
            "expires_at": time.time() + ttl,
        }
        _local_cache.move_to_end(local_key)
        while len(_local_cache) > LOCAL_CACHE_MAX_ENTRIES:
            _local_cache.popitem(last=False)


def get_cached_value(user_id: int, namespace: str, identifier: str,
                     ttl_seconds: int = DASHBOARD_ANALYTICS_CACHE_TTL_SECONDS) -> Any:
    """读取缓存：先本地 L1，再 Redis L2；Redis 异常时回退本地。"""
    if not _cache_enabled():
        return None
    local_key, redis_key = _build_keys(user_id, namespace, identifier)

    cached = _local_get(local_key)
    if cached is not None:
        return cached

    try:
        raw = redis_get_json(redis_key)
    except Exception:  # noqa: BLE001 - 缓存故障不能影响接口
        raw = None

    if raw is not None:
        _local_set(local_key, raw, min(ttl_seconds, LOCAL_CACHE_TTL_SECONDS))
        return raw

    return None


def set_cached_value(user_id: int, namespace: str, identifier: str, value: Any,
                     ttl_seconds: int = DASHBOARD_ANALYTICS_CACHE_TTL_SECONDS) -> None:
    """写入缓存：Redis 写入失败时仍保留进程内回退副本。"""
    if not _cache_enabled():
        return
    local_key, redis_key = _build_keys(user_id, namespace, identifier)
    ttl = max(1, int(ttl_seconds))

    try:
        redis_set_json(redis_key, value, ttl)
    except Exception:  # noqa: BLE001 - 缓存故障不能影响接口
        pass

    _local_set(local_key, value, min(ttl, LOCAL_CACHE_TTL_SECONDS))


def clear_local_analytics_cache(user_id: Optional[int] = None) -> None:
    """清理进程内分析缓存（按用户或全部）。"""
    if user_id is None:
        with _local_lock:
            _local_cache.clear()
        return

    prefix = f"user:{int(user_id)}:analytics:"
    with _local_lock:
        for key in [k for k in _local_cache.keys() if k.startswith(prefix)]:
            _local_cache.pop(key, None)


def clear_analytics_cache(user_id: Optional[int] = None) -> None:
    """清理进程内回退缓存；传入 user_id 时同时清理 Redis 中该用户的分析缓存。"""
    clear_local_analytics_cache(user_id)
    if user_id is None:
        return
    try:
        from core.redis_client import get_redis_client

        client = get_redis_client()
        if not client:
            return
        pattern = f"dashboard:user:{int(user_id)}:analytics:*"
        keys = list(client.scan_iter(match=pattern, count=200))
        if keys:
            client.delete(*keys)
    except Exception:  # noqa: BLE001
        pass


def _canonical_request_identifier() -> str:
    """规范化 GET 查询参数（排序、去重 token），生成稳定的缓存标识。"""
    pairs: list[tuple[str, str]] = []
    for key in sorted(request.args.keys()):
        if key.lower() == "token":
            continue
        for value in sorted(request.args.getlist(key)):
            pairs.append((key, value))
    return json.dumps(pairs, ensure_ascii=False, separators=(",", ":"))


def _serialize_response(response) -> Optional[dict]:
    if response.status_code != 200:
        return None
    if not response.is_json or response.direct_passthrough:
        return None
    body = response.get_data(as_text=True)
    if len(body.encode("utf-8")) > MAX_CACHEABLE_RESPONSE_BYTES:
        return None
    return {
        "body": body,
        "status": response.status_code,
        "content_type": response.headers.get("Content-Type", "application/json"),
    }


def _response_from_payload(payload: Any) -> Optional[Response]:
    if not isinstance(payload, dict) or "body" not in payload:
        return None
    response = Response(payload.get("body") or "", status=payload.get("status", 200))
    content_type = payload.get("content_type")
    if content_type:
        response.headers["Content-Type"] = content_type
    return response


def dashboard_cached(namespace: Optional[str] = None,
                     ttl_seconds: int = DASHBOARD_ANALYTICS_CACHE_TTL_SECONDS):
    """缓存看板 GET JSON 接口的装饰器。

    必须放在 ``@unified_auth_required`` 之下（紧邻视图函数），
    这样装饰器内可以通过 ``g.current_user`` 读取已认证用户并隔离缓存。
    """
    def decorator(view):
        view_identifier = f"{view.__module__}.{view.__name__}"
        cache_namespace = namespace or view_identifier

        @wraps(view)
        def wrapper(*args, **kwargs):
            if request.method != "GET":
                return view(*args, **kwargs)

            user = getattr(g, "current_user", None)
            user_id = getattr(user, "id", None)
            if user_id is None:
                return view(*args, **kwargs)

            # 多个接口可显式共享 namespace（如 security_events）；
            # identifier 必须包含视图标识，避免同参数下不同接口互相串缓存。
            identifier = f"{view_identifier}:{_canonical_request_identifier()}"
            cached_payload = get_cached_value(
                user_id, cache_namespace, identifier, ttl_seconds=ttl_seconds
            )
            if cached_payload is not None:
                cached_response = _response_from_payload(cached_payload)
                if cached_response is not None:
                    return cached_response

            response = current_app.make_response(view(*args, **kwargs))
            payload = _serialize_response(response)
            if payload is not None:
                set_cached_value(
                    user_id, cache_namespace, identifier, payload,
                    ttl_seconds=ttl_seconds,
                )
            return response

        return wrapper

    return decorator
