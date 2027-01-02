"""组织成员角色单一真相：role_bindings → member.role 派生。

覆盖三件事：
1. 绑定自定义（非系统）角色后，``member.role`` 仍回退 ``member``，不抛错；
2. 绑定 admin 系统角色后，``member.role`` 变为 ``admin``；
3. 成员的创建/复活只有一个入口 ``_create_member_with_roles``，它不接受 ``role``
   参数，所以任何调用点都无法再绕过 role_bindings 直写枚举。

设计依据：docs/design/2027-01-02-role-model-redesign.md 第四节。
"""

import inspect
import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Organization,
    OrganizationMember,
    OrganizationMemberRole,
    OrganizationMemberStatus,
    OrganizationRole,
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


@pytest.fixture
def client(_isolated_app):
    return _isolated_app.test_client()


BASE_URL = "/todo-for-ai/api/v1"


def _make_user(prefix="u"):
    user = User(
        username=f"{prefix}_{uuid.uuid4().hex[:8]}",
        email=f"{prefix}_{uuid.uuid4().hex[:8]}@t.io",
    )
    db.session.add(user)
    db.session.flush()
    return user


def _make_org(owner):
    org = Organization(
        owner_id=owner.id,
        name=f"org_{uuid.uuid4().hex[:6]}",
        slug=f"slug_{uuid.uuid4().hex[:10]}",
    )
    db.session.add(org)
    db.session.flush()
    return org


