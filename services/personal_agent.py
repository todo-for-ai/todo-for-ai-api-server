"""Personal Agent 服务层。

职责：
- provision：为登录用户幂等创建/取回 Personal Agent（Agent 本体 + 配置档案）；
- context：组装「身份 + 人格 + 个人记忆 + 在办任务 + 待处理委托」上下文包，
  供 agent-runtime / MCP 客户端作为 prompt 前缀；
- peers：发现同一工作区内其他用户的 Personal Agent（跨用户协作入口）；
- memory：个人作用域记忆的写入/检索/遗忘（复用 services.memory.store）；
- delegation：再导出 ``services.personal_agent_delegations`` 的委托能力
  （策略执行 + 显式接受后才建 assignment），保持 API 层单一入口。

分层约束：本模块只依赖 models / services，不 import api。
"""

import logging
from datetime import datetime

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from models import (
    Agent,
    AgentKind,
    AgentMemory,
    AgentStatus,
    DelegationStatus,
    MemoryScopeType,
    OrganizationMember,
    OrganizationMemberStatus,
    PersonalAgentDelegation,
    PersonalAgentProfile,
    Project,
    TaskAssignment,
    User,
    db,
)
from services.memory import store as memory_store
from services.memory.scopes import MemoryScopeRef
from services.personal_agent_delegations import (
    ACTIVE_ASSIGNMENT_STATES,
    cancel_delegation,
    create_delegation,
    decide_delegation,
    get_delegation,
    list_delegations,
    normalize_delegation_policy,
    user_accessible_task,
)
from services.personal_agent_errors import (
    PersonalAgentAccessError,
    PersonalAgentError,
)
from services.personal_agent_messages import (
    DIRECTIONS,
    list_messages,
    mark_message_read,
    mark_messages_read,
    send_message,
    unread_message_count,
)

log = logging.getLogger(__name__)

DEFAULT_CAPABILITIES = [
    'task_management',
    'collaboration',
    'knowledge',
    'messaging',
]

# ---------------------------------------------------------------------------
# provision / 查找
# ---------------------------------------------------------------------------

def get_profile(user) -> PersonalAgentProfile | None:
    if user is None:
        return None
    return PersonalAgentProfile.query.filter_by(user_id=user.id).first()


def get_profile_by_agent(agent_id: int) -> PersonalAgentProfile | None:
    return PersonalAgentProfile.query.filter_by(agent_id=agent_id).first()


def active_workspace_ids(user) -> set[int]:
    rows = OrganizationMember.query.filter(
        OrganizationMember.user_id == user.id,
        OrganizationMember.status == OrganizationMemberStatus.ACTIVE,
    ).all()
    return {int(row.organization_id) for row in rows}


def resolve_workspace_id(user, explicit=None):
    """确定 Personal Agent 的默认工作区。

    - 显式传入时必须为当前用户的有效组织成员身份；
    - 未传时取用户第一个活跃组织，没有则 None（个人模式）。
    """
    if explicit is not None:
        try:
            explicit = int(explicit)
        except (TypeError, ValueError):
            raise PersonalAgentError('workspace_id must be an integer')
        if explicit not in active_workspace_ids(user):
            raise PersonalAgentAccessError('not a member of the given workspace')
        return explicit
    rows = OrganizationMember.query.filter(
        OrganizationMember.user_id == user.id,
        OrganizationMember.status == OrganizationMemberStatus.ACTIVE,
    ).order_by(OrganizationMember.joined_at.asc(), OrganizationMember.id.asc()).all()
    return int(rows[0].organization_id) if rows else None


def _default_display_name(user) -> str:
    base = user.name or user.full_name or user.username or user.email or f'user-{user.id}'
    return f'{base} 的 Personal Agent'[:128]


def provision(user, workspace_id=None) -> tuple[PersonalAgentProfile, bool]:
    """取回或创建当前用户的 Personal Agent。返回 (profile, created)。"""
    existing = get_profile(user)
    if existing:
        # 首次 provision 时用户可能尚未加入组织；后续加入后自动回填工作区，
        # 否则个人记忆与同侪发现会一直不可用。已有绑定的不自动切换，避免
        # 隐式改变 USER 记忆的组织边界。
        if existing.workspace_id is None:
            resolved = resolve_workspace_id(user, workspace_id)
            if resolved is not None:
                existing.workspace_id = resolved
                if existing.agent:
                    existing.agent.workspace_id = resolved
                db.session.commit()
        return existing, False

    workspace_id = resolve_workspace_id(user, workspace_id)
    now = datetime.utcnow()
    display_name = _default_display_name(user)

    agent = Agent(
        name=display_name,
        display_name=display_name,
        owner_id=user.id,
        creator_user_id=user.id,
        workspace_id=workspace_id,
        kind=AgentKind.ASSISTANT,
        status=AgentStatus.ACTIVE,
        capabilities=list(DEFAULT_CAPABILITIES),
        description='平台为个人用户提供的 Personal Agent（代表 owner 参与协作）',
        collaboration_role='standalone',
        is_system=False,
    )
    db.session.add(agent)
    db.session.flush()

    profile = PersonalAgentProfile(
        user_id=user.id,
        agent_id=agent.id,
        workspace_id=workspace_id,
        display_name=display_name,
        language='zh-CN',
        auto_accept_delegations=False,
        is_enabled=True,
        provisioned_at=now,
        created_by=f'user:{user.id}',
    )
    db.session.add(profile)
    try:
        db.session.commit()
    except IntegrityError:
        # 并发 provision：unique(user_id) 冲突，回退到已存在的那条
        db.session.rollback()
        existing = get_profile(user)
        if existing:
            return existing, False
        raise
    return profile, True


