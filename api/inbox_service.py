"""
统一站内信服务

业务规则集中在这里，路由层只负责鉴权与 HTTP 形状：

- 四类通信主体：真实用户 ↔ 真实用户、真实用户 ↔ Agent、Agent ↔ Agent、
  Agent ↔ 真实用户；
- 通信资格：共享工作区/项目/所有者关系；
- 边界校验：目标存在与启用状态、禁止自发自收、正文长度与类型、INT 字段、
  metadata 大小与可序列化、幂等 client_message_id、任务可访问性；
- 读取语义：发送方与接收方各自可见；只有接收方可标记已读/未读/归档；
  归档仅影响接收方视图，不影响发送方的发出记录；
- 与站内通知中心打通：真实用户收到站内信生成 UserNotification
  （event_type=inbox.message，受 notification_preferences 控制），并推送
  WebSocket notification + inbox.message 与 SSE inbox.message；
  Agent 收件人则通过其所有者房间推送 inbox.message，Agent 运行时通过
  轮询接口读取。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import quote

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError

from models import (
    Agent,
    AgentStatus,
    CrossProjectAgent,
    InboxMessage,
    Organization,
    OrganizationMember,
    OrganizationMemberStatus,
    PersonalAgentProfile,
    Project,
    ProjectMember,
    ProjectMemberStatus,
    Task,
    TaskAssignment,
    User,
    UserNotification,
    UserStatus,
    db,
)
from api.notification_service import is_in_app_notification_enabled
from services.project_access import (
    accessible_user_agents,
    accessible_user_project_ids,
    agent_can_access_project,
    user_can_use_agent_in_shared_project,
)


ACTOR_USER = 'user'
ACTOR_AGENT = 'agent'
DIRECTIONS = ('all', 'incoming', 'outgoing')

MAX_CONTENT_LENGTH = 10000
MAX_METADATA_BYTES = 8192
MAX_CLIENT_MESSAGE_ID_LENGTH = 128
MAX_BULK_MESSAGE_IDS = 500
MAX_SEARCH_LENGTH = 100
MAX_PEERS_LIMIT = 100

SEND_ALLOWED_FIELDS = {
    'content', 'to_user_id', 'to_agent_id', 'task_id', 'metadata',
    'client_message_id',
}
BULK_READ_ALLOWED_FIELDS = {
    'message_ids', 'peer_user_id', 'peer_agent_id', 'thread_key', 'all',
}

THREAD_KEY_RE = re.compile(r'^(?:u|a):\d+\|(?:u|a):\d+$')

_AGENT_TERMINAL_ASSIGNMENT_STATES = {'done', 'failed', 'cancelled', 'expired'}


class InboxError(Exception):
    """站内信业务错误，携带 HTTP 状态码。"""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.message = str(message)
        self.code = int(code)


@dataclass(frozen=True)
class Actor:
    type: str
    id: int

    @property
    def key(self) -> str:
        prefix = 'u' if self.type == ACTOR_USER else 'a'
        return f'{prefix}:{self.id}'

    @property
    def column(self) -> str:
        return 'user_id' if self.type == ACTOR_USER else 'agent_id'


def user_actor(user: User) -> Actor:
    return Actor(ACTOR_USER, int(user.id))


def agent_actor(agent: Agent) -> Actor:
    return Actor(ACTOR_AGENT, int(agent.id))


def make_thread_key(a: Actor, b: Actor) -> str:
    keys = sorted([a.key, b.key])
    return f'{keys[0]}|{keys[1]}'


# ───────────────────────── 基础解析与校验 ─────────────────────────


def _load_user(user_id: int) -> Optional[User]:
    return db.session.get(User, int(user_id)) if user_id else None


def _load_agent(agent_id: int) -> Optional[Agent]:
    return db.session.get(Agent, int(agent_id)) if agent_id else None


def _user_display_name(user: Optional[User]) -> str:
    if user is None:
        return 'Unknown user'
    return (
        user.full_name or user.nickname or user.name or user.username
        or f'User {user.id}'
    )


def _agent_display_name(agent: Optional[Agent]) -> str:
    if agent is None:
        return 'Unknown agent'
    return agent.display_name or agent.name or f'Agent {agent.id}'


def _agent_owner_user_id(agent: Agent) -> Optional[int]:
    return agent.owner_id or agent.creator_user_id


def _agent_profile(agent_id: int) -> Optional[PersonalAgentProfile]:
    return PersonalAgentProfile.query.filter_by(agent_id=agent_id).first()


def actor_summary(actor_type: str, actor_id: int) -> Dict[str, Any]:
    if actor_type == ACTOR_USER:
        user = _load_user(actor_id)
        if not user:
            return {
                'type': ACTOR_USER, 'id': int(actor_id),
                'key': f'u:{actor_id}', 'name': 'Unknown user',
                'display_name': 'Unknown user',
            }
        name = _user_display_name(user)
        return {
            'type': ACTOR_USER,
            'id': int(user.id),
            'key': f'u:{user.id}',
            'name': name,
            'display_name': name,
            'username': user.username,
            'nickname': user.nickname,
            'full_name': user.full_name,
            'avatar_url': user.avatar_url,
        }

    agent = _load_agent(actor_id)
    if not agent:
        return {
            'type': ACTOR_AGENT, 'id': int(actor_id),
            'key': f'a:{actor_id}', 'name': 'Unknown agent',
            'display_name': 'Unknown agent',
        }
    profile = _agent_profile(agent.id)
    return {
        'type': ACTOR_AGENT,
        'id': int(agent.id),
        'key': f'a:{agent.id}',
        'name': agent.name,
        'display_name': _agent_display_name(agent),
        'avatar_url': agent.avatar_url,
        'kind': agent.kind.value if agent.kind else None,
        'status': agent.status.value if agent.status else None,
        'owner_id': _agent_owner_user_id(agent),
        'workspace_id': agent.workspace_id,
        'description': agent.description,
        'is_personal_agent': bool(profile),
        'is_enabled': bool(profile.is_enabled) if profile else True,
    }


def actor_summary_for_actor(actor: Actor) -> Dict[str, Any]:
    return actor_summary(actor.type, actor.id)


def _resolve_recipient_actor(to_user_id: Optional[int],
                             to_agent_id: Optional[int]) -> Actor:
    if to_user_id is not None:
        user = _load_user(to_user_id)
        if not user:
            raise InboxError('Recipient user not found', 404)
        return user_actor(user)
    if to_agent_id is not None:
        agent = _load_agent(to_agent_id)
        if not agent:
            raise InboxError('Recipient agent not found', 404)
        return agent_actor(agent)
    raise InboxError('to_user_id or to_agent_id is required', 400)


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InboxError(f'{name} must be a positive integer', 400)
    if value <= 0:
        raise InboxError(f'{name} must be a positive integer', 400)
    return int(value)


def _validate_thread_key(thread_key: Any) -> str:
    if not isinstance(thread_key, str):
        raise InboxError('thread_key must be a string', 400)
    value = thread_key.strip()
    if not value or len(value) > 80 or not THREAD_KEY_RE.match(value):
        raise InboxError('Invalid thread_key', 400)
    return value


def validate_send_payload(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise InboxError('Request body must be a JSON object', 400)

    unknown = sorted(set(payload) - SEND_ALLOWED_FIELDS)
    if unknown:
        raise InboxError(f"Unknown fields: {', '.join(unknown)}", 400)

    raw_content = payload.get('content')
    if not isinstance(raw_content, str):
        raise InboxError('content is required and must be a string', 400)
    content = raw_content.strip()
    if not content:
        raise InboxError('content is required', 400)
    if len(content) > MAX_CONTENT_LENGTH:
        raise InboxError(f'content too long (max {MAX_CONTENT_LENGTH})', 400)

    raw_to_user = payload.get('to_user_id')
    raw_to_agent = payload.get('to_agent_id')
    has_user = raw_to_user is not None
    has_agent = raw_to_agent is not None
    if has_user and has_agent:
        raise InboxError('Provide only one of to_user_id or to_agent_id', 400)
    if not has_user and not has_agent:
        raise InboxError('to_user_id or to_agent_id is required', 400)
    to_user_id = _require_positive_int('to_user_id', raw_to_user) if has_user else None
    to_agent_id = _require_positive_int('to_agent_id', raw_to_agent) if has_agent else None

    raw_task = payload.get('task_id')
    task_id = (
        _require_positive_int('task_id', raw_task)
        if raw_task is not None else None
    )

    raw_metadata = payload.get('metadata')
    if raw_metadata is None:
        metadata: Dict[str, Any] = {}
    elif not isinstance(raw_metadata, dict):
        raise InboxError('metadata must be an object', 400)
    else:
        metadata = raw_metadata
    try:
        encoded_metadata = json.dumps(
            metadata, ensure_ascii=False, separators=(',', ':'), allow_nan=False,
        )
    except (TypeError, ValueError):
        raise InboxError('metadata must be JSON serializable', 400)
    if len(encoded_metadata.encode('utf-8')) > MAX_METADATA_BYTES:
        raise InboxError(
            f'metadata too large (max {MAX_METADATA_BYTES} bytes)', 400,
        )

    raw_client_id = payload.get('client_message_id')
    client_message_id = None
    if raw_client_id is not None:
        if not isinstance(raw_client_id, str):
            raise InboxError('client_message_id must be a string', 400)
        candidate = raw_client_id.strip()
        if not candidate:
            raise InboxError('client_message_id must be a non-empty string', 400)
        if len(candidate) > MAX_CLIENT_MESSAGE_ID_LENGTH:
            raise InboxError(
                f'client_message_id too long (max {MAX_CLIENT_MESSAGE_ID_LENGTH})',
                400,
            )
        client_message_id = candidate

    return {
        'content': content,
        'to_user_id': to_user_id,
        'to_agent_id': to_agent_id,
        'task_id': task_id,
        'metadata': metadata,
        'client_message_id': client_message_id,
    }


def _parse_positive_query_int(value: Optional[str], name: str) -> Optional[int]:
    if value is None or value == '':
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise InboxError(f'{name} must be a positive integer', 400)
    if number <= 0:
        raise InboxError(f'{name} must be a positive integer', 400)
    return number


def parse_pagination(args) -> Tuple[int, int]:
    page = _parse_positive_query_int(args.get('page'), 'page') or 1
    per_page = _parse_positive_query_int(args.get('per_page'), 'per_page') or 20
    return page, min(per_page, 100)


# ───────────────────────── 关系与权限 ─────────────────────────


def _user_org_ids(user: User) -> Set[int]:
    owned = db.session.query(Organization.id).filter(
        Organization.owner_id == user.id,
    ).all()
    member = db.session.query(OrganizationMember.organization_id).filter(
        OrganizationMember.user_id == user.id,
        OrganizationMember.status == OrganizationMemberStatus.ACTIVE,
    ).all()
    return {int(row[0]) for row in owned} | {int(row[0]) for row in member}


def _user_project_ids(user: User) -> Set[int]:
    owned = db.session.query(Project.id).filter(
        Project.owner_id == user.id,
    ).all()
    member = db.session.query(ProjectMember.project_id).filter(
        ProjectMember.user_id == user.id,
        ProjectMember.status == ProjectMemberStatus.ACTIVE,
    ).all()
    return {int(row[0]) for row in owned} | {int(row[0]) for row in member}


def _users_share_context(user_a: User, user_b: User) -> bool:
    if _user_org_ids(user_a) & _user_org_ids(user_b):
        return True
    if _user_project_ids(user_a) & _user_project_ids(user_b):
        return True
    return False


def _user_owns_agent(user: User, agent: Agent) -> bool:
    return (
        agent.owner_id == user.id
        or agent.creator_user_id == user.id
    )


def _user_can_access_agent_workspace(user: User, agent: Agent) -> bool:
    if not agent.workspace_id:
        return False
    organization = db.session.get(Organization, agent.workspace_id)
    if not organization:
        return False
    return bool(user.can_access_organization(organization))


def _agents_share_owner(agent_a: Agent, agent_b: Agent) -> bool:
    owners_a = {v for v in (agent_a.owner_id, agent_a.creator_user_id) if v}
    owners_b = {v for v in (agent_b.owner_id, agent_b.creator_user_id) if v}
    return bool(owners_a & owners_b)


def _assert_actor_usable(actor: Actor, prefix: str) -> None:
    if actor.type == ACTOR_USER:
        user = _load_user(actor.id)
        if not user:
            raise InboxError(f'{prefix} user not found', 404)
        if not user.is_active():
            raise InboxError(f'{prefix} user is inactive', 403)
        return

    agent = _load_agent(actor.id)
    if not agent:
        raise InboxError(f'{prefix} agent not found', 404)
    if agent.status != AgentStatus.ACTIVE:
        raise InboxError(f'{prefix} agent is inactive', 403)
    profile = _agent_profile(agent.id)
    if profile and not profile.is_enabled:
        raise InboxError(f'{prefix} agent is disabled', 403)


def _assert_can_communicate(sender: Actor, recipient: Actor) -> None:
    if sender.key == recipient.key:
        raise InboxError('Cannot send a message to yourself', 400)

    _assert_actor_usable(sender, 'Sender')
    _assert_actor_usable(recipient, 'Recipient')

    if sender.type == ACTOR_USER and recipient.type == ACTOR_USER:
        sender_user = _load_user(sender.id)
        recipient_user = _load_user(recipient.id)
        if not _users_share_context(sender_user, recipient_user):
            raise InboxError('Users do not share a workspace or project', 403)
        return

    if sender.type == ACTOR_USER and recipient.type == ACTOR_AGENT:
        user = _load_user(sender.id)
        agent = _load_agent(recipient.id)
        if (_user_owns_agent(user, agent)
                or _user_can_access_agent_workspace(user, agent)
                or user_can_use_agent_in_shared_project(user, agent)):
            return
        raise InboxError('User and agent do not share a workspace', 403)

    if sender.type == ACTOR_AGENT and recipient.type == ACTOR_USER:
        agent = _load_agent(sender.id)
        user = _load_user(recipient.id)
        if (_user_owns_agent(user, agent)
                or _user_can_access_agent_workspace(user, agent)
                or user_can_use_agent_in_shared_project(user, agent)):
            return
        raise InboxError('User and agent do not share a workspace', 403)

    sender_agent = _load_agent(sender.id)
    recipient_agent = _load_agent(recipient.id)
    if _agents_share_owner(sender_agent, recipient_agent):
        return
    if (sender_agent.workspace_id
            and sender_agent.workspace_id == recipient_agent.workspace_id):
        return
    sender_projects = accessible_user_project_ids(
        db.session.get(User, sender_agent.owner_id or sender_agent.creator_user_id)
    )
    for pid in sender_projects:
        project = db.session.get(Project, pid)
        if (project is not None
                and agent_can_access_project(sender_agent, project)
                and agent_can_access_project(recipient_agent, project)):
            return
    raise InboxError('Agents do not share a workspace or owner', 403)


def _user_can_access_task(user: User, task: Task,
                          project: Optional[Project]) -> bool:
    if project is not None:
        if project.owner_id == user.id:
            return True
        member = ProjectMember.query.filter_by(
            project_id=project.id,
            user_id=user.id,
            status=ProjectMemberStatus.ACTIVE,
        ).first()
        return member is not None
    return task.owner_id == user.id


def can_actor_access_task(actor: Actor, task: Optional[Task]) -> bool:
    if task is None:
        return False
    project = (
        db.session.get(Project, task.project_id)
        if task.project_id else None
    )

    if actor.type == ACTOR_USER:
        user = _load_user(actor.id)
        return bool(user and _user_can_access_task(user, task, project))

    agent = _load_agent(actor.id)
    if not agent:
        return False
    owner_id = _agent_owner_user_id(agent)
    owner = _load_user(owner_id) if owner_id else None
    if owner and _user_can_access_task(owner, task, project):
        return True

    if project is not None:
        allowed_ids: Set[int] = set()
        for value in (agent.allowed_project_ids or []):
            try:
                allowed_ids.add(int(value))
            except (TypeError, ValueError):
                continue
        workspace_ok = (
            not agent.workspace_id
            or project.organization_id == agent.workspace_id
        )
        if int(project.id) in allowed_ids and workspace_ok:
            return True
        cross = CrossProjectAgent.query.filter_by(
            agent_id=agent.id, project_id=project.id, is_active=True,
        ).first()
        if cross:
            return True

    assignments = TaskAssignment.query.filter_by(
        agent_id=agent.id, task_id=task.id,
    ).all()
    for assignment in assignments:
        state = assignment.state
        state_value = (
            state.value if hasattr(state, 'value') else str(state)
        ).lower()
        if state_value not in _AGENT_TERMINAL_ASSIGNMENT_STATES:
            return True
    return False


# ───────────────────────── 序列化 ─────────────────────────


def _task_summary(task: Optional[Task]) -> Optional[Dict[str, Any]]:
    if task is None:
        return None
    status = task.status
    status_value = status.value if hasattr(status, 'value') else status
    return {
        'id': int(task.id),
        'title': task.title,
        'status': status_value,
        'project_id': task.project_id,
    }


def _is_sender_row(row: InboxMessage, actor: Actor) -> bool:
    if actor.type == ACTOR_USER:
        return row.sender_type == ACTOR_USER and row.sender_user_id == actor.id
    return row.sender_type == ACTOR_AGENT and row.sender_agent_id == actor.id


def _is_recipient_row(row: InboxMessage, actor: Actor) -> bool:
    if actor.type == ACTOR_USER:
        return row.recipient_type == ACTOR_USER and row.recipient_user_id == actor.id
    return row.recipient_type == ACTOR_AGENT and row.recipient_agent_id == actor.id


def _is_participant(row: InboxMessage, actor: Actor) -> bool:
    return _is_sender_row(row, actor) or _is_recipient_row(row, actor)


def _row_sender_actor(row: InboxMessage) -> Actor:
    if row.sender_type == ACTOR_USER and row.sender_user_id:
        return Actor(ACTOR_USER, int(row.sender_user_id))
    return Actor(ACTOR_AGENT, int(row.sender_agent_id or 0))


def _row_recipient_actor(row: InboxMessage) -> Actor:
    if row.recipient_type == ACTOR_USER and row.recipient_user_id:
        return Actor(ACTOR_USER, int(row.recipient_user_id))
    return Actor(ACTOR_AGENT, int(row.recipient_agent_id or 0))


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def serialize_message(row: InboxMessage, viewer: Actor) -> Dict[str, Any]:
    is_sender = _is_sender_row(row, viewer)
    is_recipient = _is_recipient_row(row, viewer)
    direction = 'outgoing' if is_sender else 'incoming'

    sender = _row_sender_actor(row)
    recipient = _row_recipient_actor(row)
    task = db.session.get(Task, row.task_id) if row.task_id else None
    task_data = (
        _task_summary(task)
        if task is not None and can_actor_access_task(viewer, task)
        else None
    )

    sender_user_id = row.sender_user_id if row.sender_type == ACTOR_USER else None
    sender_agent_id = row.sender_agent_id if row.sender_type == ACTOR_AGENT else None
    recipient_user_id = (
        row.recipient_user_id if row.recipient_type == ACTOR_USER else None
    )
    recipient_agent_id = (
        row.recipient_agent_id if row.recipient_type == ACTOR_AGENT else None
    )

    return {
        'id': int(row.id),
        'thread_key': row.thread_key,
        'content': row.content,
        'sender_type': row.sender_type,
        'sender_id': sender.id,
        'sender_key': sender.key,
        'sender_user_id': sender_user_id,
        'sender_agent_id': sender_agent_id,
        'sender': actor_summary(sender.type, sender.id),
        'recipient_type': row.recipient_type,
        'recipient_id': recipient.id,
        'recipient_key': recipient.key,
        'recipient_user_id': recipient_user_id,
        'recipient_agent_id': recipient_agent_id,
        'recipient': actor_summary(recipient.type, recipient.id),
        'from_user_id': sender_user_id,
        'from_agent_id': sender_agent_id,
        'to_user_id': recipient_user_id,
        'to_agent_id': recipient_agent_id,
        'direction': direction,
        'is_read': bool(row.recipient_read_at),
        'read_at': _iso(row.recipient_read_at),
        'unread': bool(is_recipient and not row.recipient_read_at),
        'is_archived': bool(is_recipient and row.recipient_archived_at),
        'archived_at': (
            _iso(row.recipient_archived_at) if is_recipient else None
        ),
        'task_id': row.task_id,
        'task': task_data,
        'metadata': row.extra_payload or {},
        'client_message_id': row.client_message_id,
        'created_at': _iso(row.created_at),
        'updated_at': _iso(row.updated_at),
    }


def _pagination(page: int, per_page: int, total: int) -> Dict[str, Any]:
    pages = (total + per_page - 1) // per_page if total > 0 else 1
    has_prev = page > 1
    has_next = page * per_page < total
    return {
        'page': page,
        'per_page': per_page,
        'total': total,
        'pages': pages,
        'has_prev': has_prev,
        'has_next': has_next,
        'prev_num': page - 1 if has_prev else None,
        'next_num': page + 1 if has_next else None,
    }


# ───────────────────────── 可见性过滤 ─────────────────────────


def _actor_side_clauses(actor: Actor) -> Tuple[Any, Any, Any, Any]:
    if actor.type == ACTOR_USER:
        sender_id = InboxMessage.sender_user_id
        recipient_id = InboxMessage.recipient_user_id
    else:
        sender_id = InboxMessage.sender_agent_id
        recipient_id = InboxMessage.recipient_agent_id
    outgoing = and_(
        InboxMessage.sender_type == actor.type,
        sender_id == actor.id,
    )
    incoming = and_(
        InboxMessage.recipient_type == actor.type,
        recipient_id == actor.id,
    )
    return outgoing, incoming, sender_id, recipient_id


def _visible_clause(actor: Actor, include_archived: bool = False):
    outgoing, incoming, _, _ = _actor_side_clauses(actor)
    if not include_archived:
        incoming = and_(incoming, InboxMessage.recipient_archived_at.is_(None))
    return or_(outgoing, incoming)


# ───────────────────────── 写入与通知 ─────────────────────────


def _notification_actor_user_id(sender: Actor) -> Optional[int]:
    if sender.type == ACTOR_USER:
        return sender.id
    agent = _load_agent(sender.id)
    return _agent_owner_user_id(agent) if agent else None


def _build_user_notification(row: InboxMessage, sender: Actor,
                             recipient: Actor,
                             task: Optional[Task]) -> UserNotification:
    sender_name = actor_summary_for_actor(sender).get('display_name') or 'Unknown'
    title = f'来自 {sender_name} 的站内信'
    if len(title) > 255:
        title = title[:252] + '...'
    body = row.content
    if len(body) > 500:
        body = body[:497] + '...'

    project = (
        db.session.get(Project, task.project_id)
        if task is not None and task.project_id else None
    )
    link_url = (
        '/todo-for-ai/pages/inbox'
        f'?peer_type={sender.type}&peer_id={sender.id}'
        f'&thread={quote(row.thread_key, safe="")}'
        f'&message={row.id}'
    )
    return UserNotification(
        user_id=recipient.id,
        event_id=f'inbox:{row.id}',
        event_type='inbox.message',
        category='message',
        title=title,
        body=body,
        level='info',
        link_url=link_url,
        resource_type='inbox_message',
        resource_id=row.id,
        actor_user_id=_notification_actor_user_id(sender),
        project_id=project.id if project else None,
        organization_id=project.organization_id if project else None,
        extra_payload={
            'thread_key': row.thread_key,
            'message_id': int(row.id),
            'sender': actor_summary_for_actor(sender),
            'recipient': actor_summary_for_actor(recipient),
            'task_id': row.task_id,
            'client_message_id': row.client_message_id,
        },
        dedup_key=f'inbox:{row.id}:{recipient.id}',
    )


def _deliver_side_effects(row: InboxMessage, sender: Actor, recipient: Actor,
                          notification: Optional[UserNotification]) -> None:
    """提交后推送：失败只静默降级，不影响已落库消息。"""
    if notification is not None:
        try:
            from api.notification_service import push_in_app_notifications
            push_in_app_notifications([notification])
        except Exception:  # noqa: BLE001
            pass

    target_user_id: Optional[int] = None
    if recipient.type == ACTOR_USER:
        target_user_id = recipient.id
    else:
        agent = _load_agent(recipient.id)
        if agent:
            target_user_id = _agent_owner_user_id(agent)
    if not target_user_id:
        return

    try:
        payload = serialize_message(row, recipient)
    except Exception:  # noqa: BLE001
        payload = {
            'id': int(row.id),
            'thread_key': row.thread_key,
            'content': row.content,
            'task_id': row.task_id,
            'sender': actor_summary_for_actor(sender),
            'recipient': actor_summary_for_actor(recipient),
            'created_at': _iso(row.created_at),
        }

    try:
        from api import user_websocket
        user_websocket.push_to_user(int(target_user_id), 'inbox.message', payload)
    except Exception:  # noqa: BLE001
        pass

    try:
        from api import sse as sse_module
        sse_module.notify_sse(int(target_user_id), 'inbox.message', payload)
    except Exception:  # noqa: BLE001
        pass


def send_message(sender: Actor, payload: Any) -> Tuple[InboxMessage, bool]:
    """发送站内信。返回 (行, 是否幂等重复命中)。"""
    data = validate_send_payload(payload)
    recipient = _resolve_recipient_actor(data['to_user_id'], data['to_agent_id'])
    _assert_can_communicate(sender, recipient)

    task: Optional[Task] = None
    if data['task_id'] is not None:
        task = db.session.get(Task, data['task_id'])
        if task is None or not can_actor_access_task(sender, task):
            raise InboxError('Task not found', 404)

    idempotency_key = None
    if data['client_message_id']:
        idempotency_key = f"{sender.key}:{data['client_message_id']}"
        existing = InboxMessage.query.filter_by(
            idempotency_key=idempotency_key,
        ).first()
        if existing is not None:
            return existing, True

    row = InboxMessage(
        sender_type=sender.type,
        sender_user_id=sender.id if sender.type == ACTOR_USER else None,
        sender_agent_id=sender.id if sender.type == ACTOR_AGENT else None,
        recipient_type=recipient.type,
        recipient_user_id=recipient.id if recipient.type == ACTOR_USER else None,
        recipient_agent_id=recipient.id if recipient.type == ACTOR_AGENT else None,
        thread_key=make_thread_key(sender, recipient),
        content=data['content'],
        task_id=task.id if task is not None else None,
        extra_payload=data['metadata'] or None,
        client_message_id=data['client_message_id'],
        idempotency_key=idempotency_key,
        created_by=sender.key,
    )
    db.session.add(row)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        if idempotency_key:
            existing = InboxMessage.query.filter_by(
                idempotency_key=idempotency_key,
            ).first()
            if existing is not None:
                return existing, True
        raise

    notification = None
    if recipient.type == ACTOR_USER:
        if is_in_app_notification_enabled(recipient.id, 'inbox.message'):
            notification = _build_user_notification(row, sender, recipient, task)
            db.session.add(notification)

    db.session.commit()
    _deliver_side_effects(row, sender, recipient, notification)
    return row, False


# ───────────────────────── 查询与状态变更 ─────────────────────────


def _validate_peer_filters(peer_user_id: Optional[int],
                           peer_agent_id: Optional[int]):
    if peer_user_id is not None and peer_agent_id is not None:
        raise InboxError('Provide only one of peer_user_id or peer_agent_id', 400)
    if peer_user_id is not None:
        peer_user_id = _require_positive_int('peer_user_id', peer_user_id)
    if peer_agent_id is not None:
        peer_agent_id = _require_positive_int('peer_agent_id', peer_agent_id)
    return peer_user_id, peer_agent_id


def _peer_clause(peer_user_id: Optional[int],
                 peer_agent_id: Optional[int]):
    if peer_user_id is not None:
        return or_(
            and_(InboxMessage.sender_type == ACTOR_USER,
                 InboxMessage.sender_user_id == peer_user_id),
            and_(InboxMessage.recipient_type == ACTOR_USER,
                 InboxMessage.recipient_user_id == peer_user_id),
        )
    if peer_agent_id is not None:
        return or_(
            and_(InboxMessage.sender_type == ACTOR_AGENT,
                 InboxMessage.sender_agent_id == peer_agent_id),
            and_(InboxMessage.recipient_type == ACTOR_AGENT,
                 InboxMessage.recipient_agent_id == peer_agent_id),
        )
    return None


def unread_count(actor: Actor) -> int:
    _, _, _, recipient_id = _actor_side_clauses(actor)
    return InboxMessage.query.filter(
        InboxMessage.recipient_type == actor.type,
        recipient_id == actor.id,
        InboxMessage.recipient_read_at.is_(None),
        InboxMessage.recipient_archived_at.is_(None),
    ).count()


def unread_threads(actor: Actor) -> List[Dict[str, Any]]:
    _, _, _, recipient_id = _actor_side_clauses(actor)
    rows = db.session.query(
        InboxMessage.thread_key,
        func.count(InboxMessage.id),
    ).filter(
        InboxMessage.recipient_type == actor.type,
        recipient_id == actor.id,
        InboxMessage.recipient_read_at.is_(None),
        InboxMessage.recipient_archived_at.is_(None),
    ).group_by(InboxMessage.thread_key).order_by(
        func.max(InboxMessage.id).desc(),
    ).all()
    return [
        {'thread_key': key, 'unread_count': int(count or 0)}
        for key, count in rows
    ]


def list_messages(actor: Actor, *, direction: str = 'all',
                  peer_user_id: Optional[int] = None,
                  peer_agent_id: Optional[int] = None,
                  thread_key: Optional[str] = None,
                  task_id: Optional[int] = None,
                  unread_only: bool = False,
                  include_archived: bool = False,
                  q: Optional[str] = None,
                  page: int = 1, per_page: int = 20) -> Dict[str, Any]:
    if direction not in DIRECTIONS:
        raise InboxError(f'unknown direction: {direction}', 400)
    page, per_page = _validate_pagination(page, per_page)
    peer_user_id, peer_agent_id = _validate_peer_filters(
        peer_user_id, peer_agent_id,
    )

    outgoing, incoming, _, recipient_id = _actor_side_clauses(actor)
    if direction == 'outgoing':
        clause = outgoing
    elif direction == 'incoming':
        clause = incoming
        if not include_archived:
            clause = and_(clause, InboxMessage.recipient_archived_at.is_(None))
    else:
        clause = _visible_clause(actor, include_archived=include_archived)

    if unread_only:
        clause = and_(
            clause,
            InboxMessage.recipient_type == actor.type,
            recipient_id == actor.id,
            InboxMessage.recipient_read_at.is_(None),
        )

    peer_clause = _peer_clause(peer_user_id, peer_agent_id)
    if peer_clause is not None:
        clause = and_(clause, peer_clause)

    if thread_key is not None:
        clause = and_(clause, InboxMessage.thread_key ==
                      _validate_thread_key(thread_key))

    if task_id is not None:
        task_id = _require_positive_int('task_id', task_id)
        clause = and_(clause, InboxMessage.task_id == task_id)

    if q is not None:
        if not isinstance(q, str):
            raise InboxError('q must be a string', 400)
        term = q.strip()
        if len(term) > MAX_SEARCH_LENGTH:
            raise InboxError(f'q too long (max {MAX_SEARCH_LENGTH})', 400)
        if term:
            escaped = (
                term.replace('\\', '\\\\')
                .replace('%', '\\%')
                .replace('_', '\\_')
            )
            clause = and_(
                clause,
                InboxMessage.content.ilike(f'%{escaped}%', escape='\\'),
            )

    query = InboxMessage.query.filter(clause).order_by(
        InboxMessage.created_at.desc(), InboxMessage.id.desc(),
    )
    total = query.count()
    items = query.limit(per_page).offset((page - 1) * per_page).all()
    return {
        'items': [serialize_message(row, actor) for row in items],
        'pagination': _pagination(page, per_page, total),
        'unread_count': unread_count(actor),
    }


def _validate_pagination(page: int, per_page: int) -> Tuple[int, int]:
    if isinstance(page, bool) or not isinstance(page, int) or page <= 0:
        raise InboxError('page must be a positive integer', 400)
    if isinstance(per_page, bool) or not isinstance(per_page, int) or per_page <= 0:
        raise InboxError('per_page must be a positive integer', 400)
    return page, min(per_page, 100)


def get_message(actor: Actor, message_id: int) -> Dict[str, Any]:
    row = db.session.get(InboxMessage, int(message_id))
    if row is None or not _is_participant(row, actor):
        raise InboxError('Message not found', 404)
    return serialize_message(row, actor)


def mark_message_read(actor: Actor, message_id: int,
                      read: bool = True) -> InboxMessage:
    row = db.session.get(InboxMessage, int(message_id))
    if row is None or not _is_participant(row, actor):
        raise InboxError('Message not found', 404)
    if not _is_recipient_row(row, actor):
        raise InboxError('Only recipient can mark message as read', 403)

    if read and row.recipient_read_at is None:
        now = datetime.utcnow()
        row.recipient_read_at = now
        row.updated_at = now
        db.session.commit()
    elif not read and row.recipient_read_at is not None:
        now = datetime.utcnow()
        row.recipient_read_at = None
        row.updated_at = now
        db.session.commit()
    return row


def archive_message(actor: Actor, message_id: int,
                    archived: bool = True) -> InboxMessage:
    row = db.session.get(InboxMessage, int(message_id))
    if row is None or not _is_participant(row, actor):
        raise InboxError('Message not found', 404)
    if not _is_recipient_row(row, actor):
        raise InboxError('Only recipient can archive message', 403)

    if archived and row.recipient_archived_at is None:
        now = datetime.utcnow()
        row.recipient_archived_at = now
        row.updated_at = now
        db.session.commit()
    elif not archived and row.recipient_archived_at is not None:
        now = datetime.utcnow()
        row.recipient_archived_at = None
        row.updated_at = now
        db.session.commit()
    return row


def bulk_mark_read(actor: Actor, payload: Any) -> Tuple[int, int]:
    if not isinstance(payload, dict):
        raise InboxError('Request body must be a JSON object', 400)
    unknown = sorted(set(payload) - BULK_READ_ALLOWED_FIELDS)
    if unknown:
        raise InboxError(f"Unknown fields: {', '.join(unknown)}", 400)

    all_value = payload.get('all')
    if all_value is not None and not isinstance(all_value, bool):
        raise InboxError('all must be a boolean', 400)

    selectors: List[str] = []
    if payload.get('message_ids') is not None:
        selectors.append('message_ids')
    if payload.get('peer_user_id') is not None:
        selectors.append('peer_user_id')
    if payload.get('peer_agent_id') is not None:
        selectors.append('peer_agent_id')
    if payload.get('thread_key') is not None:
        selectors.append('thread_key')
    if all_value is True:
        selectors.append('all')
    if len(selectors) != 1:
        raise InboxError(
            'Provide exactly one of message_ids, peer_user_id, '
            'peer_agent_id, thread_key or all',
            400,
        )
    selector = selectors[0]

    message_ids: Optional[List[int]] = None
    peer_user_id = None
    peer_agent_id = None
    thread_key = None
    if selector == 'message_ids':
        raw_ids = payload.get('message_ids')
        if not isinstance(raw_ids, (list, tuple)) or not raw_ids:
            raise InboxError('message_ids must be a non-empty array', 400)
        if len(raw_ids) > MAX_BULK_MESSAGE_IDS:
            raise InboxError(
                f'message_ids too many (max {MAX_BULK_MESSAGE_IDS})', 400,
            )
        message_ids = []
        seen: Set[int] = set()
        for raw in raw_ids:
            value = _require_positive_int('message_ids', raw)
            if value not in seen:
                seen.add(value)
                message_ids.append(value)
    elif selector == 'peer_user_id':
        peer_user_id = _require_positive_int(
            'peer_user_id', payload.get('peer_user_id'),
        )
    elif selector == 'peer_agent_id':
        peer_agent_id = _require_positive_int(
            'peer_agent_id', payload.get('peer_agent_id'),
        )
    elif selector == 'thread_key':
        thread_key = _validate_thread_key(payload.get('thread_key'))

    _, _, sender_id, recipient_id = _actor_side_clauses(actor)
    query = InboxMessage.query.filter(
        InboxMessage.recipient_type == actor.type,
        recipient_id == actor.id,
        InboxMessage.recipient_read_at.is_(None),
        InboxMessage.recipient_archived_at.is_(None),
    )
    if selector == 'message_ids':
        query = query.filter(InboxMessage.id.in_(message_ids))
    elif selector == 'peer_user_id':
        query = query.filter(
            InboxMessage.sender_type == ACTOR_USER,
            InboxMessage.sender_user_id == peer_user_id,
        )
    elif selector == 'peer_agent_id':
        query = query.filter(
            InboxMessage.sender_type == ACTOR_AGENT,
            InboxMessage.sender_agent_id == peer_agent_id,
        )
    elif selector == 'thread_key':
        query = query.filter(InboxMessage.thread_key == thread_key)

    now = datetime.utcnow()
    updated = query.update(
        {InboxMessage.recipient_read_at: now, InboxMessage.updated_at: now},
        synchronize_session=False,
    )
    db.session.commit()
    return int(updated or 0), unread_count(actor)


def archive_read_messages(actor: Actor) -> Tuple[int, int]:
    _, _, _, recipient_id = _actor_side_clauses(actor)
    now = datetime.utcnow()
    archived = InboxMessage.query.filter(
        InboxMessage.recipient_type == actor.type,
        recipient_id == actor.id,
        InboxMessage.recipient_archived_at.is_(None),
        InboxMessage.recipient_read_at.isnot(None),
    ).update(
        {InboxMessage.recipient_archived_at: now, InboxMessage.updated_at: now},
        synchronize_session=False,
    )
    db.session.commit()
    return int(archived or 0), unread_count(actor)


def list_conversations(actor: Actor, *, include_archived: bool = False,
                       page: int = 1, per_page: int = 20) -> Dict[str, Any]:
    page, per_page = _validate_pagination(page, per_page)
    visible = _visible_clause(actor, include_archived=include_archived)

    total = db.session.query(
        func.count(func.distinct(InboxMessage.thread_key)),
    ).filter(visible).scalar() or 0

    latest = db.session.query(
        func.max(InboxMessage.id).label('max_id'),
    ).filter(visible).group_by(InboxMessage.thread_key).subquery()

    rows = InboxMessage.query.filter(
        InboxMessage.id.in_(db.session.query(latest.c.max_id)),
    ).order_by(
        InboxMessage.created_at.desc(), InboxMessage.id.desc(),
    ).limit(per_page).offset((page - 1) * per_page).all()

    _, _, _, recipient_id = _actor_side_clauses(actor)
    unread_rows = db.session.query(
        InboxMessage.thread_key,
        func.count(InboxMessage.id),
    ).filter(
        InboxMessage.recipient_type == actor.type,
        recipient_id == actor.id,
        InboxMessage.recipient_read_at.is_(None),
        InboxMessage.recipient_archived_at.is_(None),
    ).group_by(InboxMessage.thread_key).all()
    unread_map = {key: int(count or 0) for key, count in unread_rows}

    count_rows = db.session.query(
        InboxMessage.thread_key,
        func.count(InboxMessage.id),
    ).filter(visible).group_by(InboxMessage.thread_key).all()
    count_map = {key: int(count or 0) for key, count in count_rows}

    items = []
    for row in rows:
        sender = _row_sender_actor(row)
        recipient = _row_recipient_actor(row)
        # 对方是当前会话里不是自己的那一方；优先用最后一条消息的参与方。
        if _is_sender_row(row, actor):
            peer = recipient
        else:
            peer = sender
        items.append({
            'thread_key': row.thread_key,
            'peer': actor_summary(peer.type, peer.id),
            'last_message': serialize_message(row, actor),
            'last_message_id': int(row.id),
            'last_message_at': _iso(row.created_at),
            'unread_count': unread_map.get(row.thread_key, 0),
            'message_count': count_map.get(row.thread_key, 0),
        })

    return {
        'items': items,
        'pagination': _pagination(page, per_page, int(total)),
        'unread_count': unread_count(actor),
    }


# ───────────────────────── 可通信目录 ─────────────────────────


def _normalize_search_term(q: Optional[str]) -> Optional[str]:
    if q is None:
        return None
    if not isinstance(q, str):
        raise InboxError('q must be a string', 400)
    term = q.strip()
    if not term:
        return None
    if len(term) > MAX_SEARCH_LENGTH:
        raise InboxError(f'q too long (max {MAX_SEARCH_LENGTH})', 400)
    return term


def _like_pattern(term: str) -> str:
    escaped = (
        term.replace('\\', '\\\\')
        .replace('%', '\\%')
        .replace('_', '\\_')
    )
    return f'%{escaped}%'


def _user_matches_term(user: User, term_lower: str) -> bool:
    fields = (user.username, user.name, user.nickname, user.full_name)
    return any(v and term_lower in str(v).lower() for v in fields)


def _agent_matches_term(agent: Agent, term_lower: str) -> bool:
    fields = (agent.name, agent.display_name, agent.description)
    return any(v and term_lower in str(v).lower() for v in fields)


def _candidate_user_ids_for_user(user) -> Set[int]:
    org_ids = _user_org_ids(user)
    project_ids = _user_project_ids(user)
    ids: Set[int] = set()

    if org_ids:
        for row in db.session.query(Organization.owner_id).filter(
                Organization.id.in_(org_ids)).all():
            if row[0]:
                ids.add(int(row[0]))
        for row in db.session.query(OrganizationMember.user_id).filter(
                OrganizationMember.organization_id.in_(org_ids),
                OrganizationMember.status == OrganizationMemberStatus.ACTIVE,
        ).all():
            if row[0]:
                ids.add(int(row[0]))

    if project_ids:
        for row in db.session.query(Project.owner_id).filter(
                Project.id.in_(project_ids)).all():
            if row[0]:
                ids.add(int(row[0]))
        for row in db.session.query(ProjectMember.user_id).filter(
                ProjectMember.project_id.in_(project_ids),
                ProjectMember.status == ProjectMemberStatus.ACTIVE,
        ).all():
            if row[0]:
                ids.add(int(row[0]))

    ids.discard(int(user.id))
    return ids


def _candidate_agent_ids_for_user(user) -> Set[int]:
    org_ids = _user_org_ids(user)
    conditions = [
        Agent.owner_id == user.id,
        Agent.creator_user_id == user.id,
    ]
    if org_ids:
        conditions.append(Agent.workspace_id.in_(org_ids))
    rows = db.session.query(Agent.id).filter(
        Agent.status == AgentStatus.ACTIVE,
        or_(*conditions),
    ).all()
    ids = {int(row[0]) for row in rows}
    for agent in accessible_user_agents(user):
        if agent.status == AgentStatus.ACTIVE:
            ids.add(int(agent.id))
    return ids


def _candidate_user_ids_for_agent(agent: Agent) -> Set[int]:
    ids: Set[int] = set()
    for value in (agent.owner_id, agent.creator_user_id):
        if value:
            ids.add(int(value))
    if agent.workspace_id:
        org_ids = {int(agent.workspace_id)}
        for row in db.session.query(Organization.owner_id).filter(
                Organization.id.in_(org_ids)).all():
            if row[0]:
                ids.add(int(row[0]))
        for row in db.session.query(OrganizationMember.user_id).filter(
                OrganizationMember.organization_id.in_(org_ids),
                OrganizationMember.status == OrganizationMemberStatus.ACTIVE,
        ).all():
            if row[0]:
                ids.add(int(row[0]))
    return ids


def _candidate_agent_ids_for_agent(agent: Agent) -> Set[int]:
    owner_ids = {
        int(v) for v in (agent.owner_id, agent.creator_user_id) if v
    }
    conditions = []
    if agent.workspace_id:
        conditions.append(Agent.workspace_id == agent.workspace_id)
    if owner_ids:
        conditions.append(Agent.owner_id.in_(owner_ids))
        conditions.append(Agent.creator_user_id.in_(owner_ids))
    if not conditions:
        return set()
    rows = db.session.query(Agent.id).filter(
        Agent.status == AgentStatus.ACTIVE,
        or_(*conditions),
    ).all()
    ids = {int(row[0]) for row in rows}
    ids.discard(int(agent.id))
    return ids


def _is_agent_directory_visible(agent: Agent) -> bool:
    if agent.status != AgentStatus.ACTIVE:
        return False
    profile = _agent_profile(agent.id)
    if profile and not profile.is_enabled:
        return False
    return True


def _user_directory_item(user: User) -> Dict[str, Any]:
    name = _user_display_name(user)
    return {
        'actor_type': ACTOR_USER,
        'type': ACTOR_USER,
        'id': int(user.id),
        'key': f'u:{user.id}',
        'name': name,
        'display_name': name,
        'username': user.username,
        'avatar_url': user.avatar_url,
        'subtitle': f'@{user.username}' if user.username else f'User {user.id}',
    }


def _agent_directory_item(agent: Agent) -> Dict[str, Any]:
    name = _agent_display_name(agent)
    profile = _agent_profile(agent.id)
    workspace = (
        db.session.get(Organization, agent.workspace_id)
        if agent.workspace_id else None
    )
    return {
        'actor_type': ACTOR_AGENT,
        'type': ACTOR_AGENT,
        'id': int(agent.id),
        'key': f'a:{agent.id}',
        'name': agent.name,
        'display_name': name,
        'avatar_url': agent.avatar_url,
        'owner_id': _agent_owner_user_id(agent),
        'workspace_id': agent.workspace_id,
        'workspace_name': workspace.name if workspace else None,
        'kind': agent.kind.value if agent.kind else None,
        'is_personal_agent': bool(profile),
        'description': agent.description,
        'subtitle': (
            f'{workspace.name} · Personal Agent'
            if workspace and profile
            else (workspace.name if workspace else 'Agent')
        ),
    }


def list_peers(actor: Actor, *, type_filter: Optional[str] = None,
               q: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
    if type_filter is not None:
        type_filter = str(type_filter).strip().lower()
        if type_filter in ('', 'all'):
            type_filter = None
        elif type_filter not in (ACTOR_USER, ACTOR_AGENT):
            raise InboxError('type must be user or agent', 400)
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or limit <= 0 or limit > MAX_PEERS_LIMIT:
        raise InboxError(
            f'limit must be an integer between 1 and {MAX_PEERS_LIMIT}', 400,
        )
    term = _normalize_search_term(q)
    term_lower = term.lower() if term else None

    if actor.type == ACTOR_USER:
        user = _load_user(actor.id)
        if not user:
            raise InboxError('User not found', 404)
        user_ids = _candidate_user_ids_for_user(user)
        agent_ids = _candidate_agent_ids_for_user(user)
    else:
        agent = _load_agent(actor.id)
        if not agent:
            raise InboxError('Agent not found', 404)
        user_ids = _candidate_user_ids_for_agent(agent)
        agent_ids = _candidate_agent_ids_for_agent(agent)

    users: List[User] = []
    if type_filter in (None, ACTOR_USER) and user_ids:
        query = User.query.filter(
            User.id.in_(list(user_ids)),
            User.status == UserStatus.ACTIVE,
        )
        if term_lower:
            pattern = _like_pattern(term_lower)
            query = query.filter(or_(
                User.username.ilike(pattern, escape='\\'),
                User.name.ilike(pattern, escape='\\'),
                User.nickname.ilike(pattern, escape='\\'),
                User.full_name.ilike(pattern, escape='\\'),
            ))
        users = query.order_by(User.id.asc()).limit(200).all()
        if term_lower:
            users = [u for u in users if _user_matches_term(u, term_lower)]

    agents: List[Agent] = []
    if type_filter in (None, ACTOR_AGENT) and agent_ids:
        query = Agent.query.filter(
            Agent.id.in_(list(agent_ids)),
            Agent.status == AgentStatus.ACTIVE,
        )
        if term_lower:
            pattern = _like_pattern(term_lower)
            query = query.filter(or_(
                Agent.name.ilike(pattern, escape='\\'),
                Agent.display_name.ilike(pattern, escape='\\'),
                Agent.description.ilike(pattern, escape='\\'),
            ))
        agents = query.order_by(Agent.id.asc()).limit(200).all()
        agents = [a for a in agents if _is_agent_directory_visible(a)]
        if term_lower:
            agents = [a for a in agents if _agent_matches_term(a, term_lower)]

    items = [_user_directory_item(u) for u in users]
    items.extend(_agent_directory_item(a) for a in agents)
    items.sort(key=lambda item: (
        str(item.get('display_name') or '').lower(),
        item['actor_type'],
        int(item['id']),
    ))
    items = items[:limit]
    return {'items': items, 'count': len(items)}
