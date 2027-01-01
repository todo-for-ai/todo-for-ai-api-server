"""任务级预算端到端回归。

用户需求：给某个任务设定「大概花多少 Token / 多长时间」，Agent 执行时要知道。
验证链路：任务创建带预算 → pull payload 带 budget → Agent 领任务能看到 →
执行后 budget-report 回报（超支可识别）。
"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentKey,
    AgentStatus,
    Organization,
    Project,
    Task,
    TaskStatus,
    User,
    db,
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
    user = User(username=f"b_{uuid.uuid4().hex[:8]}", email=f"b_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}",
                       owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.flush()
    agent = Agent(name="worker", workspace_id=org.id, owner_id=user.id,
                  creator_user_id=user.id, runner_enabled=True,
                  auto_run_enabled=True, status=AgentStatus.ACTIVE)
    db.session.add(agent)
    db.session.commit()
    key_row, raw_key = AgentKey.generate_key(
        name="k", workspace_id=org.id, agent_id=agent.id, created_by_user_id=user.id)
    db.session.add(key_row)
    db.session.commit()
    auth = client.post(f"{BASE}/agent/auth/introspect", json={"agent_key": raw_key})
    assert auth.status_code == 200, auth.get_json()
    agent_headers = {"Authorization": f"Bearer {auth.get_json()['data']['access_token']}"}
    return {"user": user, "org": org, "project": project, "agent": agent,
            "headers": {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"},
            "agent_headers": agent_headers}


def _task(env, **kw):
    t = Task(title=kw.get("title", f"t_{uuid.uuid4().hex[:5]}"),
             content='{"prompt":"x"}', project_id=env["project"].id,
             owner_id=env["org"].id, is_ai_task=True, status=TaskStatus.TODO, dod=[],
             **{k: v for k, v in kw.items() if k not in ('title',)})
    db.session.add(t)
    db.session.commit()
    return t


class TestTaskBudgetCreation:
    def test_create_accepts_budget_fields(self, env, client):
        resp = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "带预算的任务", "project_id": env["project"].id,
            "token_budget": 50000, "time_budget_seconds": 1800,
            "budget_policy": {"on_overrun": "report", "note": "先做核心"},
        })
        assert resp.status_code == 201, resp.get_json()
        task = db.session.get(Task, resp.get_json()["data"]["id"])
        assert task.token_budget == 50000
        assert task.time_budget_seconds == 1800
        assert task.budget_policy == {"on_overrun": "report", "note": "先做核心"}

    def test_invalid_budget_rejected(self, env, client):
        resp = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "坏预算", "project_id": env["project"].id,
            "token_budget": -1,
        })
        assert resp.status_code == 400
        assert "non-negative" in resp.get_json()["message"]

    def test_invalid_overrun_policy_rejected(self, env, client):
        resp = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "坏策略", "project_id": env["project"].id,
            "budget_policy": {"on_overrun": "explode"},
        })
        assert resp.status_code == 400

    def test_update_changes_budget(self, env, client):
        created = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "t", "project_id": env["project"].id,
            "token_budget": 1000,
        }).get_json()["data"]
        resp = client.put(f"{BASE}/tasks/{created['id']}", headers=env["headers"],
                          json={"token_budget": 2000, "time_budget_seconds": 600})
        assert resp.status_code == 200, resp.get_json()
        task = db.session.get(Task, created["id"])
        assert task.token_budget == 2000 and task.time_budget_seconds == 600


class TestBudgetReachesAgent:
    def test_pull_payload_contains_budget(self, env, client):
        task = _task(env, token_budget=30000, time_budget_seconds=900)
        resp = client.post(f"{BASE}/agent/tasks/pull", headers=env["agent_headers"],
                                    json={"max_tasks": 1})
        assert resp.status_code == 200, resp.get_json()
        items = resp.get_json()["data"]["tasks"]
        assert items, resp.get_json()
        item = next(i for i in items if i["task_id"] == task.id)
        budget = item["payload"]["budget"]
        assert budget["tokens"] == 30000
        assert budget["time_seconds"] == 900
        assert budget["on_overrun"] == "report"

    def test_pull_omits_budget_when_unset(self, env, client):
        task = _task(env)
        resp = client.post(f"{BASE}/agent/tasks/pull", headers=env["agent_headers"],
                                    json={"max_tasks": 1})
        item = next(i for i in resp.get_json()["data"]["tasks"] if i["task_id"] == task.id)
        # 没预算时不塞空结构，避免 payload 膨胀
        assert "budget" not in item["payload"]


class TestBudgetReport:
    def test_under_budget_report(self, env, client):
        task = _task(env, token_budget=10000, time_budget_seconds=600)
        resp = client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                           headers=env["agent_headers"],
                           json={"tokens_used": 4000, "seconds_used": 120})
        assert resp.status_code == 200, resp.get_json()
        d = resp.get_json()["data"]
        assert d["overrun"] is False
        assert d["token_budget"] == 10000

    def test_over_budget_is_flagged(self, env, client):
        task = _task(env, token_budget=1000, time_budget_seconds=60)
        resp = client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                           headers=env["agent_headers"],
                           json={"tokens_used": 5000, "seconds_used": 90})
        assert resp.status_code == 200, resp.get_json()
        d = resp.get_json()["data"]
        assert d["overrun"] is True
        assert d["overrun_tokens"] == 4000
        assert d["overrun_seconds"] == 30

    def test_report_writes_task_log(self, env, client):
        from models import TaskLog
        task = _task(env, token_budget=1000)
        client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                    headers=env["agent_headers"], json={"tokens_used": 2000})
        logs = TaskLog.query.filter_by(task_id=task.id).all()
        assert any('预算' in (l.content or '') for l in logs)

    def test_cross_workspace_task_forbidden(self, env, client):
        other_org = Organization(name=f"o2_{uuid.uuid4().hex[:6]}",
                                 slug=f"o2_{uuid.uuid4().hex[:6]}", owner_id=env["user"].id)
        db.session.add(other_org)
        db.session.flush()
        other_project = Project(name="p2", owner_id=env["user"].id,
                                organization_id=other_org.id)
        db.session.add(other_project)
        db.session.commit()
        foreign = Task(title="他组织任务", project_id=other_project.id,
                       owner_id=other_org.id, is_ai_task=True, status=TaskStatus.TODO)
        db.session.add(foreign)
        db.session.commit()
        resp = client.post(f"{BASE}/tasks/agent/{foreign.id}/budget-report",
                           headers=env["agent_headers"], json={"tokens_used": 1})
        assert resp.status_code == 403


class TestBudgetUsageAggregation:
    """用量聚合：Agent 回报累计 + 指标/attempt 聚合优先 + 详情页可见。"""

    def _llm_metric(self, env, task, total_tokens=3000):
        from models import LlmCallMetric
        row = LlmCallMetric.record_call(env["agent"], {
            "call_id": str(uuid.uuid4()), "task_id": task.id,
            "engine": "claude", "model": "claude-sonnet",
            "status": "success", "duration_ms": 1000,
            "input_tokens": 2000, "output_tokens": 1000,
            "total_tokens": total_tokens,
        })
        db.session.add(row)
        db.session.commit()
        return row

    def test_agent_can_query_budget_status(self, env, client):
        task = _task(env, token_budget=10000, time_budget_seconds=600)
        resp = client.get(f"{BASE}/tasks/agent/{task.id}/budget",
                          headers=env["agent_headers"])
        assert resp.status_code == 200, resp.get_json()
        d = resp.get_json()["data"]
        assert d["has_budget"] is True
        assert d["token_budget"] == 10000
        assert d["on_overrun"] == "report"

    def test_report_accumulates_usage(self, env, client):
        task = _task(env, token_budget=10000, time_budget_seconds=600)
        client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                    headers=env["agent_headers"],
                    json={"tokens_used": 3000, "seconds_used": 100})
        resp = client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                           headers=env["agent_headers"],
                           json={"tokens_used": 2000, "seconds_used": 50})
        d = resp.get_json()["data"]
        assert d["used"]["tokens"] == 5000
        assert d["used"]["seconds"] == 150
        assert d["remaining"]["tokens"] == 5000
        assert d["overrun"] is False

    def test_llm_metrics_preferred_over_report(self, env, client):
        task = _task(env, token_budget=10000)
        client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                    headers=env["agent_headers"], json={"tokens_used": 1000})
        self._llm_metric(env, task, total_tokens=4200)
        resp = client.get(f"{BASE}/tasks/agent/{task.id}/budget",
                          headers=env["agent_headers"])
        # 指标记录比 Agent 自报更完整，读侧优先
        assert resp.get_json()["data"]["used"]["tokens"] == 4200

    def test_task_detail_exposes_budget_status(self, env, client):
        task = _task(env, token_budget=5000)
        self._llm_metric(env, task, total_tokens=8000)
        resp = client.get(f"{BASE}/tasks/{task.id}", headers=env["headers"])
        assert resp.status_code == 200, resp.get_json()
        status = resp.get_json()["data"]["budget_status"]
        assert status["overrun"] is True
        assert status["overrun_tokens"] == 3000

    def test_task_detail_omits_status_without_budget(self, env, client):
        task = _task(env)
        resp = client.get(f"{BASE}/tasks/{task.id}", headers=env["headers"])
        assert "budget_status" not in resp.get_json()["data"]

    def test_pull_payload_includes_used(self, env, client):
        task = _task(env, token_budget=10000)
        self._llm_metric(env, task, total_tokens=2500)
        resp = client.post(f"{BASE}/agent/tasks/pull",
                           headers=env["agent_headers"], json={"max_tasks": 1})
        item = next(i for i in resp.get_json()["data"]["tasks"] if i["task_id"] == task.id)
        budget = item["payload"]["budget"]
        assert budget["used"]["tokens"] == 2500
        assert budget["remaining"]["tokens"] == 7500
        assert budget["overrun"] is False

    def test_negative_report_rejected(self, env, client):
        task = _task(env, token_budget=1000)
        resp = client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                           headers=env["agent_headers"], json={"tokens_used": -1})
        assert resp.status_code == 400

    def test_report_seconds_not_suppressed_by_open_attempt(self, env, client):
        """执行中的 attempt 是实时值；Agent 回报的完整时长不能被它压掉（取 max）。"""
        from models import AgentTaskAttempt, AgentTaskAttemptState
        from datetime import datetime, timedelta
        task = _task(env, time_budget_seconds=600)
        db.session.add(AgentTaskAttempt(
            attempt_id=str(uuid.uuid4()), task_id=task.id, agent_id=env["agent"].id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id="lea_x", started_at=datetime.utcnow() - timedelta(seconds=5),
        ))
        db.session.commit()
        resp = client.post(f"{BASE}/tasks/agent/{task.id}/budget-report",
                           headers=env["agent_headers"], json={"seconds_used": 900})
        d = resp.get_json()["data"]
        assert d["used"]["seconds"] >= 900
        assert d["overrun"] is True
