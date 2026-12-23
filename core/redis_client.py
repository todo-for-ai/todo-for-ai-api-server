"""
Redis 客户端工具
"""

import json
import time
import redis
from flask import current_app
from datetime import date, datetime
from decimal import Decimal


_redis_client = None
_redis_retry_after = 0.0
REDIS_RETRY_INTERVAL_SECONDS = 30


def _json_default(value):
    """JSON 序列化兜底处理"""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if hasattr(value, 'value'):
        return value.value
    return str(value)


def _mark_redis_unavailable(client=None):
    """标记 Redis 不可用，并在冷却期内快速失败，避免每个请求都卡在连接超时。"""
    global _redis_client, _redis_retry_after
    if client is None or client is _redis_client:
        _redis_client = None
        _redis_retry_after = time.monotonic() + REDIS_RETRY_INTERVAL_SECONDS


def get_redis_client():
    """获取 Redis 客户端，失败时返回 None"""
    global _redis_client

    if _redis_client is not None:
        return _redis_client

    if time.monotonic() < _redis_retry_after:
        return None

    try:
        if not current_app.config.get('REDIS_ENABLED', True):
            return None

        _redis_client = redis.Redis(
            host=current_app.config.get('REDIS_HOST', '127.0.0.1'),
            port=current_app.config.get('REDIS_PORT', 6379),
            db=current_app.config.get('REDIS_DB', 0),
            password=current_app.config.get('REDIS_PASSWORD'),
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=current_app.config.get('REDIS_SOCKET_TIMEOUT', 2),
        )
        _redis_client.ping()
        return _redis_client
    except Exception as e:
        current_app.logger.warning(f"Redis unavailable, fallback to memory cache: {e}")
        _mark_redis_unavailable()
        return None


def get_json(key):
    """从 Redis 读取 JSON；运行期异常时降级返回 None。"""
    client = get_redis_client()
    if not client:
        return None

    try:
        raw = client.get(key)
    except Exception as e:  # noqa: BLE001 - 缓存故障不能拖垮业务接口
        try:
            current_app.logger.warning(f"Redis get failed, fallback to memory cache: {e}")
        except Exception:
            pass
        _mark_redis_unavailable(client)
        return None

    if not raw:
        return None

    try:
        return json.loads(raw)
    except Exception:
        return None


def set_json(key, value, ttl_seconds):
    """写入 JSON 到 Redis；序列化或运行期异常时降级返回 False。"""
    client = get_redis_client()
    if not client:
        return False

    try:
        payload = json.dumps(value, default=_json_default)
        client.setex(key, ttl_seconds, payload)
    except Exception as e:  # noqa: BLE001 - 缓存故障不能拖垮业务接口
        try:
            current_app.logger.warning(f"Redis set failed, fallback to memory cache: {e}")
        except Exception:
            pass
        _mark_redis_unavailable(client)
        return False
    return True
