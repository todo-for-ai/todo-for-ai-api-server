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


def fire_due_reminders(now=None, *, limit: int = 100) -> int:
    """推送到点的提醒：写一场「助手消息」+ 一条站内通知。返回推送条数。

    与 digest 的区别：digest 看收件箱决定推不推；提醒是用户点名要的，
    到点就必须出现。``daily`` 重复的提醒推完顺延 24 小时。
    """
    from datetime import datetime as _dt, timedelta as _td
    from models import (
        db, PersonalAgentProfile, PersonalAgentReminder, User,
        UserNotification,
    )
    from api import personal_agent_chat_host as chat_host
    from personal_agent.platform import chat_service as chat

    now = now or _dt.utcnow()
    due = (PersonalAgentReminder.query
           .filter(PersonalAgentReminder.status == 'pending',
                   PersonalAgentReminder.fire_at <= now)
           .order_by(PersonalAgentReminder.fire_at.asc())
           .limit(max(1, int(limit))).all())
    fired = 0
    for reminder in due:
        try:
            owner = db.session.get(User, reminder.user_id)
            profile = PersonalAgentProfile.query.filter_by(
                user_id=reminder.user_id).first()
            if owner is None or profile is None:
                reminder.status = 'cancelled'
                db.session.commit()
                continue
            conv_row = None
            if reminder.conversation_id:
                conv_row = chat.get_conversation(reminder.conversation_id)
            if conv_row is None:
                # 没有指定会话时落到一条固定的「提醒」线程（存在就复用）
                from models import PersonalAgentConversation
                conv_row = (PersonalAgentConversation.query
                            .filter(PersonalAgentConversation.user_id == reminder.user_id,
                                    PersonalAgentConversation.kind == 'digest')
                            .order_by(PersonalAgentConversation.id.asc()).first())
            if conv_row is None:
                chat.create_conversation(profile, title='提醒', kind='digest')
                from models import PersonalAgentConversation
                conv_row = (PersonalAgentConversation.query
                            .filter(PersonalAgentConversation.user_id == reminder.user_id,
                                    PersonalAgentConversation.kind == 'digest')
                            .order_by(PersonalAgentConversation.id.asc()).first())
            body = f'⏰ 提醒：{reminder.content}'
            chat._append_message(profile, conv_row, role='assistant',
                                 content=body, status='done',
                                 metadata={'reminder_id': reminder.id,
                                           'reminder_fired': True})
            reminder.status = 'fired'
            reminder.fired_at = now
            if reminder.repeat == 'daily':
                reminder.fire_at = reminder.fire_at + _td(days=1)
                reminder.status = 'pending'
            from api.notification_service import (
                is_in_app_notification_enabled,
                push_in_app_notifications,
            )
            notification_row = None
            if is_in_app_notification_enabled(reminder.user_id, 'personal_agent_reminder'):
                dedup_key = f'pa-reminder-{reminder.id}-{int(now.timestamp())}'
                notification_row = UserNotification.query.filter_by(dedup_key=dedup_key).first()
                if notification_row is None:
                    notification_row = UserNotification(
                        user_id=reminder.user_id,
                        event_id=dedup_key,
                        event_type='personal_agent_reminder',
                        category='agent',
                        title='个人助理提醒',
                        body=reminder.content,
                        level='info',
                        resource_type='personal_agent',
                        resource_id=reminder.id,
                        dedup_key=dedup_key,
                        extra_payload={'reminder_id': reminder.id},
                    )
                    db.session.add(notification_row)
            db.session.commit()
            if notification_row is not None:
                push_in_app_notifications([notification_row])
            fired += 1
            try:
                chat_host._notify_sse(owner, _ReminderReply(conv_row, body))
            except Exception:  # noqa: BLE001 — SSE 失败不影响落库
                pass
        except Exception:  # noqa: BLE001 — 单条失败不影响其他
            db.session.rollback()
            log.warning('personal_agent.reminder.fire_failed', exc_info=True)
    return fired


class _ReminderReply:
    """给 ``_notify_sse`` 用的最小形状（它只读 conversation.id 与消息字段）。"""

    def __init__(self, conversation_row, content):
        from types import SimpleNamespace
        self.conversation = SimpleNamespace(id=conversation_row.id)
        self.assistant_message = SimpleNamespace(
            id=0, role='assistant', status='done', content=content)


def run_once(limit: int = 50) -> int:
    """跑一轮推送：先发到点提醒，再跑收件箱 digest。可在测试里直接调用。"""
    from models import db, PersonalAgentProfile, User
    from api import personal_agent_chat_host as chat_host

    try:
        fire_due_reminders()
    except Exception:  # noqa: BLE001 — 提醒失败不影响 digest
        log.warning('personal_agent.reminder.batch_failed', exc_info=True)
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
