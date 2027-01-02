"""T5 回归：组织四档 ↔ 项目五档的显式映射与 agent_project_role 档位修正。"""

import uuid
from datetime import datetime

import pytest

from models import (
    Agent,
    AgentStatus,
    Organization,
    OrganizationMember,
    OrganizationMemberRole,
    OrganizationMemberStatus,
    OrganizationRole,
    OrganizationRoleDefinition,
    Project,
    ProjectMember,
    ProjectMemberRole,
    ProjectMemberStatus,
    User,
    db,
)
from services.project_access import agent_can_access_project, agent_project_role
from services.role_ladder import (
    ORGANIZATION_ROLE_TO_PROJECT_ROLE,
    max_project_role,
    organization_project_role_floor,
    organization_role_to_project_role,
)

_PROJECT_ROLES = {
    ProjectMemberRole.OWNER,
    ProjectMemberRole.ADMIN,
    ProjectMemberRole.MAINTAINER,
    ProjectMemberRole.MEMBER,
    ProjectMemberRole.VIEWER,
}


@pytest.fixture(scope="function", autouse=True)
def _isolated_app():
    from app import create_app
    app = create_app("testing")
    app.config.update({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {},
    })
    ctx = app.app_context()
    ctx.push()
    db.create_all()
    yield app
    db.session.remove()
    db.drop_all()
    ctx.pop()


def _mk_user(prefix):
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    return user


def _mk_org(owner):
    org = Organization(name=f"org_{uuid.uuid4().hex[:6]}",
                       slug=f"org-{uuid.uuid4().hex[:8]}", owner_id=owner.id)
    db.session.add(org)
    db.session.flush()
    return org


def _mk_project(owner, org=None):
    project = Project(name=f"proj_{uuid.uuid4().hex[:6]}", owner_id=owner.id,
                      organization_id=org.id if org else None)
    db.session.add(project)
    db.session.flush()
    return project


def _seed_system_roles(org):
    """写入组织内置角色定义，返回 {key: definition}。"""
    definitions = {}
    for key in ('owner', 'admin', 'member', 'viewer'):
        row = OrganizationRoleDefinition(
            organization_id=org.id, key=key, name=key.title(), is_system=True,
        )
        db.session.add(row)
        db.session.flush()
        definitions[key] = row
    return definitions


def _join_org(org, user, role_key, definitions):
    """把用户加入组织并只绑定一个系统角色（走绑定表，不走旧枚举）。"""
    member = OrganizationMember(
        organization_id=org.id, user_id=user.id,
        status=OrganizationMemberStatus.ACTIVE,
        joined_at=datetime.utcnow(),
    )
    db.session.add(member)
    db.session.flush()
    db.session.add(OrganizationMemberRole(member_id=member.id,
                                         organization_id=org.id,
                                         role_id=definitions[role_key].id))
    db.session.flush()
    return member


def _workspace_agent(org, owner, project=None):
    agent = Agent(
        name=f"ag_{uuid.uuid4().hex[:6]}", workspace_id=org.id,
        owner_id=owner.id, creator_user_id=owner.id, status=AgentStatus.ACTIVE,
        allowed_project_ids=[project.id] if project is not None else None,
    )
    db.session.add(agent)
    db.session.flush()
    return agent


class TestOrganizationRoleMapping:
    @pytest.mark.parametrize("org_role,expected", [
        ('owner', ProjectMemberRole.OWNER),
        ('admin', ProjectMemberRole.ADMIN),
        ('member', ProjectMemberRole.MEMBER),
        ('viewer', ProjectMemberRole.VIEWER),
    ])
    def test_four_tiers_map_to_project_roles(self, org_role, expected):
        assert organization_role_to_project_role(org_role) is expected
        assert ORGANIZATION_ROLE_TO_PROJECT_ROLE[org_role] is expected

    def test_accepts_uppercase_enum_and_org_role_enum(self):
        assert organization_role_to_project_role(' ADMIN ') is ProjectMemberRole.ADMIN
        assert organization_role_to_project_role(
            OrganizationRole.OWNER) is ProjectMemberRole.OWNER
        assert organization_role_to_project_role(
            ProjectMemberRole.VIEWER) is ProjectMemberRole.VIEWER

    @pytest.mark.parametrize("bad", [None, '', 'custom_auditor', 'maintainer'])
    def test_unknown_roles_return_none(self, bad):
        assert organization_role_to_project_role(bad) is None

    def test_mapping_never_emits_maintainer(self):
        """组织侧不引入 MAINTAINER：四档映射的结果只能落在项目侧其它四档。"""
        mapped = set(ORGANIZATION_ROLE_TO_PROJECT_ROLE.values())
        assert mapped <= _PROJECT_ROLES
        assert ProjectMemberRole.MAINTAINER not in mapped

    def test_max_project_role_keeps_higher_tier(self):
        assert max_project_role(ProjectMemberRole.VIEWER,
                                ProjectMemberRole.ADMIN) is ProjectMemberRole.ADMIN
        assert max_project_role(None, ProjectMemberRole.MEMBER) is ProjectMemberRole.MEMBER
        assert max_project_role(None, 'bogus') is None
        assert ProjectMember.role_rank(ProjectMemberRole.ADMIN) > \
            ProjectMember.role_rank(ProjectMemberRole.MEMBER)


