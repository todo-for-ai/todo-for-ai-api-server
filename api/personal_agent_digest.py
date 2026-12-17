"""Personal Agent 主动推送调度器。

像 Grok / Meta AI 那样「没事也会来找你」——但没有后台循环就永远是被动问答。
本模块在 Flask 进程内起一个**轻量线程**：

- 每 ``interval_seconds`` 秒扫一遍「已启用个人代理且工作区活跃」的用户；
- 对每个用户跑一次 ``digest``（收件箱要点 → 助手消息）；
- ``digest`` 自带同日同摘要去重，没新情况不推；
- 只接单进程部署（本仓库默认就是单进程 Flask + SQLite/MySQL）；多 worker
  部署请改用外部 cron 调 ``POST /agents/personal/chat/digest``，避免重复推送。

开关：环境变量 ``PERSONAL_AGENT_DIGEST_INTERVAL``（秒，<=0 关闭，默认关闭），
``PERSONAL_AGENT_DIGEST_LIMIT``（单轮最多处理多少用户，默认 50）。
"""

from __future__ import annotations

import logging
import os
import threading
import time

log = logging.getLogger(__name__)

_state = {
    'started': False,
    'thread': None,
    'stop': None,
}


def _enabled() -> bool:
    try:
        interval = float(os.environ.get('PERSONAL_AGENT_DIGEST_INTERVAL', '0'))
    except ValueError:
        return False
    return interval > 0


def run_once(limit: int = 50) -> int:
    """跑一轮推送，返回实际推送人数。可在测试里直接调用（无需线程）。"""
    from models import db, PersonalAgentProfile, User
    from api import personal_agent_chat_host as chat_host

    pushed = 0
    profiles = (PersonalAgentProfile.query
                .filter(PersonalAgentProfile.is_enabled.is_(True))
                .order_by(PersonalAgentProfile.id.asc())
                .limit(max(1, int(limit)))
                .all())
    for profile in profiles:
        try:
            owner = db.session.get(User, profile.user_id)
            if owner is None or not getattr(owner, 'is_active', lambda: True)():
                continue
            status = chat_host.describe_llm_status()
            if not status.get('configured'):
                # 没有模型时 digest 只能回原文，仍有价值（收件箱摘要）
                pass
            reply = chat_host.service_for(owner).run_digest(owner)
            if reply is not None:
                pushed += 1
        except Exception:  # noqa: BLE001 — 单个用户失败不影响其他人
            db.session.rollback()
            log.warning('personal_agent.digest.user_failed', exc_info=True)
    return pushed


def _loop(stop: threading.Event, interval: float, limit: int) -> None:
    from app import app  # 延迟导入：调用方已创建 app
    while not stop.is_set():
        try:
            with app.app_context():
                run_once(limit)
        except Exception:  # noqa: BLE001
            log.warning('personal_agent.digest.loop_failed', exc_info=True)
        stop.wait(interval)


def start(app=None) -> bool:
    """启动后台线程（幂等）。返回是否真的启动了。"""
    if _state['started'] or not _enabled():
        return False
    try:
        interval = float(os.environ.get('PERSONAL_AGENT_DIGEST_INTERVAL', '0'))
        limit = int(os.environ.get('PERSONAL_AGENT_DIGEST_LIMIT', '50'))
    except ValueError:
        return False
    stop = threading.Event()
    thread = threading.Thread(target=_loop, args=(stop, interval, limit),
                              name='personal-agent-digest', daemon=True)
    _state.update(started=True, thread=thread, stop=stop)
    thread.start()
    log.info('personal_agent.digest.started interval=%s limit=%s', interval, limit)
    return True


def stop() -> None:
    if _state['stop'] is not None:
        _state['stop'].set()
    _state.update(started=False, thread=None, stop=None)


__all__ = ['run_once', 'start', 'stop']
