"""connector 入站 → 自动干活派发的接线测试。

背景：`auto_assign_task` 原本只在 REST 建任务等四处被调用，经 connector（Jira /
Linear / GitLab / 通用 Webhook）落库的任务从不派发，「开了自动干活」的 Agent
对这类来源的 todo 一直沉默。本文件验证接线后两条代表路径都能自动派活，
且开关关闭时任务留在 TODO。

走真实 HTTP 路由（Flask test client），不 mock 派发决策。
"""

import hashlib
import hmac as hmac_mod

import pytest

BASE_URL = "/todo-for-ai/api/v1"
JIRA_SECRET = "jira-webhook-secret"
GENERIC_TOKEN = "generic-webhook-token"


@pytest.fixture(scope="function", autouse=True)
def _isolated_app():
    import os
    os.environ["SECRET_ENCRYPTION_KEY"] = "uCuDTIUbpnE0Z47hrUqyNY8w7SjtIwKxnvZTduXeN30="
    from app import create_app
    from models import db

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
def db_session(_isolated_app):
    from models import db
    with _isolated_app.app_context():
        yield db.session
    db.session.rollback()


@pytest.fixture
def client(_isolated_app):
    return _isolated_app.test_client()


@pytest.fixture
def owner_auth(_isolated_app, db_session):
    import uuid as _uuid
    from models import User, Organization
    from werkzeug.security import generate_password_hash
    from flask_jwt_extended import create_access_token

    unique_id = str(_uuid.uuid4())[:8]
    user = User(username=f"testuser_{unique_id}", email=f"test_{unique_id}@example.com")
    user.password_hash = generate_password_hash("password123")
    db_session.add(user)
    db_session.commit()

    org = Organization(name=f"org-{unique_id}", slug=f"org-{unique_id}", owner_id=user.id)
    db_session.add(org)
    db_session.commit()

    with _isolated_app.app_context():
        token = create_access_token(identity=str(user.id))
    return {"user": user, "org": org, "headers": {"Authorization": f"Bearer {token}"}}


def _project(owner_auth, db_session):
    import uuid
    from models import Project

    project = Project(
        name=f"proj-{uuid.uuid4().hex[:8]}",
        owner_id=owner_auth["user"].id,
        organization_id=owner_auth["org"].id,
    )
    db_session.add(project)
    db_session.commit()
    return project


def _agent(auto_run, owner_auth, db_session, allowed_project_ids=None):
    """直接建 Agent（与 PATCH runner-config 走同一批列，省掉一串 HTTP 调用）。"""
    import uuid
    from models import Agent

    agent = Agent(
        name=f"agent-{uuid.uuid4().hex[:8]}",
        owner_id=owner_auth["user"].id,
        workspace_id=owner_auth["org"].id,
        runner_enabled=True,
        execution_mode='external_pull',
        auto_run_enabled=auto_run,
        allowed_project_ids=allowed_project_ids or [],
        status='ACTIVE',
    )
    db_session.add(agent)
    db_session.commit()
    return agent


def _enable_jira(client, owner_auth, project):
    ws = owner_auth["org"].id
    resp = client.put(
        f"{BASE_URL}/workspaces/{ws}/connectors/jira",
        json={"enabled": True, "secret": JIRA_SECRET,
              "default_project_id": project.id},
        headers=owner_auth["headers"],
    )
    assert resp.status_code == 200, resp.get_json()


def _enable_generic(client, owner_auth, project):
    ws = owner_auth["org"].id
    resp = client.put(
        f"{BASE_URL}/workspaces/{ws}/connectors/generic",
        json={"enabled": True, "secret": GENERIC_TOKEN,
              "default_project_id": project.id},
        headers=owner_auth["headers"],
    )
    assert resp.status_code == 200, resp.get_json()


def _jira_issue_payload(issue_key="AUTO-1", summary="from jira"):
    return {
        "webhookEvent": "jira:issue_created",
        "issue": {
            "key": issue_key,
            "fields": {"summary": summary, "description": "desc",
                       "status": {"name": "Open"}},
        },
    }


