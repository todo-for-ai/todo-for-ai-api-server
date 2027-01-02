"""services/workspace_access 单测：工作区级判权的单一入口。

覆盖 owner / admin / member / viewer / 非成员 / 无用户 六种身份在
``can_access_workspace`` 与 ``can_manage_workspace`` 上的取值，以及
api 层 ``ensure_*`` 只做「布尔 → 403」翻译、不再自己读组织角色。
"""

import uuid

import pytest

from models import (
    Organization,
    OrganizationMember,
    OrganizationMemberRole,
    OrganizationMemberStatus,
    OrganizationRoleDefinition,
    User,
    db,
)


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


def _user(prefix="wa"):
    row = User(
        username=f"{prefix}_{uuid.uuid4().hex[:8]}",
        email=f"{prefix}_{uuid.uuid4().hex[:8]}@t.io",
    )
    db.session.add(row)
    db.session.flush()
    return row


def _workspace(owner):
    org = Organization(
        owner_id=owner.id,
        name=f"ws_{uuid.uuid4().hex[:6]}",
        slug=f"ws_{uuid.uuid4().hex[:10]}",
    )
    db.session.add(org)
    db.session.flush()
    return org


def _member(org, user, role_key):
    from api.organizations.shared import _create_member_with_roles, _ensure_system_roles

    _ensure_system_roles(org.id)
    roles = {
        row.key: row
        for row in OrganizationRoleDefinition.query.filter_by(
            organization_id=org.id
        ).all()
    }
    member = _create_member_with_roles(
        org,
        user_id=user.id,
        role_ids=[roles[role_key].id],
        created_by="test",
    )
    db.session.commit()
    return member


@pytest.fixture
def env(_isolated_app):
    owner = _user("ow")
    org = _workspace(owner)
    other_org = _workspace(owner)
    db.session.commit()
    return {"owner": owner, "org": org, "other_org": other_org}


class TestCanAccessWorkspace:
    def test_owner_has_access(self, env):
        from services.workspace_access import can_access_workspace

        assert can_access_workspace(env["owner"], env["org"]) is True

    def test_active_member_has_access(self, env):
        from services.workspace_access import can_access_workspace

        user = _user("mb")
        _member(env["org"], user, "member")
        assert can_access_workspace(user, env["org"]) is True

    def test_viewer_has_access(self, env):
        from services.workspace_access import can_access_workspace

        user = _user("vw")
        _member(env["org"], user, "viewer")
        assert can_access_workspace(user, env["org"]) is True

    def test_outside_user_denied(self, env):
        from services.workspace_access import can_access_workspace

        stranger = _user("st")
        db.session.commit()
        assert can_access_workspace(stranger, env["org"]) is False

    def test_removed_member_denied(self, env):
        from services.workspace_access import can_access_workspace

        user = _user("rm")
        member = _member(env["org"], user, "member")
        member.status = OrganizationMemberStatus.REMOVED
        db.session.commit()
        assert can_access_workspace(user, env["org"]) is False

    def test_none_inputs_denied(self, env):
        from services.workspace_access import can_access_workspace

        assert can_access_workspace(None, env["org"]) is False
        assert can_access_workspace(env["owner"], None) is False


class TestCanManageWorkspace:
    def test_owner_can_manage(self, env):
        from services.workspace_access import can_manage_workspace

        assert can_manage_workspace(env["owner"], env["org"]) is True

    def test_admin_can_manage(self, env):
        from services.workspace_access import can_manage_workspace

        admin = _user("ad")
        _member(env["org"], admin, "admin")
        assert can_manage_workspace(admin, env["org"]) is True

    def test_member_cannot_manage(self, env):
        from services.workspace_access import can_manage_workspace

        user = _user("mb")
        _member(env["org"], user, "member")
        assert can_manage_workspace(user, env["org"]) is False

    def test_viewer_cannot_manage(self, env):
        from services.workspace_access import can_manage_workspace

        user = _user("vw")
        _member(env["org"], user, "viewer")
        assert can_manage_workspace(user, env["org"]) is False

    def test_stranger_cannot_manage(self, env):
        from services.workspace_access import can_manage_workspace

        stranger = _user("st")
        db.session.commit()
        assert can_manage_workspace(stranger, env["org"]) is False

    def test_none_inputs_cannot_manage(self, env):
        from services.workspace_access import can_manage_workspace

        assert can_manage_workspace(None, env["org"]) is False
        assert can_manage_workspace(env["owner"], None) is False

    def test_get_workspace_role_mapping(self, env):
        from services.workspace_access import get_workspace_role

        admin = _user("ad")
        _member(env["org"], admin, "admin")
        stranger = _user("st")
        db.session.commit()

        assert get_workspace_role(env["owner"], env["org"]) == "owner"
        assert get_workspace_role(admin, env["org"]) == "admin"
        assert get_workspace_role(stranger, env["org"]) is None


class TestApiLayerDelegates:
    """api/agent_common 的 ensure_* 只翻译布尔结果。"""

    def test_ensure_workspace_access_delegates(self, env, monkeypatch):
        from api import agent_common

        calls = []

        def fake_can_access(user, workspace):
            calls.append((user, workspace))
            return False

        monkeypatch.setattr(
            "services.workspace_access.can_access_workspace", fake_can_access
        )
        response = agent_common.ensure_workspace_access(env["owner"], env["org"])
        assert response is not None
        assert calls == [(env["owner"], env["org"])]

    def test_ensure_workspace_manage_access_delegates(self, env, monkeypatch):
        from api import agent_common

        calls = []

        def fake_can_manage(user, workspace):
            calls.append((user, workspace))
            return True

        monkeypatch.setattr(
            "services.workspace_access.can_manage_workspace", fake_can_manage
        )
        assert agent_common.ensure_workspace_manage_access(
            env["owner"], env["org"]
        ) is None
        assert len(calls) == 1

    def test_api_layer_has_no_inline_org_role_literal(self):
        """api/agent_common.py 里不应再出现 role in {'owner','admin'} 这种字面量。"""
        from pathlib import Path

        source = Path("api/agent_common.py").read_text(encoding="utf-8")
        assert "role in {'owner', 'admin'}" not in source
        assert "get_organization_role" not in source

    def test_governance_approval_uses_service(self):
        """交互审批路由的管理判定同样走 services，不再自带角色字面量。"""
        from pathlib import Path

        source = Path("api/agent_interaction_governance.py").read_text(encoding="utf-8")
        assert "can_manage_workspace" in source
        assert "{'owner', 'admin'}" not in source
