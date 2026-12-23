"""外部 Agent 闭环 REST 端点回归测试（替代已退役的 /mcp/call 测试）。

覆盖：/tasks/mine、/tasks/search、feedback、progress、budget、
budget-report、budget/ack-overrun、approval-request。
"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from app import create_app
from models import (
    AgentTaskEvent,
    Organization,
    OrganizationMember,
    OrganizationMemberStatus,
    OrganizationRole,
    Project,
    Task,
    TaskLog,
    TaskStatus,
    User,
    db,
)

BASE = "/todo-for-ai/api/v1"


@pytest.fixture(scope="function", autouse=True)
def _isolated_app():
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


def _make_user(prefix="al"):
    user = User(
        username=f"{prefix}_{uuid.uuid4().hex[:8]}",
        email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io",
    )
    db.session.add(user)
    db.session.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


@pytest.fixture
def env():
    owner = _make_user("own")
    other = _make_user("oth")
    org = Organization(
        name=f"org_{uuid.uuid4().hex[:6]}",
        slug=f"org-{uuid.uuid4().hex[:10]}",
        owner_id=owner.id,
    )
    db.session.add(org)
    db.session.commit()
    db.session.add(OrganizationMember(
        organization_id=org.id, user_id=owner.id,
        status=OrganizationMemberStatus.ACTIVE, role=OrganizationRole.OWNER,
    ))
    project = Project(
        name=f"proj-{uuid.uuid4().hex[:6]}",
        owner_id=owner.id,
        organization_id=org.id,
    )
    db.session.add(project)
    db.session.commit()
    task = Task(
        title="build feature",
        content="alpha content",
        project_id=project.id,
        owner_id=owner.id,
        creator_id=owner.id,
        status=TaskStatus.TODO,
        assignees=[{"type": "human", "id": owner.id, "name": owner.username}],
    )
    other_project = Project(
        name=f"other-{uuid.uuid4().hex[:6]}",
        owner_id=other.id,
        organization_id=org.id,
    )
    db.session.add(other_project)
    db.session.commit()
    outsider_task = Task(
        title="outsider build feature",
        content="alpha hidden",
        project_id=other_project.id,
        owner_id=other.id,
        creator_id=other.id,
        status=TaskStatus.TODO,
    )
    db.session.add_all([task, outsider_task])
    db.session.commit()
    return {
        "owner": owner, "other": other, "org": org,
        "project": project, "task": task, "outsider_task": outsider_task,
        "headers": _headers(owner), "other_headers": _headers(other),
    }


def test_mine_and_search_scope(client, env):
    resp = client.get(f"{BASE}/tasks/mine", headers=env["headers"])
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    ids = {t["id"] for t in data["tasks"]}
    assert env["task"].id in ids
    assert env["outsider_task"].id not in ids
    assert data["status_filter"] == ["todo", "in_progress", "review"]

    bad = client.get(f"{BASE}/tasks/mine?status_filter=bogus", headers=env["headers"])
    assert bad.status_code == 400

    found = client.get(f"{BASE}/tasks/search?keyword=alpha", headers=env["headers"])
    assert found.status_code == 200, found.get_json()
    found_ids = {t["id"] for t in found.get_json()["data"]["tasks"]}
    assert env["task"].id in found_ids
    assert env["outsider_task"].id not in found_ids

    missing = client.get(f"{BASE}/tasks/search", headers=env["headers"])
    assert missing.status_code == 400


def test_feedback_and_permission(client, env):
    task = env["task"]
    resp = client.post(
        f"{BASE}/tasks/{task.id}/feedback",
        headers=env["headers"],
        json={
            "feedback_content": "done via API",
            "status": "review",
            "project_name": env["project"].name,
            "ai_identifier": "test-agent",
        },
    )
    assert resp.status_code == 200, resp.get_json()
    payload = resp.get_json()["data"]
    assert payload["feedback_submitted"] is True
    assert payload["status"] == "review"
    db.session.expire_all()
    updated = db.session.get(Task, task.id)
    assert updated.status == TaskStatus.REVIEW
    assert updated.feedback_content == "done via API"

    bad_status = client.post(
        f"{BASE}/tasks/{task.id}/feedback",
        headers=env["headers"],
        json={"feedback_content": "x", "status": "bogus"},
    )
    assert bad_status.status_code == 400

    wrong_project = client.post(
        f"{BASE}/tasks/{task.id}/feedback",
        headers=env["headers"],
        json={"feedback_content": "x", "status": "review", "project_name": "nope"},
    )
    assert wrong_project.status_code == 400

    forbidden = client.post(
        f"{BASE}/tasks/{task.id}/feedback",
        headers=env["other_headers"],
        json={"feedback_content": "x", "status": "review"},
    )
    assert forbidden.status_code == 403


def test_progress_and_budget(client, env):
    task = env["task"]
    resp = client.post(
        f"{BASE}/tasks/{task.id}/progress",
        headers=env["headers"],
        json={"content": "step 1 done", "content_type": "text/markdown"},
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["reported"] is True
    assert TaskLog.query.filter_by(task_id=task.id).count() == 1

    empty = client.post(
        f"{BASE}/tasks/{task.id}/progress", headers=env["headers"], json={},
    )
    assert empty.status_code == 400

    budget = client.get(f"{BASE}/tasks/{task.id}/budget", headers=env["headers"])
    assert budget.status_code == 200, budget.get_json()
    assert budget.get_json()["data"]["task_id"] == task.id

    # 未超支时确认超支应返回 acknowledged=False
    ack = client.post(
        f"{BASE}/tasks/{task.id}/budget/ack-overrun",
        headers=env["headers"], json={},
    )
    assert ack.status_code == 200, ack.get_json()
    assert ack.get_json()["data"]["acknowledged"] is False


def test_budget_report_overrun_and_ack(client, env):
    task = env["task"]
    task.token_budget = 10
    db.session.commit()

    bad = client.post(
        f"{BASE}/tasks/{task.id}/budget-report",
        headers=env["headers"],
        json={"tokens_used": -1},
    )
    assert bad.status_code == 400

    report = client.post(
        f"{BASE}/tasks/{task.id}/budget-report",
        headers=env["headers"],
        json={"tokens_used": 100, "seconds_used": 5, "turns_used": 2,
              "cost_usd": 0.01, "note": "over"},
    )
    assert report.status_code == 200, report.get_json()
    assert report.get_json()["data"]["task_id"] == task.id

    budget = client.get(f"{BASE}/tasks/{task.id}/budget", headers=env["headers"])
    assert budget.get_json()["data"]["overrun"] is True

    ack = client.post(
        f"{BASE}/tasks/{task.id}/budget/ack-overrun",
        headers=env["headers"], json={"note": "ack"},
    )
    assert ack.status_code == 200, ack.get_json()
    assert ack.get_json()["data"]["acknowledged"] is True
    events = AgentTaskEvent.query.filter_by(task_id=task.id).all()
    assert any(e.event_type == "interaction_approval" for e in events)


def test_approval_request(client, env):
    task = env["task"]
    missing = client.post(
        f"{BASE}/tasks/{task.id}/approval-request",
        headers=env["headers"], json={},
    )
    assert missing.status_code == 400

    bad_level = client.post(
        f"{BASE}/tasks/{task.id}/approval-request",
        headers=env["headers"],
        json={"question": "ok?", "sensitivity_level": "extreme"},
    )
    assert bad_level.status_code == 400

    bad_opts = client.post(
        f"{BASE}/tasks/{task.id}/approval-request",
        headers=env["headers"],
        json={"question": "ok?", "options": "yes"},
    )
    assert bad_opts.status_code == 400

    resp = client.post(
        f"{BASE}/tasks/{task.id}/approval-request",
        headers=env["headers"],
        json={"question": "deploy?", "sensitivity_level": "high",
              "options": ["yes", "no"]},
    )
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["task_id"] == task.id
    assert data["interaction_id"]
    events = AgentTaskEvent.query.filter_by(
        task_id=task.id, event_type="interaction_request").all()
    assert len(events) == 1
