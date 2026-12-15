"""作用域预算对 runtime 生效（BUDGET_CONTROL_DESIGN §1.2 G5 回归）。

LIVE 缺口：
- tokens 只读平台内 ai_request_logs → runtime 引擎消耗（llm_call_metrics）
  完全看不到，workspace token 预算永远不触发；
- duration_minutes 只读 agent_runs → pull 路径只建 agent_task_attempts，
  runtime Agent 的时长预算永远为 0；
- 新增 cost_usd / num_turns 资源同样必须来自 runtime 指标。
"""

import uuid
from datetime import datetime, timedelta

import pytest

from models import (
    Agent, AgentStatus, AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease,
    Budget, LlmCallMetric, Organization, OrganizationMember, Project, Task,
    TaskStatus, User, db,
)
from services.budget_service import check_budgets, period_start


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
def env(_isolated_app):
    user = User(username=f"g5_{uuid.uuid4().hex[:8]}", email=f"g5_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}",
                       owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    db.session.add(OrganizationMember(organization_id=org.id, user_id=user.id, role='owner'))
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.flush()
    agent = Agent(name="g5-worker", workspace_id=org.id, owner_id=user.id,
                  creator_user_id=user.id, runner_enabled=True, status=AgentStatus.ACTIVE)
    db.session.add(agent)
    db.session.commit()
    return {"user": user, "org": org, "project": project, "agent": agent}


def _metric(env, *, tokens=20000, cost=0.5, turns=3, task_id=None, agent=None):
    agent = agent or env["agent"]
    row = LlmCallMetric.record_call(agent, {
        "call_id": str(uuid.uuid4()), "task_id": task_id, "engine": "claude",
        "model": "claude-sonnet", "status": "success", "duration_ms": 1000,
        "input_tokens": int(tokens) - 100, "output_tokens": 100,
        "total_tokens": tokens, "cost_usd": cost, "num_turns": turns,
    })
    db.session.add(row)
    db.session.commit()
    return row


def _budget(env, **kw):
    defaults = dict(scope_type='workspace', workspace_id=env["org"].id,
                    resource='tokens', limit_value=1000, period='monthly',
                    is_active=True)
    defaults.update(kw)
    row = Budget(**defaults)
    db.session.add(row)
    db.session.commit()
    return row


class TestRuntimeConsumptionGates:
    def test_workspace_tokens_counted_from_runtime_metrics(self, env):
        _budget(env, resource='tokens', limit_value=10000)
        _metric(env, tokens=20000)
        violations = check_budgets(workspace_id=env["org"].id)
        tokens = [v for v in violations if v['resource'] == 'tokens']
        assert tokens, 'runtime 指标消耗必须让 workspace token 预算触发'
        assert tokens[0]['used'] >= 20000

    def test_agent_scope_tokens_now_tracked(self, env):
        """此前 agent 级 tokens 一律 not_tracked（跳过），现在必须生效。"""
        _budget(env, scope_type='agent', agent_id=env["agent"].id,
                resource='tokens', limit_value=5000)
        _metric(env, tokens=8000)
        violations = check_budgets(workspace_id=env["org"].id, agent_id=env["agent"].id)
        assert [v for v in violations if v['resource'] == 'tokens']

    def test_project_scope_tokens_via_task_membership(self, env):
        task = Task(title="t", content='{"prompt":"x"}', project_id=env["project"].id,
                    owner_id=env["org"].id, is_ai_task=True, status=TaskStatus.TODO, dod=[])
        db.session.add(task)
        db.session.commit()
        _budget(env, scope_type='project', project_id=env["project"].id,
                resource='tokens', limit_value=1000)
        _metric(env, tokens=5000, task_id=task.id)
        violations = check_budgets(workspace_id=env["org"].id,
                                   project_id=env["project"].id)
        assert [v for v in violations if v['resource'] == 'tokens']

    def test_runtime_duration_from_attempts(self, env):
        """pull 路径只建 attempt：此前按 agent_runs 聚合永远为 0。"""
        now = datetime.utcnow()
        task = Task(title="d", content='{"prompt":"x"}', project_id=env["project"].id,
                    owner_id=env["org"].id, is_ai_task=True, status=TaskStatus.TODO, dod=[])
        db.session.add(task)
        db.session.commit()
        db.session.add(AgentTaskAttempt(
            attempt_id='att-g5', task_id=task.id, agent_id=env["agent"].id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-g5', started_at=now - timedelta(minutes=90)))
        db.session.add(AgentTaskLease(
            task_id=task.id, attempt_id='att-g5', lease_id='lea-g5',
            agent_id=env["agent"].id, workspace_id=env["org"].id, active=True,
            expires_at=now + timedelta(seconds=300), version=1, created_by='test'))
        db.session.commit()
        _budget(env, resource='duration_minutes', limit_value=30)
        violations = check_budgets(workspace_id=env["org"].id, now=now)
        assert [v for v in violations if v['resource'] == 'duration_minutes']

    def test_stale_open_attempt_not_counted(self, env):
        """无活跃租约的陈旧 ACTIVE attempt 不得计时（会制造假超支）。"""
        now = datetime.utcnow()
        task = Task(title="s", content='{"prompt":"x"}', project_id=env["project"].id,
                    owner_id=env["org"].id, is_ai_task=True, status=TaskStatus.TODO, dod=[])
        db.session.add(task)
        db.session.commit()
        db.session.add(AgentTaskAttempt(
            attempt_id='att-stale-g5', task_id=task.id, agent_id=env["agent"].id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-stale-g5', started_at=now - timedelta(minutes=300)))
        db.session.commit()
        _budget(env, resource='duration_minutes', limit_value=10)
        violations = check_budgets(workspace_id=env["org"].id, now=now)
        assert not [v for v in violations if v['resource'] == 'duration_minutes']

    def test_cost_usd_resource(self, env):
        _budget(env, resource='cost_usd', limit_value=1)
        _metric(env, cost=2.5)
        violations = check_budgets(workspace_id=env["org"].id)
        cost = [v for v in violations if v['resource'] == 'cost_usd']
        assert cost and cost[0]['used'] >= 2.5

    def test_num_turns_resource(self, env):
        _budget(env, resource='num_turns', limit_value=5)
        _metric(env, turns=12)
        violations = check_budgets(workspace_id=env["org"].id)
        turns = [v for v in violations if v['resource'] == 'num_turns']
        assert turns and turns[0]['used'] >= 12

    def test_period_window_excludes_old_metrics(self, env):
        """monthly 预算只算本周期：上月消耗不该让本月一开始就超限。"""
        _budget(env, resource='tokens', limit_value=1000, period='monthly')
        row = _metric(env, tokens=50000)
        row.created_at = datetime.utcnow() - timedelta(days=45)
        db.session.commit()
        violations = check_budgets(workspace_id=env["org"].id)
        assert not [v for v in violations if v['resource'] == 'tokens']

    def test_under_limit_passes(self, env):
        _budget(env, resource='tokens', limit_value=100000)
        _metric(env, tokens=5000)
        violations = check_budgets(workspace_id=env["org"].id)
        assert not [v for v in violations if v['resource'] == 'tokens']


class TestCostLimitUnit:
    """cost_usd 预算：存储是「分」，API 面是美元（可小数）。

    LIVE 实测缺陷：limit_value=0.15 被 int() 截断成 0，导致比较失效。
    """

    def test_store_and_compare_in_cents(self, env):
        from services.budget_service import (
            limit_in_usage_units, store_limit_from_usage_units,
        )
        budget = _budget(env, resource='cost_usd',
                         limit_value=store_limit_from_usage_units('cost_usd', 0.15))
        assert budget.limit_value == 15  # 存 15 分
        assert abs(limit_in_usage_units(budget) - 0.15) < 1e-9
        _metric(env, cost=0.16312)
        violations = check_budgets(workspace_id=env["org"].id)
        cost = [v for v in violations if v['resource'] == 'cost_usd']
        assert cost and abs(cost[0]['used'] - 0.16312) < 1e-6

    def test_invalid_cost_limit_rejected(self):
        from services.budget_service import store_limit_from_usage_units
        with pytest.raises(ValueError):
            store_limit_from_usage_units('cost_usd', 0)
        with pytest.raises(ValueError):
            store_limit_from_usage_units('tokens', -1)

    def test_non_cost_resource_unchanged(self):
        from services.budget_service import store_limit_from_usage_units
        assert store_limit_from_usage_units('tokens', 1000) == 1000
        assert store_limit_from_usage_units('duration_minutes', 30) == 30
