"""预算超支审批裁决（P3 待办）：追加额度 → 恢复派发；拒绝 → 保持暂停。"""

import uuid
from datetime import datetime

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent, AgentStatus, AgentTaskEvent, Organization, OrganizationMember,
    Project, Task, TaskStatus, User, db,
)

BASE = "/todo-for-ai/api/v1"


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


@pytest.fixture
def env(_isolated_app, client):
    user = User(username=f"a_{uuid.uuid4().hex[:8]}", email=f"a_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}",
                       owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    db.session.add(OrganizationMember(organization_id=org.id, user_id=user.id, role='owner'))
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.commit()
    return {
        "user": user, "org": org, "project": project,
        "headers": {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"},
    }


def _task_with_overrun(env, *, status=TaskStatus.REVIEW):
    task = Task(title=f"t_{uuid.uuid4().hex[:5]}", content='{"prompt":"x"}',
                project_id=env["project"].id, owner_id=env["org"].id,
                is_ai_task=True, status=status, dod=[],
                budget={"tokens_max": 100, "on_overrun": "stop"},
                budget_used_tokens=5000)
    db.session.add(task)
    db.session.commit()
    from services.task_budget_enforcement import raise_task_budget_exceeded
    event = raise_task_budget_exceeded(task, reason='test overrun')
    db.session.commit()
    return task, event


class TestBudgetApprovalDecide:
    def test_approve_extends_budget_and_resumes(self, env, client):
        task, event = _task_with_overrun(env)
        iid = event['interaction_id']
        resp = client.post(
            f"{BASE}/workspaces/{env['org'].id}/budget-approvals/{iid}/decide",
            headers=env["headers"],
            json={"decision": "approved", "extra_tokens": 10000},
        )
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert data["decision"] == "approved"
        assert data["resumed"] is True
        db.session.refresh(task)
        # 上限被抬到「已用 + 增量」
        assert task.budget["tokens_max"] == 15000
        assert task.status == TaskStatus.TODO
        status = data["budget_status"]
        assert status["overrun"] is False

    def test_reject_keeps_paused(self, env, client):
        task, event = _task_with_overrun(env)
        iid = event['interaction_id']
        resp = client.post(
            f"{BUDGET_URL_BASE(env)}/budget-approvals/{iid}/decide",
            headers=env["headers"], json={"decision": "rejected"},
        )
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert data["decision"] == "rejected"
        assert data["resumed"] is False
        db.session.refresh(task)
        assert task.status == TaskStatus.REVIEW
        assert task.budget["tokens_max"] == 100

    def test_decide_is_idempotent(self, env, client):
        task, event = _task_with_overrun(env)
        iid = event['interaction_id']
        url = f"{BASE}/workspaces/{env['org'].id}/budget-approvals/{iid}/decide"
        first = client.post(url, headers=env["headers"],
                            json={"decision": "approved", "extra_tokens": 5000})
        second = client.post(url, headers=env["headers"],
                             json={"decision": "approved", "extra_tokens": 5000})
        assert second.get_json()["data"]["replayed"] is True
        db.session.refresh(task)
        # 不重复追加
        assert task.budget["tokens_max"] == 10000

    def test_approval_removes_from_pending_queue(self, env, client):
        task, event = _task_with_overrun(env)
        iid = event['interaction_id']
        pending_before = client.get(
            f"{BASE}/workspaces/{env['org'].id}/approvals/pending",
            headers=env["headers"]).get_json()["data"]["items"]
        assert any(i["interaction_id"] == iid for i in pending_before)
        client.post(f"{BASE}/workspaces/{env['org'].id}/budget-approvals/{iid}/decide",
                    headers=env["headers"], json={"decision": "rejected"})
        pending_after = client.get(
            f"{BASE}/workspaces/{env['org'].id}/approvals/pending",
            headers=env["headers"]).get_json()["data"]["items"]
        assert not any(i["interaction_id"] == iid for i in pending_after)

    def test_invalid_decision_rejected(self, env, client):
        _, event = _task_with_overrun(env)
        resp = client.post(
            f"{BASE}/workspaces/{env['org'].id}/budget-approvals/{event['interaction_id']}/decide",
            headers=env["headers"], json={"decision": "maybe"})
        assert resp.status_code == 400

    def test_unknown_interaction_404(self, env, client):
        resp = client.post(
            f"{BASE}/workspaces/{env['org'].id}/budget-approvals/tbgt-nope/decide",
            headers=env["headers"], json={"decision": "approved"})
        assert resp.status_code == 404


def BUDGET_URL_BASE(env):
    return f"{BASE}/workspaces/{env['org'].id}"
