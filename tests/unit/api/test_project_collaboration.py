"""多用户项目协作与新增项目字段测试。"""

import uuid

import pytest
from flask_jwt_extended import create_access_token


BASE_URL = "/todo-for-ai/api/v1"


@pytest.fixture(scope="function", autouse=True)
def _isolated_app():
    from app import create_app
    from models import db

    app = create_app("testing")
    app.config.update({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {},
        "JWT_SECRET_KEY": "project-collaboration-fixed-secret",
        "WTF_CSRF_ENABLED": False,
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


def _make_user(username_prefix="u"):
    from models import User, db

    suffix = uuid.uuid4().hex[:8]
    user = User(
        username=f"{username_prefix}_{suffix}",
        email=f"{username_prefix}_{suffix}@t.io",
    )
    user.password_hash = "x"
    db.session.add(user)
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return {
        "user": user,
        "headers": {"Authorization": f"Bearer {token}"},
    }


@pytest.fixture
def owner():
    return _make_user("owner")


@pytest.fixture
def alice():
    return _make_user("alice")


@pytest.fixture
def bob():
    return _make_user("bob")


def _create_project(client, owner_headers, name="Collab Project", **overrides):
    payload = {"name": name}
    payload.update(overrides)
    resp = client.post(f"{BASE_URL}/projects", headers=owner_headers, json=payload)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["data"]


def _invite(client, owner_headers, project_id, email, role="member"):
    resp = client.post(
        f"{BASE_URL}/projects/{project_id}/members/invite",
        headers=owner_headers,
        json={"email": email, "role": role},
    )
    return resp



def _listed_projects(client, headers):
    resp = client.get(f"{BASE_URL}/projects", headers=headers)
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    return data.get("items") or data.get("projects") or []


class TestProjectFields:
    def test_create_project_with_tags_default_branch_and_owner_summary(
        self, client, owner
    ):
        data = _create_project(
            client,
            owner["headers"],
            name="Fields Project",
            tags=[" Backend ", "AI", "Backend"],
            default_branch="develop",
        )
        assert data["tags"] == ["Backend", "AI"]
        assert data["default_branch"] == "develop"
        assert data["member_count"] == 1
        assert data["owner"]["id"] == owner["user"].id
        assert data["owner"]["username"] == owner["user"].username

        got = client.get(
            f"{BASE_URL}/projects/{data['id']}", headers=owner["headers"]
        ).get_json()["data"]
        assert got["tags"] == ["Backend", "AI"]
        assert got["default_branch"] == "develop"
        assert got["member_count"] == 1

    def test_update_tags_and_default_branch(self, client, owner):
        project = _create_project(client, owner["headers"])
        assert project["default_branch"] == "main"
        assert project["tags"] == []

        resp = client.put(
            f"{BASE_URL}/projects/{project['id']}",
            headers=owner["headers"],
            json={"tags": ["Python", "Flask"], "default_branch": "release/1.0"},
        )
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert data["tags"] == ["Python", "Flask"]
        assert data["default_branch"] == "release/1.0"

    @pytest.mark.parametrize("bad_branch", ["bad branch", "/main", "main/", "a..b", 123])
    def test_invalid_default_branch_rejected(self, client, owner, bad_branch):
        resp = client.post(
            f"{BASE_URL}/projects",
            headers=owner["headers"],
            json={"name": "Bad Branch", "default_branch": bad_branch},
        )
        assert resp.status_code == 400, resp.get_json()

    @pytest.mark.parametrize("bad_tags", ["not-a-list", [1, 2], ["x" * 65]])
    def test_invalid_tags_rejected(self, client, owner, bad_tags):
        resp = client.post(
            f"{BASE_URL}/projects",
            headers=owner["headers"],
            json={"name": "Bad Tags", "tags": bad_tags},
        )
        assert resp.status_code == 400, resp.get_json()


class TestProjectMembership:
    def test_owner_is_listed_and_member_count_updates(self, client, owner, alice):
        project = _create_project(client, owner["headers"])
        pid = project["id"]

        resp = client.get(f"{BASE_URL}/projects/{pid}/members", headers=owner["headers"])
        assert resp.status_code == 200
        body = resp.get_json()["data"]
        assert body["member_count"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["role"] == "owner"
        assert body["items"][0]["user_id"] == owner["user"].id

        invite = _invite(client, owner["headers"], pid, alice["user"].email, "maintainer")
        assert invite.status_code == 200, invite.get_json()
        assert invite.get_json()["data"]["role"] == "maintainer"

        body = client.get(
            f"{BASE_URL}/projects/{pid}/members", headers=owner["headers"]
        ).get_json()["data"]
        assert body["member_count"] == 2
        assert {i["role"] for i in body["items"]} == {"owner", "maintainer"}

        got = client.get(f"{BASE_URL}/projects/{pid}", headers=alice["headers"]).get_json()["data"]
        assert got["member_count"] == 2
        assert got["current_user_role"] == "maintainer"

    def test_member_can_access_shared_project_and_sees_it_in_list(
        self, client, owner, alice
    ):
        project = _create_project(client, owner["headers"])
        pid = project["id"]

        before = client.get(
            f"{BASE_URL}/projects/{pid}", headers=alice["headers"]
        )
        assert before.status_code == 403

        assert _invite(client, owner["headers"], pid, alice["user"].email, "member").status_code == 200

        got = client.get(f"{BASE_URL}/projects/{pid}", headers=alice["headers"])
        assert got.status_code == 200
        assert got.get_json()["data"]["id"] == pid

        ids = [p["id"] for p in _listed_projects(client, alice["headers"])]
        assert pid in ids

        # viewer/普通成员不能修改项目设置
        update = client.put(
            f"{BASE_URL}/projects/{pid}",
            headers=alice["headers"],
            json={"description": "hacked"},
        )
        assert update.status_code == 403

    def test_maintainer_and_admin_permission_boundaries(
        self, client, owner, alice, bob
    ):
        project = _create_project(client, owner["headers"])
        pid = project["id"]

        # owner 设置 alice 为 maintainer，bob 为 admin
        assert _invite(client, owner["headers"], pid, alice["user"].email, "maintainer").status_code == 200
        assert _invite(client, owner["headers"], pid, bob["user"].email, "admin").status_code == 200

        # maintainer 可以邀请普通成员，但不能邀请 maintainer / admin
        extra = _make_user("extra")
        assert _invite(client, alice["headers"], pid, extra["user"].email, "viewer").status_code == 200
        assert _invite(client, alice["headers"], pid, _make_user("x1")["user"].email, "maintainer").status_code == 403
        assert _invite(client, alice["headers"], pid, _make_user("x2")["user"].email, "admin").status_code == 403

        # admin 可以邀请 maintainer，但不能邀请 admin 或 owner
        target = _make_user("target")
        assert _invite(client, bob["headers"], pid, target["user"].email, "maintainer").status_code == 200
        assert _invite(client, bob["headers"], pid, _make_user("x3")["user"].email, "admin").status_code == 403
        assert _invite(client, bob["headers"], pid, _make_user("x4")["user"].email, "owner").status_code == 400

        # admin 可以修改 maintainer 角色，但不能提升为 admin（同级）或降级/修改另一个 admin
        upd = client.put(
            f"{BASE_URL}/projects/{pid}/members/{target['user'].id}",
            headers=bob["headers"],
            json={"role": "member"},
        )
        assert upd.status_code == 200, upd.get_json()
        assert upd.get_json()["data"]["role"] == "member"

        other_admin = _make_user("admin2")
        assert _invite(client, owner["headers"], pid, other_admin["user"].email, "admin").status_code == 200
        upd2 = client.put(
            f"{BASE_URL}/projects/{pid}/members/{other_admin['user'].id}",
            headers=bob["headers"],
            json={"role": "member"},
        )
        assert upd2.status_code == 403

    def test_cannot_self_promote_modify_owner_or_assign_owner(
        self, client, owner, alice
    ):
        project = _create_project(client, owner["headers"])
        pid = project["id"]
        assert _invite(client, owner["headers"], pid, alice["user"].email, "member").status_code == 200

        # 普通成员无管理权限
        assert client.post(
            f"{BASE_URL}/projects/{pid}/members/invite",
            headers=alice["headers"],
            json={"email": owner["user"].email, "role": "member"},
        ).status_code == 403

        # 普通成员不能修改自己的成员记录
        self_update = client.put(
            f"{BASE_URL}/projects/{pid}/members/{alice['user'].id}",
            headers=alice["headers"],
            json={"role": "admin"},
        )
        assert self_update.status_code == 403

        # owner 不能被修改/移除
        owner_update = client.put(
            f"{BASE_URL}/projects/{pid}/members/{owner['user'].id}",
            headers=owner["headers"],
            json={"role": "member"},
        )
        assert owner_update.status_code == 400
        owner_remove = client.delete(
            f"{BASE_URL}/projects/{pid}/members/{owner['user'].id}",
            headers=owner["headers"],
        )
        assert owner_remove.status_code == 400

        # 任何角色都不能通过 API 指派 owner
        assign_owner = client.put(
            f"{BASE_URL}/projects/{pid}/members/{alice['user'].id}",
            headers=owner["headers"],
            json={"role": "owner"},
        )
        assert assign_owner.status_code == 400

    def test_admin_cannot_self_promote_or_manage_owner(
        self, client, owner, alice
    ):
        project = _create_project(client, owner["headers"])
        pid = project["id"]
        assert _invite(client, owner["headers"], pid, alice["user"].email, "admin").status_code == 200

        # admin 不能改自己的角色，也不能动 owner
        self_resp = client.put(
            f"{BASE_URL}/projects/{pid}/members/{alice['user'].id}",
            headers=alice["headers"],
            json={"role": "owner"},
        )
        assert self_resp.status_code == 400
        owner_resp = client.delete(
            f"{BASE_URL}/projects/{pid}/members/{owner['user'].id}",
            headers=alice["headers"],
        )
        assert owner_resp.status_code == 400

        # admin 可以修改低权限成员
        bob = _make_user("bob2")
        assert _invite(client, owner["headers"], pid, bob["user"].email, "member").status_code == 200
        upd = client.put(
            f"{BASE_URL}/projects/{pid}/members/{bob['user'].id}",
            headers=alice["headers"],
            json={"role": "viewer"},
        )
        assert upd.status_code == 200

    def test_removed_and_invited_status_revoke_access(self, client, owner, alice):
        project = _create_project(client, owner["headers"])
        pid = project["id"]
        assert _invite(client, owner["headers"], pid, alice["user"].email, "member").status_code == 200

        # 预热缓存：成员可见项目
        assert pid in [p["id"] for p in _listed_projects(client, alice["headers"])]

        # 设为 invited（尚未接受）后不应再授予权限
        invited = client.put(
            f"{BASE_URL}/projects/{pid}/members/{alice['user'].id}",
            headers=owner["headers"],
            json={"status": "invited"},
        )
        assert invited.status_code == 200
        assert client.get(f"{BASE_URL}/projects/{pid}", headers=alice["headers"]).status_code == 403
        assert pid not in [p["id"] for p in _listed_projects(client, alice["headers"])]

        # 恢复 active 后再次可见
        active = client.put(
            f"{BASE_URL}/projects/{pid}/members/{alice['user'].id}",
            headers=owner["headers"],
            json={"status": "active"},
        )
        assert active.status_code == 200
        assert client.get(f"{BASE_URL}/projects/{pid}", headers=alice["headers"]).status_code == 200

        # 移除后访问与列表缓存都失效
        rm = client.delete(
            f"{BASE_URL}/projects/{pid}/members/{alice['user'].id}",
            headers=owner["headers"],
        )
        assert rm.status_code == 200
        assert client.get(f"{BASE_URL}/projects/{pid}", headers=alice["headers"]).status_code == 403
        assert pid not in [p["id"] for p in _listed_projects(client, alice["headers"])]

        members = client.get(
            f"{BASE_URL}/projects/{pid}/members", headers=owner["headers"]
        ).get_json()["data"]
        assert members["member_count"] == 1
        assert [i["role"] for i in members["items"]] == ["owner"]

    def test_legacy_project_without_member_row_handles_owner(self, client, owner):
        from models import Project, db

        legacy = Project.create(
            name="Legacy Owner Project",
            description="legacy",
            owner_id=owner["user"].id,
            created_by=owner["user"].email,
        )
        db.session.commit()

        resp = client.get(
            f"{BASE_URL}/projects/{legacy.id}/members", headers=owner["headers"]
        )
        assert resp.status_code == 200
        body = resp.get_json()["data"]
        assert body["member_count"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["role"] == "owner"
        assert body["items"][0]["user_id"] == owner["user"].id

    def test_mcp_project_tools_include_shared_projects(self, client, owner, alice, _isolated_app):
        from flask import g
        from api.mcp.handlers.project_tools import get_project_info, list_user_projects

        project = _create_project(
            client, owner["headers"], name="Shared MCP Project", tags=["mcp"],
            default_branch="dev",
        )
        pid = project["id"]
        assert _invite(client, owner["headers"], pid, alice["user"].email, "member").status_code == 200

        with _isolated_app.test_request_context():
            g.current_user = alice["user"]
            listed = list_user_projects({})
            assert "projects" in listed
            mcp_project = next(p for p in listed["projects"] if p["id"] == pid)
            assert mcp_project["tags"] == ["mcp"]
            assert mcp_project["default_branch"] == "dev"
            assert mcp_project["member_count"] == 2
            assert mcp_project["owner"]["id"] == owner["user"].id

            info = get_project_info({"project_id": pid})
            assert info["id"] == pid
            assert info["tags"] == ["mcp"]
            assert info["member_count"] == 2

    def test_legacy_agents_member_routes_respect_rank_and_status(self, client, owner, alice):
        project = _create_project(client, owner["headers"])
        pid = project["id"]
        legacy_url = f"{BASE_URL}/agents/projects/{pid}/members"

        # 旧路由新增成员：修复 accepted_at 参数问题，且不允许 owner 角色
        add = client.post(
            legacy_url,
            headers=owner["headers"],
            json={"user_id": alice["user"].id, "role": "member"},
        )
        assert add.status_code == 201, add.get_json()
        member_id = add.get_json()["data"]["id"]

        # 旧列表包含 owner 与成员
        listed = client.get(legacy_url, headers=owner["headers"])
        assert listed.status_code == 200
        assert {i["role"] for i in listed.get_json()["data"]} == {"owner", "member"}

        # 普通成员不能管理，且不能提升为 owner
        assert client.post(
            legacy_url,
            headers=alice["headers"],
            json={"user_id": owner["user"].id, "role": "member"},
        ).status_code == 403
        assert client.put(
            f"{legacy_url}/{member_id}",
            headers=owner["headers"],
            json={"role": "owner"},
        ).status_code == 400

        # 移除后旧列表不再包含该成员
        rm = client.delete(f"{legacy_url}/{member_id}", headers=owner["headers"])
        assert rm.status_code == 200
        listed = client.get(legacy_url, headers=owner["headers"]).get_json()["data"]
        assert [i["role"] for i in listed] == ["owner"]


class TestCollaborationMigration:
    def test_migration_adds_tags_and_default_branch(self):
        import sqlalchemy as sa
        from sqlalchemy import text

        from migrations.add_project_collaboration_fields import upgrade

        engine = sa.create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE projects ("
                "id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, "
                "created_at DATETIME, updated_at DATETIME)"
            ))
            conn.execute(text(
                "INSERT INTO projects (id, name) VALUES (1, 'existing')"
            ))
            upgrade(conn)
            upgrade(conn)  # 幂等

            cols = {r[1] for r in conn.execute(text("PRAGMA table_info(projects)")).fetchall()}
            assert {"tags", "default_branch"}.issubset(cols)
            row = conn.execute(text(
                "SELECT tags, default_branch FROM projects WHERE id = 1"
            )).fetchone()
            assert row[0] is None
            assert row[1] == "main"
