"""Unified project collaboration access helpers.

多用户 + 多 Agent 混合开发同一项目时的权限判断单一入口：

- 人类用户：项目 owner 或 ACTIVE 状态的 ``ProjectMember``，按角色分层
  （view: viewer+；edit: member+；manage: maintainer+；admin: owner）。
- Agent：状态必须 ACTIVE；若配置了 ``allowed_project_ids`` 必须包含该项目；
  项目挂组织时要求 Agent 属于同一工作区（未绑定工作区的历史 Agent 回退到
  其 owner/creator 的项目成员身份）；未挂组织的个人项目要求 Agent 的
  owner/creator 是项目 owner 或 ACTIVE 成员。

所有任务/协作端点统一复用此模块，避免各路由各自写 ``Project.owner_id ==``
导致共享项目成员（或成员名下的 Agent）被拦在门外，或只读成员能改数据。
"""

from typing import Iterable, Optional

from models import (
    Agent,
    AgentStatus,
    Project,
    ProjectMember,
    ProjectMemberRole,
    ProjectMemberStatus,
    User,
    db,
)

from services.role_ladder import (  # noqa: E402  (纯映射模块，无反向依赖)
    max_project_role,
    organization_project_role_floor,
)
from services.agent_project_grants import effective_agent_project_ids  # noqa: E402

PROJECT_VIEW_ROLES = {
    ProjectMemberRole.OWNER,
    ProjectMemberRole.ADMIN,
    ProjectMemberRole.MAINTAINER,
    ProjectMemberRole.MEMBER,
    ProjectMemberRole.VIEWER,
}
PROJECT_EDIT_ROLES = {
    ProjectMemberRole.OWNER,
    ProjectMemberRole.ADMIN,
    ProjectMemberRole.MAINTAINER,
    ProjectMemberRole.MEMBER,
}
PROJECT_MANAGE_ROLES = {
    ProjectMemberRole.OWNER,
    ProjectMemberRole.ADMIN,
    ProjectMemberRole.MAINTAINER,
}
PROJECT_ADMIN_ROLES = {
    ProjectMemberRole.OWNER,
    ProjectMemberRole.ADMIN,
}


def _coerce_project(project) -> Optional[Project]:
    if project is None:
        return None
    if isinstance(project, Project):
        return project
    try:
        return db.session.get(Project, int(project))
    except (TypeError, ValueError):
        return None


def _role_enum(role):
    if role is None:
        return None
    if isinstance(role, ProjectMemberRole):
        return role
    try:
        return ProjectMemberRole(str(role))
    except ValueError:
        return None


def get_user_project_role(user, project) -> Optional[ProjectMemberRole]:
    """返回用户在该项目的有效角色枚举；非有效成员返回 None。"""
    if user is None:
        return None
    project = _coerce_project(project)
    if project is None:
        return None
    if project.owner_id == user.id:
        return ProjectMemberRole.OWNER
    member = ProjectMember.query.filter_by(
        project_id=project.id,
        user_id=user.id,
        status=ProjectMemberStatus.ACTIVE,
    ).first()
    return member.role if member and member.role else None


def get_user_id_project_role(user_id, project) -> Optional[ProjectMemberRole]:
    if user_id is None:
        return None
    return get_user_project_role(db.session.get(User, int(user_id)), project)


def user_can_view_project(user, project) -> bool:
    return get_user_project_role(user, project) in PROJECT_VIEW_ROLES


def user_can_edit_project(user, project) -> bool:
    return get_user_project_role(user, project) in PROJECT_EDIT_ROLES


def user_can_manage_project(user, project) -> bool:
    return get_user_project_role(user, project) in PROJECT_MANAGE_ROLES


def user_can_admin_project(user, project) -> bool:
    return get_user_project_role(user, project) == ProjectMemberRole.OWNER


def user_is_project_admin(user, project) -> bool:
    """OWNER 或 ADMIN 角色（用于成员管理、跨项目授权等管理动作）。"""
    return get_user_project_role(user, project) in PROJECT_ADMIN_ROLES


def user_id_can_view_project(user_id, project) -> bool:
    return get_user_id_project_role(user_id, project) in PROJECT_VIEW_ROLES


def _agent_allowed_project_ids(agent) -> set:
    """Agent 被显式授权的项目 id 集合（双读：先 ``agent_project_grants`` 表，表为空回退旧 JSON 列）。

    空集合保留历史语义：「未配置项目限制」= 整个组织可见，由调用方解释。
    """
    if agent is None:
        return set()
    return effective_agent_project_ids(agent)