class TestOrganizationFloor:
    def test_org_admin_floor_is_admin(self):
        owner = _mk_user("ow")
        admin = _mk_user("adm")
        org = _mk_org(owner)
        definitions = _seed_system_roles(org)
        _join_org(org, admin, 'admin', definitions)
        project = _mk_project(admin, org)
        assert organization_project_role_floor(admin, project) is ProjectMemberRole.ADMIN
        assert organization_project_role_floor(owner, project) is ProjectMemberRole.OWNER

    def test_non_member_has_no_floor(self):
        owner = _mk_user("ow")
        stranger = _mk_user("str")
        org = _mk_org(owner)
        _seed_system_roles(org)
        project = _mk_project(owner, org)
        assert organization_project_role_floor(stranger, project) is None

    def test_personal_project_has_no_floor(self):
        owner = _mk_user("ow")
        project = _mk_project(owner)
        assert organization_project_role_floor(owner, project) is None


class TestAgentProjectRoleUsesLadder:
    def test_workspace_agent_of_org_admin_gets_admin_or_higher(self):
        owner = _mk_user("ow")
        admin = _mk_user("adm")
        org = _mk_org(owner)
        definitions = _seed_system_roles(org)
        _join_org(org, admin, 'admin', definitions)
        project = _mk_project(owner, org)
        agent = _workspace_agent(org, admin, project)

        assert agent_can_access_project(agent, project) is True
        role = agent_project_role(agent, project)
        assert role is not None
        assert ProjectMember.role_rank(role) >= ProjectMember.role_rank(ProjectMemberRole.ADMIN)

    def test_workspace_agent_of_org_viewer_is_viewer(self):
        owner = _mk_user("ow")
        viewer = _mk_user("vw")
        org = _mk_org(owner)
        definitions = _seed_system_roles(org)
        _join_org(org, viewer, 'viewer', definitions)
        project = _mk_project(owner, org)
        agent = _workspace_agent(org, viewer, project)
        assert agent_project_role(agent, project) is ProjectMemberRole.VIEWER

    def test_explicit_project_role_wins_when_higher(self):
        """组织 member 下限 MEMBER，显式项目成员是 MAINTAINER 时取较高档。"""
        owner = _mk_user("ow")
        member = _mk_user("mem")
        org = _mk_org(owner)
        definitions = _seed_system_roles(org)
        _join_org(org, member, 'member', definitions)
        project = _mk_project(owner, org)
        db.session.add(ProjectMember(project_id=project.id, user_id=member.id,
                                     role=ProjectMemberRole.MAINTAINER,
                                     status=ProjectMemberStatus.ACTIVE))
        db.session.flush()
        agent = _workspace_agent(org, member, project)
        assert agent_project_role(agent, project) is ProjectMemberRole.MAINTAINER

    def test_agent_without_org_role_falls_back_to_member(self):
        owner = _mk_user("ow")
        member = _mk_user("mem")
        org = _mk_org(owner)
        _seed_system_roles(org)
        project = _mk_project(owner, org)
        agent = _workspace_agent(org, member, project)  # member 未加入组织
        assert agent_can_access_project(agent, project) is True
        assert agent_project_role(agent, project) is ProjectMemberRole.MEMBER

    def test_inactive_agent_has_no_role(self):
        owner = _mk_user("ow")
        org = _mk_org(owner)
        project = _mk_project(owner, org)
        agent = _workspace_agent(org, owner, project)
        agent.status = AgentStatus.INACTIVE
        db.session.flush()
        assert agent_project_role(agent, project) is None