def _attempts_and_leases(task_id):
    from models import AgentTaskAttempt, AgentTaskLease
    return (
        AgentTaskAttempt.query.filter_by(task_id=task_id).all(),
        AgentTaskLease.query.filter_by(task_id=task_id).all(),
    )


def _assert_auto_ran(task_id, agent_id):
    from models import Task, TaskStatus
    from models import db as _db

    task = _db.session.get(Task, task_id)
    assert task.status == TaskStatus.IN_PROGRESS, task.status
    attempts, leases = _attempts_and_leases(task_id)
    assert len(attempts) == 1, [a.attempt_id for a in attempts]
    assert len(leases) == 1, [l.lease_id for l in leases]
    assert attempts[0].agent_id == agent_id
    assert leases[0].agent_id == agent_id
    assert leases[0].active is True


class TestJiraConnectorDispatch:
    def test_enabled_agent_picks_up_jira_issue(
            self, client, db_session, owner_auth):
        project = _project(owner_auth, db_session)
        agent = _agent(True, owner_auth, db_session)
        _enable_jira(client, owner_auth, project)

        resp = client.post(
            f"{BASE_URL}/connectors/jira/{owner_auth['org'].id}/ingest",
            json=_jira_issue_payload(),
            headers={"X-Todo4AI-Token": JIRA_SECRET},
        )
        assert resp.status_code in (200, 201), resp.get_data(as_text=True)
        data = resp.get_json().get("data", {})
        assert data.get("handled") is True, data

        _assert_auto_ran(data["task_id"], agent.id)

    def test_disabled_agent_keeps_jira_issue_in_todo(
            self, client, db_session, owner_auth):
        project = _project(owner_auth, db_session)
        _agent(False, owner_auth, db_session)
        _enable_jira(client, owner_auth, project)

        resp = client.post(
            f"{BASE_URL}/connectors/jira/{owner_auth['org'].id}/ingest",
            json=_jira_issue_payload(issue_key="AUTO-2"),
            headers={"X-Todo4AI-Token": JIRA_SECRET},
        )
        assert resp.status_code in (200, 201), resp.get_data(as_text=True)
        task_id = resp.get_json()["data"]["task_id"]

        from models import Task
        from models import db as _db
        assert _db.session.get(Task, task_id).status.value == 'todo'
        attempts, leases = _attempts_and_leases(task_id)
        assert attempts == [] and leases == []


class TestGenericConnectorDispatch:
    def test_enabled_agent_picks_up_generic_webhook(
            self, client, db_session, owner_auth):
        project = _project(owner_auth, db_session)
        agent = _agent(True, owner_auth, db_session)
        _enable_generic(client, owner_auth, project)

        resp = client.post(
            f"{BASE_URL}/connectors/generic/{owner_auth['org'].id}/ingest",
            json={"title": "generic todo", "external_key": "ext-1"},
            headers={"X-Todo4AI-Token": GENERIC_TOKEN},
        )
        assert resp.status_code in (200, 201), resp.get_data(as_text=True)
        data = resp.get_json().get("data", {})
        assert data.get("created") is True, data
        assert data.get("auto_run", {}).get("dispatched") is True, data

        _assert_auto_ran(data["task_id"], agent.id)

    def test_disabled_agent_keeps_generic_task_in_todo(
            self, client, db_session, owner_auth):
        project = _project(owner_auth, db_session)
        _agent(False, owner_auth, db_session)
        _enable_generic(client, owner_auth, project)

        resp = client.post(
            f"{BASE_URL}/connectors/generic/{owner_auth['org'].id}/ingest",
            json={"title": "generic todo 2", "external_key": "ext-2"},
            headers={"X-Todo4AI-Token": GENERIC_TOKEN},
        )
        assert resp.status_code in (200, 201), resp.get_data(as_text=True)
        data = resp.get_json()["data"]
        assert data.get("auto_run", {}).get("dispatched") is False, data

        attempts, leases = _attempts_and_leases(data["task_id"])
        assert attempts == [] and leases == []
