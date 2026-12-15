"""预算治理指标（P3 看板）与路由不冲突回归。"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent, AgentStatus, Organization, OrganizationMember, Project, Task,
    TaskStatus, User, db,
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
    user = User(username=f"m_{uuid.uuid4().hex[:8]}", email=f"m_{uuid.uuid4().hex[:6]}@t.io")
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


class TestWorkspaceBudgetMetrics:
    def test_metrics_counts_overran_and_enforcement(self, env, client):
        ok_task = Task(title="ok", content='{"prompt":"x"}', project_id=env["project"].id,
                       owner_id=env["org"].id, is_ai_task=True, status=TaskStatus.TODO, dod=[],
                       budget={"tokens_max": 10000}, budget_used_tokens=1000)
        bad_task = Task(title="bad", content='{"prompt":"x"}', project_id=env["project"].id,
                        owner_id=env["org"].id, is_ai_task=True, status=TaskStatus.TODO, dod=[],
                        budget={"tokens_max": 100, "tokens_min": 5000},
                        budget_used_tokens=2000, budget_enforcement='enforced')
        db.session.add_all([ok_task, bad_task])
        db.session.commit()

        resp = client.get(f"{BASE}/workspaces/{env['org'].id}/budgets/metrics",
                          headers=env["headers"])
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert data["tasks_with_budget"] == 2
        assert data["overran"] == 1          # bad_task 超 tokens_max
        assert data["underflow"] == 1        # bad_task 未达 tokens_min
        assert data["avg_usage_ratio"] is not None
        # 无 hook 包的部署会把 enforced 降级为 observed，并计入 degraded
        assert data["enforcement"].get("degraded", 0) >= 1

    def test_metrics_does_not_hit_budget_detail_route(self, env, client):
        """/budgets/metrics 不能被 <int:budget_id> 路由吃掉。"""
        resp = client.get(f"{BASE}/workspaces/{env['org'].id}/budgets/metrics",
                          headers=env["headers"])
        assert resp.status_code == 200
        assert "tasks_with_budget" in resp.get_json()["data"]

    def test_metrics_empty_workspace(self, env, client):
        resp = client.get(f"{BASE}/workspaces/{env['org'].id}/budgets/metrics",
                          headers=env["headers"])
        data = resp.get_json()["data"]
        assert data["tasks_with_budget"] == 0
        assert data["avg_usage_ratio"] is None
