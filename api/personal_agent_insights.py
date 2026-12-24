"""个人代理的「工作量与效果」统计。

一个助手值不值得用，取决于两件事：它**干了多少活**、**坏在哪**。这两件事
散落在三张表里（会话 / 消息 / 请求日志），不聚合就永远看不出来：

- ``personal_agent_conversations``：多少条线程、什么类型；
- ``personal_agent_chat_messages``：多少轮、失败率、tool_calls 分布、
  累计 tokens；
- ``ai_request_logs``：平台侧真实计量（含失败与延迟）；
- ``personal_agent_reminders``：主动能力是否真的在被使用。

只读、按用户隔离，绝不返回密钥或正文原文（只给字符串长度与错误短句）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from models import (
    AIRequestLog, PersonalAgentChatMessage, PersonalAgentConversation,
    PersonalAgentReminder, db,
)


_DEFAULT_WINDOW_DAYS = 30
_MAX_WINDOW_DAYS = 365
_FAILURE_REASON_LIMIT = 8


def _window_days(raw) -> int:
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_WINDOW_DAYS
    return max(1, min(_MAX_WINDOW_DAYS, days))


def _tool_name(call) -> Optional[str]:
    if not isinstance(call, dict):
        return None
    name = call.get('name') or (call.get('function') or {}).get('name')
    return str(name) if name else None


def _failure_label(payload) -> str:
    """把 metadata 里的错误压成一个可聚合的标签（不含正文）。"""
    if not isinstance(payload, dict):
        return 'unknown'
    code = payload.get('error_code')
    if code:
        return str(code)[:32]
    raw = str(payload.get('error') or '').strip()
    if not raw:
        return 'unknown'
    # 网关/上游报错通常以「code: 说明」开头，取冒号前那段当聚类键
    head = raw.split(':', 1)[0].strip()
    return head[:32] or 'unknown'


def summarize(user_id: int, *, window_days: Any = None,
              now: Optional[datetime] = None) -> Dict[str, Any]:
    """聚合当前用户的个人代理用量与效果。缺表/空库时返回零值而不是抛错。"""
    days = _window_days(window_days)
    now = now or datetime.utcnow()
    since = now - timedelta(days=days)
    uid = int(user_id)

    out: Dict[str, Any] = {
        'window_days': days,
        'since': since.isoformat() + 'Z',
        'conversations': {'total': 0, 'by_kind': {}},
        'messages': {
            'total': 0, 'user': 0, 'assistant': 0,
            'failed': 0, 'failure_rate': 0.0,
            'empty_assistant': 0,
        },
        'tokens': {'in': 0, 'out': 0, 'total': 0},
        'tools': {'calls': 0, 'by_name': {}, 'errors': 0},
        'reminders': {'pending': 0, 'fired': 0, 'cancelled': 0},
        'failure_reasons': [],
        'latency_ms': {'avg': 0.0, 'p95': 0.0},
        'activity': {'last_message_at': None, 'active_days': 0},
    }

    # 会话 ---------------------------------------------------------
    convs = (PersonalAgentConversation.query
             .filter(PersonalAgentConversation.user_id == uid,
                     PersonalAgentConversation.created_at >= since)
             .all())
    out['conversations']['total'] = len(convs)
    for c in convs:
        kind = c.kind or 'chat'
        out['conversations']['by_kind'][kind] = (
            out['conversations']['by_kind'].get(kind, 0) + 1)

    # 消息 ---------------------------------------------------------
    msgs = (PersonalAgentChatMessage.query
            .filter(PersonalAgentChatMessage.user_id == uid,
                    PersonalAgentChatMessage.created_at >= since)
            .all())
    m = out['messages']
    m['total'] = len(msgs)
    by_name = out['tools']['by_name']
    reasons: Dict[str, int] = {}
    active = set()
    last_at: Optional[datetime] = None
    for row in msgs:
        role = row.role or ''
        status = row.status or ''
        if role == 'user':
            m['user'] += 1
        elif role == 'assistant':
            m['assistant'] += 1
            if status == 'failed':
                m['failed'] += 1
                label = _failure_label(row.payload)
                reasons[label] = reasons.get(label, 0) + 1
            elif not (row.content or '').strip():
                m['empty_assistant'] += 1
        if row.tokens_in:
            out['tokens']['in'] += int(row.tokens_in)
        if row.tokens_out:
            out['tokens']['out'] += int(row.tokens_out)
        for call in (row.tool_calls or []):
            name = _tool_name(call)
            if not name:
                continue
            out['tools']['calls'] += 1
            by_name[name] = by_name.get(name, 0) + 1
            if isinstance(call, dict) and (call.get('error')
                                           or call.get('status') == 'error'):
                out['tools']['errors'] += 1
        if row.created_at:
            active.add(row.created_at.date())
            if last_at is None or row.created_at > last_at:
                last_at = row.created_at

    denominator = m['user'] or m['assistant']
    if denominator:
        m['failure_rate'] = round(m['failed'] / denominator, 4)
    out['tokens']['total'] = out['tokens']['in'] + out['tokens']['out']
    out['failure_reasons'] = sorted(
        ({'reason': k, 'count': v} for k, v in reasons.items()),
        key=lambda item: item['count'], reverse=True)[:_FAILURE_REASON_LIMIT]
    out['activity'] = {
        'last_message_at': (last_at.isoformat() + 'Z') if last_at else None,
        'active_days': len(active),
    }

    # 平台侧真实计量（含失败与延迟；成功与否以日志为准） ---------------
    logs = (AIRequestLog.query
            .filter(AIRequestLog.user_id == uid,
                    AIRequestLog.feature == 'personal_agent_chat',
                    AIRequestLog.created_at >= since)
            .all())
    latencies = sorted(int(l.latency_ms) for l in logs
                       if l.latency_ms is not None)
    if latencies:
        out['latency_ms']['avg'] = round(sum(latencies) / len(latencies), 1)
        idx = min(len(latencies) - 1, int(len(latencies) * 0.95))
        out['latency_ms']['p95'] = float(latencies[idx])

    # 提醒 ---------------------------------------------------------
    rows = (PersonalAgentReminder.query
            .filter(PersonalAgentReminder.user_id == uid)
            .all())
    for r in rows:
        status = r.status or 'pending'
        if status in out['reminders']:
            out['reminders'][status] += 1
    return out


__all__ = ['summarize']
