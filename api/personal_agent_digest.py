"""Personal Agent 主动推送调度器。

像 Grok / Meta AI 那样「没事也会来找你」——但没有后台循环就永远是被动问答。
本模块在 Flask 进程内起一个**轻量线程**：

- 每 ``tick`` 秒扫一遍个人代理，按**每个用户自己的推送设置**决定该不该推；
- 到点了就跑一次 ``digest``（收件箱要点 → 助手消息）；
- ``digest`` 自带同摘要去重，没新情况不推（多 worker 同时跑也不会重复落库）；
- 单进程部署时线程幂等：``start()`` 重复调用只起一个线程。

推送设置落在 ``PersonalAgentProfile.settings``（``PUT /agents/personal`` 的
``settings`` 字段）：

.. code-block:: json

    {"push": {"enabled": true, "interval_minutes": 30}}

缺省即开启、间隔 30 分钟；``enabled=false`` 关掉该用户的主动推送。

环境变量（运维兜底，不取代用户设置）：

- ``PERSONAL_AGENT_DIGEST_ENABLED=0``：全局急停，任何设置都不推；
- ``PERSONAL_AGENT_DIGEST_INTERVAL``（秒，>0）：用户没显式设间隔时的默认值；
  设成 <=0 等价于全局关闭（兼容旧部署口径）；
- ``PERSONAL_AGENT_DIGEST_LIMIT``（单轮最多处理多少用户，默认 50）；
- ``PERSONAL_AGENT_DIGEST_TICK``（秒，默认 60）：线程扫描周期。
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

_state = {
    'started': False,
    'thread': None,
    'stop': None,
    # 最近一次真正推送 / 最近一次巡检的时间：user_id -> datetime
    # last_check_at 用于让「每 tick 扫一遍」退化成「按用户的间隔轮询」，
    # 免得上百个用户每分钟都跑一遍收件箱查询。
    'last_push_at': {},
    'last_check_at': {},
}

DEFAULT_PUSH_ENABLED = True
DEFAULT_INTERVAL_MINUTES = 30
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 24 * 60
DEFAULT_TICK_SECONDS = 60
DEFAULT_LIMIT = 50


def _truthy(raw, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    text = str(raw).strip().lower()
    if text in ('0', 'false', 'no', 'off', 'disabled'):
        return False
    if text in ('1', 'true', 'yes', 'on', 'enabled'):
        return True
    return default


def _env_float(name, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def default_interval_minutes() -> float:
    """用户没显式设间隔时的默认值（分钟）：优先 env 秒级配置，再回落到 30 分钟。"""
    seconds = _env_float('PERSONAL_AGENT_DIGEST_INTERVAL', 0)
    if seconds > 0:
        return max(seconds / 60.0, 0.1)
    return float(DEFAULT_INTERVAL_MINUTES)


def push_settings(profile) -> dict:
    """解析 profile 的推送配置（缺省即开启）。

    直接复用 ``PersonalAgentProfile.push_settings()``，保证 API 展示、
    调度线程、写入校验三处口径一致；只在这里补「env 未设时」的默认间隔。
    """
    getter = getattr(profile, 'push_settings', None)
    if callable(getter):
        settings = dict(getter())
        if isinstance(getattr(profile, 'settings', None), dict):
            block = profile.settings.get('push')
            if isinstance(block, dict) and block.get('interval_minutes'):
                return settings
        if _env_float('PERSONAL_AGENT_DIGEST_INTERVAL', 0) > 0:
            settings['interval_minutes'] = min(
                max(default_interval_minutes(), MIN_INTERVAL_MINUTES),
                MAX_INTERVAL_MINUTES)
        return settings
    # 兜底：模型没装 push_settings 时按 settings 里读
    raw = getattr(profile, 'settings', None) or {}
    block = raw.get('push') if isinstance(raw, dict) else None
    if not isinstance(block, dict):
        block = {}
    enabled = _truthy(block.get('enabled'), DEFAULT_PUSH_ENABLED)
    try:
        minutes = float(block.get('interval_minutes') or default_interval_minutes())
    except (TypeError, ValueError):
        minutes = default_interval_minutes()
    minutes = min(max(minutes, MIN_INTERVAL_MINUTES), MAX_INTERVAL_MINUTES)
    return {'enabled': enabled, 'interval_minutes': minutes}


def normalize_push_settings(settings) -> tuple:
    """校验并归一化 PUT 进来的 ``settings``：返回 (settings, error_message)。

    ``settings`` 必须是对象；``push.enabled`` 必须是布尔；``push.interval_minutes``
    必须是 1..1440 的数字。其余键原样保留（契约层允许自由扩展）。
    """
    if settings is None:
        return None, None
    if not isinstance(settings, dict):
        return None, 'settings must be an object'
    cleaned = dict(settings)
    push = cleaned.get('push')
    if push is not None:
        if not isinstance(push, dict):
            return None, 'settings.push must be an object'
        push = dict(push)
        if 'enabled' in push and not isinstance(push.get('enabled'), bool):
            return None, 'settings.push.enabled must be a boolean'
        if 'interval_minutes' in push and push.get('interval_minutes') is not None:
            raw = push.get('interval_minutes')
            if isinstance(raw, bool):
                return None, 'settings.push.interval_minutes must be a number'
            try:
                minutes = float(raw)
            except (TypeError, ValueError):
                return None, 'settings.push.interval_minutes must be a number'
            if not (MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES):
                return None, ('settings.push.interval_minutes must be between '
                              f'{MIN_INTERVAL_MINUTES} and {MAX_INTERVAL_MINUTES}')
            push['interval_minutes'] = int(minutes) if minutes == int(minutes) else minutes
        if push:
            cleaned['push'] = push
        else:
            cleaned.pop('push', None)
    return cleaned, None


def _env_enabled() -> bool:
    """运维急停：PERSONAL_AGENT_DIGEST_ENABLED=0 或旧口径 INTERVAL<=0。"""
    if not _truthy(os.environ.get('PERSONAL_AGENT_DIGEST_ENABLED'), True):
        return False
    raw = os.environ.get('PERSONAL_AGENT_DIGEST_INTERVAL')
    if raw is not None:
        try:
            if float(raw) <= 0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _enabled() -> bool:
    return _env_enabled()


def _is_due(profile, now: datetime, settings=None) -> bool:
    """该用户是否到了下一次推送时间（``settings`` 已解析时直接传入）。"""
    settings = settings or push_settings(profile)
    if not settings['enabled']:
        return False
    last = (_state['last_check_at'].get(int(profile.user_id))
            or _state['last_push_at'].get(int(profile.user_id))
            or last_digest_at(profile))
    if last is None:
        return True
    return now - last >= timedelta(minutes=settings['interval_minutes'])


def last_digest_at(profile):
    """该用户最近一次 digest 助手消息的落库时间（进程重启后仍能接上节奏）。

    只看用户在唯一一条 ``kind=digest`` 线程里的消息：用户自己在别的会话里
    说话不该被误当成「刚推送过」。
    """
    try:
        from models import PersonalAgentChatMessage, PersonalAgentConversation
        conv_ids = [row.id for row in (PersonalAgentConversation.query
                                       .filter(PersonalAgentConversation.user_id
                                               == int(profile.user_id),
                                               PersonalAgentConversation.kind == 'digest')
                                       .all())]
        if not conv_ids:
            return None
        rows = (PersonalAgentChatMessage.query
                .filter(PersonalAgentChatMessage.conversation_id.in_(conv_ids),
                        PersonalAgentChatMessage.role == 'assistant')
                .filter(PersonalAgentChatMessage.payload.isnot(None))
                .order_by(PersonalAgentChatMessage.id.desc())
                .limit(20).all())
        for item in rows:
            if isinstance(item.payload, dict) and item.payload.get('digest_signature'):
                return item.created_at
    except Exception:  # noqa: BLE001 — 读历史失败就当没推过
        log.debug('personal_agent.digest.last_push_lookup_failed', exc_info=True)
    return None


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


def run_once(limit: int = DEFAULT_LIMIT, *, now=None, respect_interval: bool = True,
             only_user_ids=None) -> int:
    """跑一轮推送：先发到点提醒，再对到点的用户跑 digest。可在测试里直接调用。

    ``respect_interval=False`` 时忽略「距上次推送是否够久」，只按用户的
    ``push.enabled`` 把关（手动触发/测试用）。
    ``only_user_ids`` 限定只处理这几个用户（运维定向补推/测试隔离用）。
    """
    from models import db, PersonalAgentProfile, User
    from api import personal_agent_chat_host as chat_host

    try:
        fire_due_reminders()
    except Exception:  # noqa: BLE001 — 提醒失败不影响 digest
        log.warning('personal_agent.reminder.batch_failed', exc_info=True)
    pushed = 0
    current = now or datetime.utcnow()
    query = (PersonalAgentProfile.query
             .filter(PersonalAgentProfile.is_enabled.is_(True)))
    if only_user_ids is not None:
        wanted = [int(uid) for uid in only_user_ids]
        if not wanted:
            return 0
        query = query.filter(PersonalAgentProfile.user_id.in_(wanted))
    profiles = (query.order_by(PersonalAgentProfile.id.asc())
                .limit(max(1, int(limit)))
                .all())
    for profile in profiles:
        try:
            settings = push_settings(profile)
            if not settings['enabled']:
                continue
            if respect_interval and not _is_due(profile, current, settings):
                continue
            owner = db.session.get(User, profile.user_id)
            if owner is None or not getattr(owner, 'is_active', lambda: True)():
                continue
            reply = chat_host.service_for(owner).run_digest(owner)
            _state['last_check_at'][int(profile.user_id)] = current
            if reply is not None:
                pushed += 1
                _state['last_push_at'][int(profile.user_id)] = current
        except Exception:  # noqa: BLE001 — 单个用户失败不影响其他人
            db.session.rollback()
            log.warning('personal_agent.digest.user_failed', exc_info=True)
    return pushed


def last_push_at(profile):
    """该用户最近一次推送时间：优先进程内记录，重启后回落到库里最后一次 digest。"""
    stamp = _state['last_push_at'].get(int(profile.user_id))
    if stamp is not None:
        return stamp
    return last_digest_at(profile)


def _loop(stop: threading.Event, tick: float, limit: int) -> None:
    from app import app  # 延迟导入：调用方已创建 app
    while not stop.is_set():
        try:
            with app.app_context():
                run_once(limit)
        except Exception:  # noqa: BLE001
            log.warning('personal_agent.digest.loop_failed', exc_info=True)
        stop.wait(tick)


def _tick_seconds() -> float:
    return max(_env_float('PERSONAL_AGENT_DIGEST_TICK', DEFAULT_TICK_SECONDS), 1)


def start(app=None) -> bool:
    """启动后台线程（幂等，默认开启）。返回是否真的启动了。"""
    if _state['started'] or not _enabled():
        return False
    limit = int(_env_float('PERSONAL_AGENT_DIGEST_LIMIT', DEFAULT_LIMIT))
    tick = _tick_seconds()
    stop = threading.Event()
    thread = threading.Thread(target=_loop, args=(stop, tick, limit),
                              name='personal-agent-digest', daemon=True)
    _state.update(started=True, thread=thread, stop=stop)
    thread.start()
    log.info('personal_agent.digest.started tick=%s limit=%s default_interval_minutes=%s',
             tick, limit, default_interval_minutes())
    return True


def stop() -> None:
    if _state['stop'] is not None:
        _state['stop'].set()
    _state.update(started=False, thread=None, stop=None)


def is_running() -> bool:
    return bool(_state['started'])


__all__ = [
    'DEFAULT_INTERVAL_MINUTES',
    'DEFAULT_PUSH_ENABLED',
    'default_interval_minutes',
    'fire_due_reminders',
    'is_running',
    'last_digest_at',
    'last_push_at',
    'normalize_push_settings',
    'push_settings',
    'run_once',
    'start',
    'stop',
]