def _headers_for(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _seed_system_roles(org):
    from api.organizations.shared import _ensure_system_roles

    _ensure_system_roles(org.id)
    return {
        row.key: row
        for row in OrganizationRoleDefinition.query.filter_by(
            organization_id=org.id
        ).all()
    }


def _make_custom_role(org, key=None):
    role = OrganizationRoleDefinition(
        organization_id=org.id,
        key=key or f"custom_{uuid.uuid4().hex[:6]}",
        name=f"自定义角色 {uuid.uuid4().hex[:4]}",
        is_system=False,
        is_active=True,
    )
    db.session.add(role)
    db.session.flush()
    return role


def _refresh(member):
    db.session.commit()
    db.session.expire_all()
    return db.session.get(OrganizationMember, member.id)


class TestCustomRoleFallback:
    """自定义角色不参与主角色推导，member.role 回退 member。"""

    def test_custom_role_binding_keeps_member_fallback(self, _isolated_app):
        from api.organizations.shared import _replace_member_roles

        owner = _make_user("ow")
        org = _make_org(owner)
        # 系统角色必须存在：否则回退路径不成立，测不到「有系统角色但未绑定」
        roles = _seed_system_roles(org)
        custom = _make_custom_role(org)

        member = OrganizationMember(
            organization_id=org.id,
            user_id=_make_user("mb").id,
            status=OrganizationMemberStatus.ACTIVE,
        )
        db.session.add(member)
        db.session.flush()

        _replace_member_roles(member, [custom.id])

        keys = {
            row.role.key
            for row in OrganizationMemberRole.query.filter_by(member_id=member.id)
        }
        assert keys == {custom.key}

        refreshed = _refresh(member)
        assert refreshed.role == OrganizationRole.MEMBER

    def test_custom_role_and_system_viewer_keeps_viewer(self, _isolated_app):
        """自定义角色与 viewer 并存时，主角色取系统角色里的最高优先级 viewer。"""
        from api.organizations.shared import _replace_member_roles

        owner = _make_user("ow")
        org = _make_org(owner)
        roles = _seed_system_roles(org)
        custom = _make_custom_role(org)

        member = OrganizationMember(
            organization_id=org.id,
            user_id=_make_user("mb").id,
            status=OrganizationMemberStatus.ACTIVE,
        )
        db.session.add(member)
        db.session.flush()

        _replace_member_roles(member, [custom.id, roles["viewer"].id])

        refreshed = _refresh(member)
        assert refreshed.role == OrganizationRole.VIEWER


class TestSystemRolePromotion:
    """系统角色绑定驱动 member.role 变化。"""

    def test_admin_system_role_binding_promotes_to_admin(self, _isolated_app):
        from api.organizations.shared import _replace_member_roles

        owner = _make_user("ow")
        org = _make_org(owner)
        roles = _seed_system_roles(org)

        member = OrganizationMember(
            organization_id=org.id,
            user_id=_make_user("mb").id,
            status=OrganizationMemberStatus.ACTIVE,
        )
        db.session.add(member)
        db.session.flush()
        assert member.role == OrganizationRole.MEMBER

        _replace_member_roles(member, [roles["admin"].id])

        refreshed = _refresh(member)
        assert refreshed.role == OrganizationRole.ADMIN

    def test_viewer_and_admin_binding_admin_wins(self, _isolated_app):
        from api.organizations.shared import _replace_member_roles

        owner = _make_user("ow")
        org = _make_org(owner)
        roles = _seed_system_roles(org)

        member = OrganizationMember(
            organization_id=org.id,
            user_id=_make_user("mb").id,
            status=OrganizationMemberStatus.ACTIVE,
        )
        db.session.add(member)
        db.session.flush()

        _replace_member_roles(member, [roles["viewer"].id, roles["admin"].id])

        refreshed = _refresh(member)
        assert refreshed.role == OrganizationRole.ADMIN

    def test_clearing_bindings_falls_back_to_member(self, _isolated_app):
        from api.organizations.shared import _replace_member_roles

        owner = _make_user("ow")
        org = _make_org(owner)
        roles = _seed_system_roles(org)

        member = OrganizationMember(
            organization_id=org.id,
            user_id=_make_user("mb").id,
            status=OrganizationMemberStatus.ACTIVE,
        )
        db.session.add(member)
        db.session.flush()

        _replace_member_roles(member, [roles["admin"].id])
        _replace_member_roles(member, [])

        refreshed = _refresh(member)
        assert refreshed.role == OrganizationRole.MEMBER
        assert OrganizationMemberRole.query.filter_by(member_id=member.id).count() == 0


class TestSingleCreationEntry:
    """成员创建只有一个入口，且该入口不接受 role 参数。"""

    def test_create_helper_has_no_role_parameter(self):
        from api.organizations.shared import _create_member_with_roles

        params = inspect.signature(_create_member_with_roles).parameters
        assert "role" not in params, "成员创建入口不得接受 role 直写枚举"

    def test_invite_with_custom_role_only_keeps_member_cache(self, client):
        """邀请接口传自定义角色：绑定写入，member.role 仍是 member。"""
        owner = _make_user("ow")
        org = _make_org(owner)
        data = {"email": _make_user("mb").email}
        # 先建好自定义角色（邀请接口只认已存在的角色 id）
        _seed_system_roles(org)
        custom = _make_custom_role(org)
        db.session.commit()
        data["role_ids"] = [custom.id]

        resp = client.post(
            f"{BASE_URL}/organizations/{org.id}/members/invite",
            json=data,
            headers=_headers_for(owner),
        )
        assert resp.status_code in (200, 201), resp.get_data(as_text=True)
        payload = resp.get_json()["data"]
        assert payload["role"] == "member"

        db.session.expire_all()
        member = OrganizationMember.query.filter_by(
            organization_id=org.id
        ).first()
        assert member.role == OrganizationRole.MEMBER
        assert {
            row.role.key
            for row in OrganizationMemberRole.query.filter_by(member_id=member.id)
        } == {custom.key}

    def test_invite_with_admin_role_system_promotes_cache(self, client):
        owner = _make_user("ow")
        org = _make_org(owner)
        _seed_system_roles(org)
        roles = {
            row.key: row
            for row in OrganizationRoleDefinition.query.filter_by(
                organization_id=org.id
            ).all()
        }
        db.session.commit()

        resp = client.post(
            f"{BASE_URL}/organizations/{org.id}/members/invite",
            json={"email": _make_user("mb").email, "role": "admin"},
            headers=_headers_for(owner),
        )
        assert resp.status_code in (200, 201), resp.get_data(as_text=True)
        payload = resp.get_json()["data"]
        assert payload["role"] == "admin"

        db.session.expire_all()
        member = OrganizationMember.query.filter_by(
            organization_id=org.id
        ).first()
        assert member.role == OrganizationRole.ADMIN
        assert OrganizationMemberRole.query.filter_by(
            member_id=member.id, role_id=roles["admin"].id
        ).count() == 1

    def test_create_organization_seeds_owner_binding(self, client):
        """创建组织时 owner 的 role 同样由绑定派生（不再裸写 OWNER 枚举）。"""
        owner = _make_user("ow")
        db.session.commit()

        resp = client.post(
            f"{BASE_URL}/organizations",
            json={"name": f"新组织 {uuid.uuid4().hex[:6]}",
                  "slug": f"new-{uuid.uuid4().hex[:8]}"},
            headers=_headers_for(owner),
        )
        assert resp.status_code in (200, 201), resp.get_data(as_text=True)
        org_payload = resp.get_json()["data"]

        db.session.expire_all()
        member = OrganizationMember.query.filter_by(
            organization_id=org_payload["id"], user_id=owner.id
        ).first()
        assert member is not None
        assert member.role == OrganizationRole.OWNER
        bindings = OrganizationMemberRole.query.filter_by(member_id=member.id).all()
        assert [row.role.key for row in bindings] == ["owner"]
