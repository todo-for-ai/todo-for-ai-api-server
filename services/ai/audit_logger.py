"""AI 请求审计：缓冲 + 定时批量落库。"""

import threading
import time
from threading import Thread
from typing import List

from services.ai.errors import AIRequestContext


def _needs_web_context(logger):
    """是否需要在落库前借用 Flask app context。

    周期刷新线程没有请求上下文。若当前所在进程的 db 是真实 Flask-SQLAlchemy
    且此刻无 app context，就需要借一个；测试用 patch("models.db") 替换成桩，
    此时不需要（也没有 app 可借）。
    """
    try:
        from flask import has_app_context
        if has_app_context():
            return False
    except Exception:  # noqa: BLE001 — 非 flask 环境
        return False
    try:
        from models import db as _db
        return 'flask_sqlalchemy' in type(_db).__module__
    except Exception:  # noqa: BLE001
        return False


def _resolve_flask_app():
    """取模块级 Flask app（web 进程在 app.py 中创建）。"""
    try:
        from app import app as flask_app
        return flask_app
    except Exception:  # noqa: BLE001
        return None


class AIAuditLogger:
    """AI 审计日志记录器"""

    def __init__(self):
        self._buffer: List[AIRequestContext] = []
        self._lock = threading.Lock()
        self._flush_interval = 10  # 每10秒刷新
        self._start_flush_timer()

    def _start_flush_timer(self):
        """启动定时刷新"""
        def flush_periodically():
            while True:
                time.sleep(self._flush_interval)
                self.flush()

        thread = Thread(target=flush_periodically, daemon=True)
        thread.start()

    def log(self, context: AIRequestContext):
        """记录请求上下文"""
        with self._lock:
            self._buffer.append(context)

        # 如果缓冲区太大，立即刷新
        if len(self._buffer) >= 100:
            self.flush()

    def flush(self):
        """刷新日志到数据库。

        定时线程没有 Flask 请求上下文；不主动拿 app context 时
        `db.session` 会抛「Working outside of application context」，
        导致 AIRequestLog 永远不落库——而 workspace token 预算正是读这张表，
        预算就会永远读到 0。这里无上下文时自动进入 app context。
        """
        if not self._buffer:
            return

        if not _needs_web_context(self):
            self._flush_locked()
            return
        app = _resolve_flask_app()
        if app is None:
            # 解析不到 app（单元测试/非 web 进程）：按原路径执行，让错误暴露
            self._flush_locked()
            return
        with app.app_context():
            self._flush_locked()

    def _flush_locked(self):
        """实际落库（调用方负责提供 app context）。"""
        with self._lock:
            logs_to_save = self._buffer.copy()
            self._buffer.clear()

        try:
            # 异步保存到数据库
            from models import db, AIRequestLog

            for ctx in logs_to_save:
                log_entry = AIRequestLog(
                    request_id=ctx.request_id,
                    user_id=ctx.user_id,
                    user_email=ctx.user_email,
                    feature=ctx.feature,
                    prompt_tokens=ctx.prompt_tokens,
                    completion_tokens=ctx.completion_tokens,
                    total_tokens=ctx.total_tokens,
                    latency_ms=ctx.latency_ms,
                    cache_hit=ctx.cache_hit,
                    error_code=ctx.error_code.value,
                    error_message=ctx.error_message,
                    created_at=ctx.created_at
                )
                db.session.add(log_entry)

            db.session.commit()
        except Exception as e:
            # 保存失败时，打印错误但不抛出
            print(f"[AI Audit] Failed to save logs: {e}")
            # 重新放入缓冲区
            with self._lock:
                self._buffer.extend(logs_to_save)