ALLOWED_UPDATE_FIELDS = {
    'display_name', 'persona', 'language', 'timezone', 'default_project_id',
    'auto_accept_delegations', 'delegation_policy', 'settings', 'is_enabled',
}


def update_profile(profile: PersonalAgentProfile, data: dict) -> PersonalAgentProfile:
    agent = profile.agent
    unknown = set(data) - ALLOWED_UPDATE_FIELDS
    if unknown:
        raise PersonalAgentError(f'unsupported fields: {", ".join(sorted(unknown))}')

    if 'display_name' in data:
        name = (data.get('display_name') or '').strip()
        if not name:
            raise PersonalAgentError('display_name cannot be empty')
        if len(name) > 128:
            raise PersonalAgentError('display_name too long (max 128)')
        profile.display_name = name
        if agent:
            agent.display_name = name

    if 'persona' in data:
        persona = data.get('persona')
        if persona is not None and not isinstance(persona, str):
            raise PersonalAgentError('persona must be a string')
        profile.persona = persona
        if agent:
            agent.soul_markdown = persona

    if 'language' in data:
        language = (data.get('language') or '').strip()
        if not language:
            raise PersonalAgentError('language cannot be empty')
        profile.language = language[:16]

    if 'timezone' in data:
        profile.timezone = (data.get('timezone') or None)

    if 'default_project_id' in data:
        project_id = data.get('default_project_id')
        if project_id is not None:
            project = db.session.get(Project, int(project_id))
            if not project or project.owner_id != profile.user_id:
                raise PersonalAgentError('default_project_id must be a project you own')
            project_id = project.id
        profile.default_project_id = project_id

    if 'auto_accept_delegations' in data:
        profile.auto_accept_delegations = bool(data.get('auto_accept_delegations'))

    if 'delegation_policy' in data:
        profile.delegation_policy = normalize_delegation_policy(
            data.get('delegation_policy'))

    if 'settings' in data:
        settings = data.get('settings')
        if settings is not None and not isinstance(settings, dict):
            raise PersonalAgentError('settings must be an object')
        profile.settings = settings

    if 'is_enabled' in data:
        profile.is_enabled = bool(data.get('is_enabled'))
        if agent:
            agent.status = AgentStatus.ACTIVE if profile.is_enabled else AgentStatus.DISABLED

    db.session.commit()
    return profile


# ---------------------------------------------------------------------------
# 同侪发现
# ---------------------------------------------------------------------------

def _user_display(user) -> str:
    return user.name or user.full_name or user.username or user.email or f'user-{user.id}'


def peer_rows(user, workspace_id=None, search=None, limit=50):
    """同一工作区内其他用户的 Personal Agent 列表。"""
    workspace_ids = active_workspace_ids(user)
    if workspace_id is not None:
        try:
            workspace_id = int(workspace_id)
        except (TypeError, ValueError):
            raise PersonalAgentError('workspace_id must be an integer')
        if workspace_id not in workspace_ids:
            raise PersonalAgentAccessError('not a member of the given workspace')
        workspace_ids = {workspace_id}

    query = PersonalAgentProfile.query.join(
        Agent, Agent.id == PersonalAgentProfile.agent_id
    ).join(
        User, User.id == PersonalAgentProfile.user_id
    ).filter(
        PersonalAgentProfile.user_id != user.id,
        PersonalAgentProfile.is_enabled.is_(True),
        Agent.status == AgentStatus.ACTIVE,
    )
    if workspace_ids:
        query = query.filter(PersonalAgentProfile.workspace_id.in_(list(workspace_ids)))
    else:
        # 没有共同组织时仅允许显式同组织检索，否则返回空
        return []

    if search:
        like = f'%{search.strip()}%'
        query = query.filter(
            or_(
                PersonalAgentProfile.display_name.ilike(like),
                Agent.name.ilike(like),
                Agent.display_name.ilike(like),
                User.name.ilike(like),
                User.username.ilike(like),
                User.full_name.ilike(like),
            )
        )

    rows = query.order_by(PersonalAgentProfile.updated_at.desc()).limit(max(1, min(int(limit or 50), 100))).all()
    return [row.to_dict(include_agent=True, include_owner=True) for row in rows]


# ---------------------------------------------------------------------------
# 上下文包
# ---------------------------------------------------------------------------