def _agent_status_value(agent) -> str:
    status = getattr(agent, "status", None)
    if hasattr(status, "value"):
        return str(status.value).lower()
    return str(status or "").lower()


def _agent_owner_user_id(agent) -> Optional[int]:
    """Agent 归属用户（``owner_id`` 优先，回退 ``creator_user_id``）。

    唯一入口在 ``models/agent.py`` 的 ``Agent.effective_owner_user_id()``；
    这里是 services 层对外的同语义包装，便于本模块内部复用。
    """
    resolver = getattr(agent, "effective_owner_user_id", None)
    if callable(resolver):
        return resolver()
    return getattr(agent, "owner_id", None) or getattr(agent, "creator_user_id", None)


def agent_project_access(agent, project) -> Optional[str]:
    """返回 Agent 访问项目的授权来源（``workspace`` / ``owner``），无权返回 None。"""
    if agent is None:
        return None
    if _agent_status_value(agent) != AgentStatus.ACTIVE.value:
        return None
    project = _coerce_project(project)
    if project is None:
        return None

    allowed = _agent_allowed_project_ids(agent)
    if allowed and int(project.id) not in allowed:
        return None

    workspace_id = getattr(agent, "workspace_id", None)
    if project.organization_id is not None and workspace_id is not None:
        try:
            if int(workspace_id) == int(project.organization_id):
                return "workspace"
        except (TypeError, ValueError):
            pass
        return None

    # 个人项目，或未绑定 workspace 的历史 Agent：要求其归属用户是项目成员
    owner_id = _agent_owner_user_id(agent)
    if owner_id is not None and user_id_can_view_project(owner_id, project):
        return "owner"
    return None


def agent_can_access_project(agent, project) -> bool:
    return agent_project_access(agent, project) is not None


def agent_can_edit_project(agent, project) -> bool:
    """Agent 是否可对项目产生写操作。

    工作区授权 Agent 可编辑工作区内获授权项目；归属用户个人项目的 Agent
    受其 owner/creator 的项目角色约束（Viewer 名下 Agent 只读）。
    """
    source = agent_project_access(agent, project)
    if source is None:
        return False
    if source == "workspace":
        return True
    owner_id = _agent_owner_user_id(agent)
    if owner_id is None:
        return False
    project = _coerce_project(project)
    return get_user_id_project_role(owner_id, project) in PROJECT_EDIT_ROLES


def agent_project_role(agent, project) -> Optional[ProjectMemberRole]:
    """Agent 获得项目访问权时，按其归属用户的角色映射出的项目档位。

    ``workspace`` 来源不再一律返回 MEMBER：取归属用户在项目所属组织中的组织角色，
    按 ``role_ladder.ORGANIZATION_ROLE_TO_PROJECT_ROLE``（4.2 显式映射）映射为项目
    角色下限，再与归属用户的显式项目成员角色取较高档；无组织角色时仍回退 MEMBER。
    """
    source = agent_project_access(agent, project)
    if source is None:
        return None
    project = _coerce_project(project)
    if project is None:
        return None
    owner_id = _agent_owner_user_id(agent)
    owner = db.session.get(User, int(owner_id)) if owner_id is not None else None
    owner_project_role = get_user_project_role(owner, project) if owner else None
    if source == "workspace":
        org_floor = organization_project_role_floor(owner, project)
        return max_project_role(org_floor, owner_project_role) or ProjectMemberRole.MEMBER
    return owner_project_role or ProjectMemberRole.MEMBER


def validate_project_participants(project, participants: Iterable) -> Optional[str]:
    """校验任务 assignees/mentions 中的参与人均为项目成员或获授权的 Agent。

    通过返回 None；否则返回可直接给调用方作为 400 错误信息的字符串。
    """
    project = _coerce_project(project)
    if project is None:
        return "Project not found"
    for item in participants or []:
        if not isinstance(item, dict):
            return "Participant must be an object with type and id"
        ptype = str(item.get("type") or "").strip().lower()
        try:
            pid = int(item.get("id"))
        except (TypeError, ValueError):
            return "Participant id must be an integer"

        if ptype in ("human", "user"):
            user = db.session.get(User, pid)
            if not user or not user_can_view_project(user, project):
                return (
                    f"Human participant #{pid} is not an active member of project "
                    f"#{project.id}"
                )
        elif ptype == "agent":
            agent = db.session.get(Agent, pid)
            if not agent or not agent_can_edit_project(agent, project):
                return (
                    f"Agent participant #{pid} is not active or not authorized for "
                    f"project #{project.id}"
                )
        else:
            return f"Unsupported participant type: {ptype or 'unknown'}"
    return None


