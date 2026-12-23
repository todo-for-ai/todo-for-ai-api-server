"""项目扩展数据模型测试：技术栈 / CLAUDE.md / 多环境多 URL / 飞书群关联。"""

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
        "JWT_SECRET_KEY": "project-profile-fixed-secret",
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


@pytest.fixture
def auth(_isolated_app):
    from models import User, db

    user = User(
        username=f"puser_{uuid.uuid4().hex[:8]}",
        email=f"puser_{uuid.uuid4().hex[:8]}@t.io",
    )
    user.password_hash = "x"
    db.session.add(user)
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return {
        "user": user,
        "headers": {"Authorization": f"Bearer {token}"},
    }


def _payload(name="Profile Project", **overrides):
    data = {"name": name}
    data.update(overrides)
    return data


class TestProjectProfileFields:
    def test_create_project_with_expanded_profile_fields(self, client, auth):
        resp = client.post(
            f"{BASE_URL}/projects",
            headers=auth["headers"],
            json=_payload(
                name="Profile Project A",
                description="desc",
                github_url="https://github.com/acme/profile",
                project_context="project context",
                tech_stack=["Python", "Flask", "Python", "React"],
                claude_md="# CLAUDE.md\n- use pytest",
                feishu_group_linked=True,
                feishu_chat_id="oc_123abc",
                feishu_group_name="研发群",
                urls=[
                    {
                        "environment": "test",
                        "label": "Web",
                        "url": "https://test.example.com",
                        "is_primary": True,
                    },
                    {
                        "environment": "test",
                        "label": "API",
                        "url": "https://api-test.example.com",
                        "description": "测试 API",
                        "is_primary": False,
                    },
                    {
                        "environment": "pre",
                        "label": "Web",
                        "url": "https://pre.example.com",
                    },
                    {
                        "environment": "prod",
                        "label": "Web",
                        "url": "https://www.example.com",
                        "is_primary": True,
                    },
                    {
                        "environment": "prod",
                        "label": "备用",
                        "url": "https://www2.example.com",
                        "is_primary": False,
                    },
                    {
                        "environment": "local",
                        "label": "本地",
                        "url": "http://localhost:3000",
                        "is_primary": True,
                    },
                ],
            ),
        )
        assert resp.status_code == 201, resp.get_json()
        data = resp.get_json()["data"]
        project_id = data["id"]

        assert data["tech_stack"] == ["Python", "Flask", "React"]
        assert data["claude_md"] == "# CLAUDE.md\n- use pytest"
        assert data["feishu_group_linked"] is True
        assert data["feishu_chat_id"] == "oc_123abc"
        assert data["feishu_group_name"] == "研发群"
        assert data["github_url"] == "https://github.com/acme/profile"
        assert len(data["urls"]) == 6
        assert sum(1 for u in data["urls"] if u["environment"] == "test") == 2
        assert sum(1 for u in data["urls"] if u["environment"] == "prod") == 2
        assert data["local_url"] == "http://localhost:3000"
        assert data["production_url"] == "https://www.example.com"

        get_resp = client.get(f"{BASE_URL}/projects/{project_id}", headers=auth["headers"])
        assert get_resp.status_code == 200
        got = get_resp.get_json()["data"]
        assert got["tech_stack"] == ["Python", "Flask", "React"]
        assert got["claude_md"] == "# CLAUDE.md\n- use pytest"
        assert len(got["urls"]) == 6

        from models import ProjectUrl
        assert ProjectUrl.query.filter_by(project_id=project_id, environment="test").count() == 2

    def test_create_with_legacy_urls_synthesizes_project_urls(self, client, auth):
        resp = client.post(
            f"{BASE_URL}/projects",
            headers=auth["headers"],
            json=_payload(
                name="Legacy URL Project",
                local_url="http://localhost:50111",
                production_url="https://legacy.example.com",
            ),
        )
        assert resp.status_code == 201, resp.get_json()
        data = resp.get_json()["data"]
        by_env = {u["environment"]: u for u in data["urls"]}
        assert set(by_env) == {"local", "prod"}
        assert by_env["local"]["url"] == "http://localhost:50111"
        assert by_env["prod"]["url"] == "https://legacy.example.com"
        assert data["local_url"] == "http://localhost:50111"
        assert data["production_url"] == "https://legacy.example.com"

    def test_update_project_profile_and_replace_urls(self, client, auth):
        create_resp = client.post(
            f"{BASE_URL}/projects",
            headers=auth["headers"],
            json=_payload(
                name="Update Profile Project",
                tech_stack=["Python"],
                urls=[
                    {"environment": "test", "label": "Old", "url": "https://old-test.example.com"},
                    {"environment": "test", "label": "Old 2", "url": "https://old-test2.example.com"},
                ],
            ),
        )
        assert create_resp.status_code == 201
        project_id = create_resp.get_json()["data"]["id"]

        update_resp = client.put(
            f"{BASE_URL}/projects/{project_id}",
            headers=auth["headers"],
            json={
                "tech_stack": ["Go", "Rust", "Go"],
                "claude_md": "new claude md",
                "feishu_group_linked": True,
                "feishu_chat_id": "oc_new",
                "feishu_group_name": "新群",
                "urls": [
                    {"environment": "test", "label": "New Web", "url": "https://new-test.example.com"},
                    {"environment": "prod", "label": "Prod", "url": "https://prod.example.com", "is_primary": True},
                    {"environment": "staging", "label": "预发", "url": "https://stage.example.com"},
                ],
            },
        )
        assert update_resp.status_code == 200, update_resp.get_json()
        data = update_resp.get_json()["data"]
        assert data["tech_stack"] == ["Go", "Rust"]
        assert data["claude_md"] == "new claude md"
        assert data["feishu_group_linked"] is True
        assert data["feishu_chat_id"] == "oc_new"
        assert data["feishu_group_name"] == "新群"
        assert sorted(u["url"] for u in data["urls"]) == sorted([
            "https://new-test.example.com",
            "https://prod.example.com",
            "https://stage.example.com",
        ])
        # staging 归一为 pre
        assert any(u["environment"] == "pre" for u in data["urls"])
        assert data["local_url"] == ""
        assert data["production_url"] == "https://prod.example.com"

        from models import ProjectUrl
        assert ProjectUrl.query.filter_by(project_id=project_id).count() == 3
        assert ProjectUrl.query.filter_by(
            project_id=project_id, url="https://old-test.example.com"
        ).first() is None

    def test_update_with_legacy_fields_keeps_project_urls_synced(self, client, auth):
        create_resp = client.post(
            f"{BASE_URL}/projects",
            headers=auth["headers"],
            json=_payload(
                name="Legacy Update Project",
                local_url="http://localhost:3000",
                production_url="https://prod.example.com",
            ),
        )
        project_id = create_resp.get_json()["data"]["id"]

        update_resp = client.put(
            f"{BASE_URL}/projects/{project_id}",
            headers=auth["headers"],
            json={"local_url": "http://localhost:4000", "production_url": ""},
        )
        assert update_resp.status_code == 200, update_resp.get_json()
        data = update_resp.get_json()["data"]
        assert data["local_url"] == "http://localhost:4000"
        assert data["production_url"] == ""
        assert len(data["urls"]) == 1
        assert data["urls"][0]["environment"] == "local"
        assert data["urls"][0]["url"] == "http://localhost:4000"

    def test_rejects_invalid_profile_fields(self, client, auth):
        cases = [
            {"tech_stack": "Python"},
            {"tech_stack": [123]},
            {"urls": "https://example.com"},
            {"urls": [{"environment": "unknown", "url": "https://example.com"}]},
            {"urls": [{"environment": "test", "url": "ftp://example.com"}]},
            {"urls": [{"environment": "test", "url": "not-a-url"}]},
            {"feishu_group_linked": "maybe"},
            {"feishu_chat_id": "x" * 129},
        ]
        for index, extra in enumerate(cases):
            resp = client.post(
                f"{BASE_URL}/projects",
                headers=auth["headers"],
                json=_payload(name=f"Invalid Project {index}", **extra),
            )
            assert resp.status_code == 400, (extra, resp.get_json())
            assert resp.get_json()["error_details"]["code"] == "INVALID_PROJECT_FIELD"

    def test_invalid_update_leaves_project_urls_unchanged(self, client, auth):
        create_resp = client.post(
            f"{BASE_URL}/projects",
            headers=auth["headers"],
            json=_payload(
                name="Stable Project",
                urls=[{"environment": "test", "url": "https://stable.example.com"}],
            ),
        )
        project_id = create_resp.get_json()["data"]["id"]

        update_resp = client.put(
            f"{BASE_URL}/projects/{project_id}",
            headers=auth["headers"],
            json={
                "tech_stack": ["Python"],
                "urls": [{"environment": "test", "url": "bad-url"}],
            },
        )
        assert update_resp.status_code == 400
        assert update_resp.get_json()["error_details"]["code"] == "INVALID_PROJECT_FIELD"

        get_resp = client.get(f"{BASE_URL}/projects/{project_id}", headers=auth["headers"])
        data = get_resp.get_json()["data"]
        assert len(data["urls"]) == 1
        assert data["urls"][0]["url"] == "https://stable.example.com"
        assert data["tech_stack"] == []


def test_migration_adds_project_profile_fields_and_backfills_urls():
    from sqlalchemy import create_engine, text
    from migrations.add_project_profile_fields import upgrade

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE projects ("
            "id INTEGER PRIMARY KEY, name VARCHAR(255), "
            "local_url VARCHAR(500), production_url VARCHAR(500))"
        ))
        conn.execute(text(
            "INSERT INTO projects (id, name, local_url, production_url) VALUES "
            "(1, 'Legacy', 'http://localhost:3000', 'https://prod.example.com')"
        ))
        upgrade(conn)
        upgrade(conn)  # 幂等

        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(projects)"))}
        assert {
            "tech_stack", "claude_md", "feishu_group_linked",
            "feishu_chat_id", "feishu_group_name",
        }.issubset(columns)
        rows = conn.execute(text(
            "SELECT project_id, environment, url, is_primary "
            "FROM project_urls ORDER BY environment"
        )).fetchall()
        assert len(rows) == 2
        assert tuple(rows[0]) == (1, "local", "http://localhost:3000", 1)
        assert tuple(rows[1]) == (1, "prod", "https://prod.example.com", 1)
