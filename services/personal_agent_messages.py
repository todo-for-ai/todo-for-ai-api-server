"""Personal Agent 私信收件箱服务。

负责 Agent 间消息的持久化、未读状态与收件箱查询。与 Notification
的分工：Notification 是面向人的提醒，本模块维护的是可回溯的对话记录。
"""

from datetime import datetime

from sqlalchemy import or_

from models import (
    Notification,
    PersonalAgentMessage,
    PersonalAgentProfile,
    TaskEvent,
    db,
)
from services.personal_agent_errors import PersonalAgentError

DIRECTIONS = ('incoming', 'outgoing', 'all')


def send_message(from_profile: PersonalAgentProfile, to_profile: PersonalAgentProfile,
                 content, task=None, metadata=None):
    """持久化一条 Agent 间私信，并产生任务事件与提醒。

    返回 (message, payload)。调用方负责 SSE 推送与审计。
    """
    content = (content or '').strip()
    if not content:
        raise PersonalAgentError('content is required')
    if len(content) > 10000:
        raise PersonalAgentError('content too long (max 10000)')

    payload = {
        'content': content,
        'from_user_id': from_profile.user_id,
        'from_agent': {
            'id': from_profile.agent_id,
            'name': from_profile.agent.name if from_profile.agent else from_profile.display_name,
        },
        'to_user_id': to_profile.user_id,
        'to_agent': {
            'id': to_profile.agent_id,
            'name': to_profile.agent.name if to_profile.agent else to_profile.display_name,
        },
        'task_id': task.id if task is not None else None,
        'metadata': metadata or {},
    }

    row = PersonalAgentMessage(
        from_user_id=from_profile.user_id,
        from_agent_id=from_profile.agent_id,
        to_user_id=to_profile.user_id,
        to_agent_id=to_profile.agent_id,
        task_id=task.id if task is not None else None,
        content=content,
        payload=payload,
        created_by=f'user:{from_profile.user_id}',
    )
    db.session.add(row)
    db.session.flush()
    payload['message_id'] = row.id

    if task is not None:
        db.session.add(TaskEvent.record(
            task.id, 'personal_agent.message', actor_type='agent',
            actor_agent_id=from_profile.agent_id, payload=payload,
        ))

    db.session.add(Notification(
        user_id=to_profile.user_id,
        event_type='personal_agent.message',
        task_id=task.id if task is not None else None,
        agent_id=to_profile.agent_id,
        payload=payload,
    ))
    db.session.commit()
    return row, payload


def _message_query(user, direction, peer_user_id=None, task_id=None,
                   unread_only=False):
    if direction not in DIRECTIONS:
        raise PersonalAgentError(f'unknown direction: {direction}')
    query = PersonalAgentMessage.query
    if direction == 'outgoing':
        query = query.filter(PersonalAgentMessage.from_user_id == user.id)
    elif direction == 'incoming':
        query = query.filter(PersonalAgentMessage.to_user_id == user.id)
    else:
        query = query.filter(or_(
            PersonalAgentMessage.from_user_id == user.id,
            PersonalAgentMessage.to_user_id == user.id,
        ))

    if peer_user_id is not None:
        try:
            peer_user_id = int(peer_user_id)
        except (TypeError, ValueError):
            raise PersonalAgentError('peer_user_id must be an integer')
        if direction == 'outgoing':
            query = query.filter(PersonalAgentMessage.to_user_id == peer_user_id)
        elif direction == 'incoming':
            query = query.filter(PersonalAgentMessage.from_user_id == peer_user_id)
        else:
            query = query.filter(or_(
                (PersonalAgentMessage.from_user_id == user.id)
                & (PersonalAgentMessage.to_user_id == peer_user_id),
                (PersonalAgentMessage.from_user_id == peer_user_id)
                & (PersonalAgentMessage.to_user_id == user.id),
            ))

    if task_id is not None:
        try:
            task_id = int(task_id)
        except (TypeError, ValueError):
            raise PersonalAgentError('task_id must be an integer')
        query = query.filter(PersonalAgentMessage.task_id == task_id)

    if unread_only:
        query = query.filter(
            PersonalAgentMessage.to_user_id == user.id,
            PersonalAgentMessage.read_at.is_(None),
        )
    return query


def unread_message_count(user_id) -> int:
    return PersonalAgentMessage.query.filter(
        PersonalAgentMessage.to_user_id == user_id,
        PersonalAgentMessage.read_at.is_(None),
    ).count()


def list_messages(user, direction='incoming', peer_user_id=None, task_id=None,
                  unread_only=False, page=1, per_page=20):
    query = _message_query(user, direction, peer_user_id, task_id, unread_only)
    page = max(1, int(page or 1))
    per_page = max(1, min(int(per_page or 20), 100))
    total = query.count()
    rows = query.order_by(PersonalAgentMessage.created_at.desc(),
                          PersonalAgentMessage.id.desc()) \
        .offset((page - 1) * per_page).limit(per_page).all()
    return {
        'items': [row.to_dict(viewer_user_id=user.id) for row in rows],
        'pagination': {
            'page': page,
            'per_page': per_page,
            'total': total,
            'has_prev': page > 1,
            'has_next': page * per_page < total,
        },
        'unread_count': unread_message_count(user.id),
    }


def mark_message_read(user, message_id) -> PersonalAgentMessage | None:
    """把一条发给当前用户的消息标记为已读；非收件人/不存在返回 None。"""
    try:
        message_id = int(message_id)
    except (TypeError, ValueError):
        raise PersonalAgentError('message_id must be an integer')
    row = db.session.get(PersonalAgentMessage, message_id)
    if row is None or int(row.to_user_id) != int(user.id):
        return None
    if row.read_at is None:
        row.read_at = datetime.utcnow()
        db.session.commit()
    return row


def mark_messages_read(user, message_ids=None, peer_user_id=None,
                       mark_all=False) -> int:
    """批量标记已读（仅当前用户的收件箱）。返回受影响条数。"""
    if not mark_all and not message_ids and peer_user_id is None:
        raise PersonalAgentError('message_ids, peer_user_id or all is required')

    query = PersonalAgentMessage.query.filter(
        PersonalAgentMessage.to_user_id == user.id,
        PersonalAgentMessage.read_at.is_(None),
    )
    if message_ids:
        if not isinstance(message_ids, (list, tuple)):
            raise PersonalAgentError('message_ids must be an array')
        try:
            ids = [int(mid) for mid in message_ids]
        except (TypeError, ValueError):
            raise PersonalAgentError('message_ids must contain integers')
        query = query.filter(PersonalAgentMessage.id.in_(ids))
    if peer_user_id is not None:
        try:
            peer_user_id = int(peer_user_id)
        except (TypeError, ValueError):
            raise PersonalAgentError('peer_user_id must be an integer')
        query = query.filter(PersonalAgentMessage.from_user_id == peer_user_id)

    count = query.count()
    if count:
        query.update({PersonalAgentMessage.read_at: datetime.utcnow()},
                     synchronize_session=False)
        db.session.commit()
    return count