def _memory_scope(profile: PersonalAgentProfile) -> MemoryScopeRef | None:
    if not profile.workspace_id:
        return None
    return MemoryScopeRef(MemoryScopeType.USER, profile.user_id, profile.workspace_id)


def list_memories(profile: PersonalAgentProfile, query=None, kind=None, limit=50):
    """读取个人作用域记忆（organization 硬边界 + 软删过滤）。"""
    if not profile.workspace_id:
        return []
    q = AgentMemory.query.filter(
        AgentMemory.organization_id == profile.workspace_id,
        AgentMemory.scope_type == MemoryScopeType.USER.value,
        AgentMemory.scope_id == profile.user_id,
        AgentMemory.is_valid == 1,
    )
    if kind:
        q = q.filter(AgentMemory.kind == kind)
    if query:
        like = f'%{query.strip()}%'
        q = q.filter(or_(AgentMemory.title.ilike(like), AgentMemory.content.ilike(like)))
    rows = q.order_by(AgentMemory.updated_at.desc()).limit(max(1, min(int(limit or 50), 200))).all()
    return [row.to_dict() for row in rows]


def remember_memory(profile: PersonalAgentProfile, title, content, kind='preference',
                    confidence=80) -> dict:
    scope = _memory_scope(profile)
    if scope is None:
        raise PersonalAgentError('personal memory requires a workspace; join an organization first')
    title = (title or '').strip()
    content = (content or '').strip()
    if not title or not content:
        raise PersonalAgentError('title and content are required')
    if len(title) > 500:
        raise PersonalAgentError('title too long (max 500)')
    result = memory_store.remember(
        scope, kind, title, content,
        source_type='manual', agent_id=profile.agent_id,
        confidence=confidence, human_edited=True,
    )
    return {
        'memory': result['memory'].to_dict(),
        'created': result['created'],
    }


def forget_memory(profile: PersonalAgentProfile, memory_id: int) -> bool:
    if not profile.workspace_id:
        return False
    row = AgentMemory.query.filter_by(
        id=int(memory_id),
        organization_id=profile.workspace_id,
        scope_type=MemoryScopeType.USER.value,
        scope_id=profile.user_id,
        is_valid=1,
    ).first()
    if not row:
        return False
    row.is_valid = 0
    db.session.commit()
    return True


def _active_assignments(agent_id, limit=5):
    rows = TaskAssignment.query.filter(
        TaskAssignment.agent_id == agent_id,
        TaskAssignment.state.in_(ACTIVE_ASSIGNMENT_STATES),
    ).order_by(TaskAssignment.updated_at.desc()).limit(limit).all()
    items = []
    for row in rows:
        item = row.to_dict(include_task=True)
        items.append(item)
    return items


def _pending_delegation_counts(user_id):
    incoming = PersonalAgentDelegation.query.filter_by(
        to_user_id=user_id, status=DelegationStatus.PENDING).count()
    outgoing = PersonalAgentDelegation.query.filter_by(
        from_user_id=user_id, status=DelegationStatus.PENDING).count()
    return {'incoming': incoming, 'outgoing': outgoing}


def context_bundle(profile: PersonalAgentProfile, user, query=None, memory_limit=10) -> dict:
    """组装 Personal Agent 运行上下文。"""
    agent = profile.agent
    memories = list_memories(profile, limit=memory_limit)

    recall_hits = []
    if query:
        scope = _memory_scope(profile)
        if scope is not None:
            try:
                hits = memory_store.recall([scope], query, top_k=min(5, memory_limit))
                # recall 返回的是格式化后的 dict（scope_label/title/snippet），
                # 不是带 kind/score 属性的对象；按 dict 取，缺失给安全默认值。
                recall_hits = [
                    {
                        'kind': hit.get('scope_label') or 'user',
                        'title': hit.get('title'),
                        'snippet': hit.get('snippet') or '',
                        'score': hit.get('score'),
                        'scope': hit.get('scope_label') or 'user',
                    }
                    for hit in hits or []
                ]
            except Exception:  # noqa: BLE001 —— 召回失败不得阻断上下文
                log.warning('personal_agent.recall_failed', exc_info=True)

    return {
        'personal_agent': {
            'id': agent.id if agent else None,
            'agent_id': profile.agent_id,
            'name': agent.name if agent else profile.display_name,
            'display_name': profile.display_name,
            'persona': profile.persona,
            'language': profile.language,
            'timezone': profile.timezone,
            'capabilities': list(agent.capabilities or []) if agent else [],
            'status': agent.status.value if agent and agent.status else None,
            'last_seen_at': agent.last_seen_at.isoformat() if agent and agent.last_seen_at else None,
            'workspace_id': profile.workspace_id,
            'auto_accept_delegations': bool(profile.auto_accept_delegations),
        },
        'owner': {
            'id': user.id,
            'username': user.username,
            'name': _user_display(user),
        },
        'default_project_id': profile.default_project_id,
        'pending_delegations': _pending_delegation_counts(user.id),
        'unread_messages': unread_message_count(user.id),
        'active_assignments': _active_assignments(agent.id) if agent else [],
        'memories': memories,
        'memory_hits': recall_hits,
    }