def user_editable_project_ids(user) -> set:
    """用户可写（owner 或 ACTIVE member+ 角色）的项目 ID 集合。"""
    if user is None:
        return set()
    owned = db.session.query(Project.id).filter(Project.owner_id == user.id).all()
    member_rows = db.session.query(ProjectMember.project_id).filter(
        ProjectMember.user_id == user.id,
        ProjectMember.status == ProjectMemberStatus.ACTIVE,
        ProjectMember.role.in_(PROJECT_EDIT_ROLES),
    ).all()
    return {int(row[0]) for row in owned} | {int(row[0]) for row in member_rows}


def accessible_user_project_ids(user) -> set:
    if user is None:
        return set()
    owned = db.session.query(Project.id).filter(Project.owner_id == user.id).all()
    member_rows = db.session.query(ProjectMember.project_id).filter(
        ProjectMember.user_id == user.id,
        ProjectMember.status == ProjectMemberStatus.ACTIVE,
    ).all()
    return {int(row[0]) for row in owned} | {int(row[0]) for row in member_rows}


def _project_participant_user_ids(project) -> set:
    ids = set()
    if project.owner_id:
        ids.add(int(project.owner_id))
    rows = db.session.query(ProjectMember.user_id).filter(
        ProjectMember.project_id == project.id,
        ProjectMember.status == ProjectMemberStatus.ACTIVE,
    ).all()
    ids.update(int(row[0]) for row in rows if row[0] is not None)
    return ids


def list_project_agents(project, require_edit=True):
    """列出可参与该项目的 ACTIVE Agent（工作区 Agent + 成员名下 Agent）。

    ``require_edit=True`` 时只保留可对该项目写入的 Agent（排除 Viewer 名下只读
    Agent）；``False`` 时包含所有可访问项目的 Agent。
    """
    project = _coerce_project(project)
    if project is None:
        return []
    candidate_ids = set()
    if project.organization_id is not None:
        rows = db.session.query(Agent.id).filter(
            Agent.workspace_id == project.organization_id,
            Agent.status == AgentStatus.ACTIVE,
        ).all()
        candidate_ids.update(int(row[0]) for row in rows)
    user_ids = _project_participant_user_ids(project)
    if user_ids:
        rows = db.session.query(Agent.id).filter(
            Agent.status == AgentStatus.ACTIVE,
            db.or_(Agent.owner_id.in_(user_ids), Agent.creator_user_id.in_(user_ids)),
        ).all()
        candidate_ids.update(int(row[0]) for row in rows)
    if not candidate_ids:
        return []
    checker = agent_can_edit_project if require_edit else agent_can_access_project
    agents = Agent.query.filter(Agent.id.in_(list(candidate_ids))).all()
    return [agent for agent in agents if checker(agent, project)]


def accessible_user_agents(user):
    """用户可查看/使用的 Agent：本人创建/拥有，或获授权访问其可访问项目。"""
    if user is None:
        return []
    own = Agent.query.filter(
        db.or_(
            Agent.owner_id == user.id,
            Agent.creator_user_id == user.id,
        )
    ).all()
    by_id = {agent.id: agent for agent in own}
    project_ids = accessible_user_project_ids(user)
    if not project_ids:
        return list(by_id.values())
    projects = Project.query.filter(Project.id.in_(list(project_ids))).all()
    for project in projects:
        for agent in list_project_agents(project, require_edit=False):
            by_id.setdefault(agent.id, agent)
    return list(by_id.values())


def user_can_write_as_agent(user, agent) -> bool:
    """用户是否能代表该 Agent 发起写操作（本人所有/创建，或在可编辑共享项目获授权）。"""
    if user is None or agent is None:
        return False
    if agent.owner_id == user.id or agent.creator_user_id == user.id:
        return True
    project_ids = user_editable_project_ids(user)
    if not project_ids:
        return False
    projects = Project.query.filter(Project.id.in_(list(project_ids))).all()
    return any(agent_can_edit_project(agent, project) for project in projects)


def user_can_use_agent_in_shared_project(user, agent) -> bool:
    """用户是否可在共享项目中操作/指派该 Agent（本人 Agent 或项目成员可达的 Agent）。"""
    if user is None or agent is None:
        return False
    if agent.owner_id == user.id or agent.creator_user_id == user.id:
        return True
    allowed = _agent_allowed_project_ids(agent)
    project_ids = accessible_user_project_ids(user)
    if allowed:
        project_ids = project_ids & allowed
    if not project_ids:
        return False
    projects = Project.query.filter(Project.id.in_(list(project_ids))).all()
    return any(agent_can_access_project(agent, project) for project in projects)
