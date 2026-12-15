"""预算控制器 v2 回归（BUDGET_CONTROL_DESIGN §2 模型 / §3.3 平台兜底 / §5 P0）。

覆盖：
- 作用域 + 任务预算编译：同维度取最严（上限 min、下限 max），来源可追溯；
- 强制等级：不允许静默降级（metered 未配网关降级、enforced 无硬闸降级）；
- v2 结构写入与旧三列双向同步（旧客户端零破坏）；
- 平台兜底：租约续约下发 budget_exceeded；BUDGET_EXCEEDED 归因写审批事件且幂等。
"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentKey,
    AgentStatus,
    AgentTaskEvent,
    Budget,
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
def env(_isolated_app):
    user = User(username=f"v2_{uuid.uuid4().hex[:8]}", email=f"v2_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}",
                       owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.commit()
    return {"user": user, "org": org, "project": project}


def _task(env, **kw):
    t = Task(title=f"t_{uuid.uuid4().hex[:5]}", content='{"prompt":"x"}',
             project_id=env["project"].id, owner_id=env["org"].id,
             is_ai_task=True, status=TaskStatus.TODO, dod=[], **kw)
    db.session.add(t)
    db.session.commit()
    return t


class TestBudgetCompilation:
    def test_task_max_used_for_overrun(self, env):
        from services.task_budget_compiler import compile_budget
        task = _task(env, budget={"tokens_max": 1000, "on_overrun": "stop"})
        compiled = compile_budget(task, usages={"tokens": 1200})
        assert compiled['limits']['tokens']['max'] == 1000
        assert compiled['overrun'] is True
        assert 'tokens' in compiled['overrun_dimensions']

    def test_scope_max_wins_when_stricter(self, env):
        """作用域上限比任务上限更紧时，生效值取作用域（取最严）。"""
        from services.task_budget_compiler import compile_budget
        db.session.add(Budget(scope_type='workspace', workspace_id=env["org"].id,
                              resource='tokens', limit_value=500, period='total',
                              is_active=True))
        db.session.commit()
        task = _task(env, budget={"tokens_max": 10000})
        compiled = compile_budget(task, usages={"tokens": 0})
        assert compiled['limits']['tokens']['max'] == 500
        assert compiled['limits']['tokens']['source'] == 'workspace'

    def test_min_floor_and_underflow(self, env):
        from services.task_budget_compiler import compile_budget
        task = _task(env, budget={"tokens_min": 5000, "time_seconds_min": 600})
        compiled = compile_budget(task, usages={"tokens": 100, "seconds": 200})
        assert compiled['limits']['tokens']['min'] == 5000
        assert compiled['underflow'] is True
        assert set(compiled['underflow_dimensions']) == {'tokens', 'time_seconds'}

    def test_cost_and_turns_dimensions(self, env):
        from services.task_budget_compiler import compile_budget
        task = _task(env, budget={"cost_usd_max": 2.5, "turns_max": 10})
        compiled = compile_budget(task, usages={"cost_usd": 3.0, "turns": 12})
        assert compiled['limits']['cost_usd']['max'] == 2.5
        assert compiled['limits']['turns']['max'] == 10
        assert compiled['overrun'] is True
        assert set(compiled['overrun_dimensions']) == {'cost_usd', 'turns'}

    def test_no_budget_is_unverified(self, env):
        from services.task_budget_compiler import compile_budget
        compiled = compile_budget(_task(env), usages={})
        assert compiled['has_budget'] is False
        assert compiled['enforcement'] == 'unverified'

    def test_metered_without_gateway_is_degraded_not_silent(self, env):
        from services.task_budget_compiler import compile_budget
        task = _task(env, budget={"tokens_max": 100}, budget_enforcement='metered')
        compiled = compile_budget(task, usages={}, hard_capable=True, metered=False)
        assert compiled['enforcement'] == 'enforced'
        assert compiled['degraded'] is True
        assert '网关' in compiled['degraded_reason']

    def test_enforced_without_hard_capability_is_observed(self, env):
        from services.task_budget_compiler import compile_budget
        task = _task(env, budget={"tokens_max": 100}, budget_enforcement='enforced')
        compiled = compile_budget(task, usages={}, hard_capable=False)
        assert compiled['enforcement'] == 'observed'
        assert compiled['degraded'] is True


class TestBudgetV2WriteCompat:
    def test_create_v2_budget_also_writes_legacy_columns(self, env):
        from app import create_app  # noqa: F401  (app 已由 fixture 创建)
        from services.task_budget_compiler import budget_dict_for
        from api.tasks.task_work_routing import apply_routing_fields_on_create
        patch, err = apply_routing_fields_on_create({
            'budget': {'tokens_max': 50000, 'time_seconds_max': 1800,
                       'on_overrun': 'stop', 'note': '先做核心'},
        })
        assert err is None
        task = _task(env, **patch)
        assert budget_dict_for(task)['tokens_max'] == 50000
        # 旧读取口径（旧客户端/旧前端）仍拿到一致的值
        assert task.token_budget == 50000
        assert task.time_budget_seconds == 1800
        assert task.budget_policy['on_overrun'] == 'stop'

    def test_legacy_fields_also_write_v2(self, env):
        from services.task_budget_compiler import budget_dict_for
        from api.tasks.task_work_routing import apply_routing_fields_on_create
        patch, err = apply_routing_fields_on_create({
            'token_budget': 7000, 'budget_policy': {'on_overrun': 'ask'},
        })
        assert err is None
        task = _task(env, **patch)
        v2 = budget_dict_for(task)
        assert v2['tokens_max'] == 7000
        assert v2['on_overrun'] == 'ask'

    def test_invalid_v2_budget_rejected(self, env):
        from api.tasks.task_work_routing import apply_routing_fields_on_create
        _, err = apply_routing_fields_on_create({
            'budget': {'tokens_max': -5},
        })
        # 负数被归一化丢弃（入口层不静默接受非法值）
        patch, err = apply_routing_fields_on_create({'budget': {'tokens_max': -5}})
        assert err is None and 'budget' not in patch

        _, err2 = apply_routing_fields_on_create({
            'budget': {'on_overrun': 'explode'},
        })
        assert err2 and 'on_overrun' in err2


class TestPlatformFallback:
    def test_lease_signal_only_for_stop_or_ask(self, env):
        from services.task_budget_enforcement import lease_signal
        task = _task(env, budget={"tokens_max": 100, "on_overrun": 'stop'})
        task.budget_used_tokens = 200
        db.session.commit()
        signal = lease_signal(task)
        assert signal and signal['overrun'] is True
        assert signal['on_overrun'] == 'stop'

        task2 = _task(env, budget={"tokens_max": 100, "on_overrun": 'report'})
        task2.budget_used_tokens = 200
        db.session.commit()
        assert lease_signal(task2) is None

    def test_lease_renew_carries_budget_exceeded(self, env, client):
        user = env["user"]
        agent = Agent(name="worker", workspace_id=env["org"].id, owner_id=user.id,
                      creator_user_id=user.id, runner_enabled=True, status=AgentStatus.ACTIVE)
        db.session.add(agent)
        db.session.commit()
        key_row, raw_key = AgentKey.generate_key(
            name="k", workspace_id=env["org"].id, agent_id=agent.id, created_by_user_id=user.id)
        db.session.add(key_row)
        db.session.commit()
        auth = client.post(f"{BASE}/agent/auth/introspect", json={"agent_key": raw_key})
        headers = {"Authorization": f"Bearer {auth.get_json()['data']['access_token']}"}

        task = _task(env, budget={"tokens_max": 100, "on_overrun": 'stop'})
        task.budget_used_tokens = 500
        db.session.commit()
        # 建 attempt + lease 才能续约
        from models import AgentTaskAttempt, AgentTaskLease, AgentTaskAttemptState
        from datetime import datetime, timedelta
        now = datetime.utcnow()
        db.session.add(AgentTaskAttempt(
            attempt_id='att-x', task_id=task.id, agent_id=agent.id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-x', started_at=now))
        db.session.add(AgentTaskLease(
            task_id=task.id, attempt_id='att-x', lease_id='lea-x',
            agent_id=agent.id, workspace_id=env["org"].id, active=True,
            expires_at=now + timedelta(seconds=300), version=1,
            created_by='test'))
        db.session.commit()
        resp = client.post(f"{BASE}/agent/tasks/{task.id}/lease/renew",
                           headers=headers, json={'attempt_id': 'att-x', 'lease_id': 'lea-x'})
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()['data']
        assert data['budget_exceeded']['overrun'] is True

    def test_budget_exceeded_failure_writes_approval_event(self, env):
        from services.failure_recovery import handle_failed_commit
        agent = Agent(name="a", workspace_id=env["org"].id, owner_id=env["user"].id,
                      creator_user_id=env["user"].id)
        db.session.add(agent)
        db.session.commit()
        task = _task(env, budget={"tokens_max": 100})
        task.budget_used_tokens = 100
        db.session.commit()
        result = handle_failed_commit(
            task, agent, attempt_id='att-bx',
            failure_code='BUDGET_EXCEEDED', failure_reason='token 预算已耗尽',
        )
        assert result['action'] == 'escalated_budget_exceeded'
        events = AgentTaskEvent.query.filter_by(
            task_id=task.id, event_type='interaction_request').all()
        assert events
        assert events[-1].payload['interaction_type'] == 'budget_exceeded'

        # 幂等：同一任务第二次失败不再重复打扰人
        result2 = handle_failed_commit(
            task, agent, attempt_id='att-bx2',
            failure_code='BUDGET_EXCEEDED', failure_reason='token 预算已耗尽',
        )
        assert result2['action'] == 'escalated_budget_exceeded'
        assert result2['budget_event'] is None

    def test_classify_budget_exceeded(self):
        from services.failure_recovery import classify_failure
        assert classify_failure('BUDGET_EXCEEDED', '') == 'budget_exceeded'
        assert classify_failure('', 'Token 预算已耗尽') == 'budget_exceeded'
        assert classify_failure('', 'max_budget_usd reached') == 'budget_exceeded'


class TestLiveDefectRegressions:
    """LIVE 实测暴露的两个缺陷的回归（2026-12-15）。

    1. 陈旧 ACTIVE attempt（ended_at=NULL、无活跃租约）被按 now 计时，
       导致任务 30 秒即被判「时长超支」——必须只统计真实在跑的 attempt；
    2. 超支 failed → REVIEW → 又被 pull 领走，30 秒一轮无限重派——
       超支且 stop/ask 的任务必须暂停派发。
    """

    def test_stale_open_attempt_is_not_counted(self, env):
        from datetime import datetime, timedelta
        from models import AgentTaskAttempt, AgentTaskAttemptState
        from services.task_budget_service import attempts_seconds

        task = _task(env)
        agent = Agent(name="a2", workspace_id=env["org"].id, owner_id=env["user"].id,
                      creator_user_id=env["user"].id)
        db.session.add(agent)
        db.session.commit()
        # 40 分钟前开始、从未结束、且没有活跃租约 → 陈旧行，不得计时
        db.session.add(AgentTaskAttempt(
            attempt_id='att-stale', task_id=task.id, agent_id=agent.id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-stale', started_at=datetime.utcnow() - timedelta(minutes=40)))
        db.session.commit()
        assert attempts_seconds(task.id) == 0

    def test_live_attempt_is_counted_when_lease_active(self, env):
        from datetime import datetime, timedelta
        from models import AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease
        from services.task_budget_service import attempts_seconds

        task = _task(env)
        agent = Agent(name="a3", workspace_id=env["org"].id, owner_id=env["user"].id,
                      creator_user_id=env["user"].id)
        db.session.add(agent)
        db.session.commit()
        now = datetime.utcnow()
        db.session.add(AgentTaskAttempt(
            attempt_id='att-live', task_id=task.id, agent_id=agent.id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-live', started_at=now - timedelta(seconds=90)))
        db.session.add(AgentTaskLease(
            task_id=task.id, attempt_id='att-live', lease_id='lea-live',
            agent_id=agent.id, workspace_id=env["org"].id, active=True,
            expires_at=now + timedelta(seconds=60), version=1, created_by='test'))
        db.session.commit()
        assert 85 <= attempts_seconds(task.id) <= 95

    def test_orphan_open_attempt_not_counted_when_other_attempt_is_live(self, env):
        """LIVE 实测缺陷（2026-12-16）：历史孤儿 attempt 不得随新租约一起计时。

        场景：提交被预算门 409 拒绝 / daemon 崩溃，留下多个 ended_at=NULL 的
        ACTIVE attempt（各自租约早已过期）；之后新 attempt 拿到活跃租约。
        旧实现用「任务级只要有任意活跃租约」判定，把全部孤儿行都按 now 计时，
        任务几十秒即判「时长超支」→ failed → REVIEW → 重派 → 无限循环
        （实测每轮 5s、攒下 83 个 attempt、1 个任务被重派 40+ 次）。
        """
        from datetime import datetime, timedelta
        from models import AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease
        from services.task_budget_service import attempts_seconds

        task = _task(env)
        agent = Agent(name="a4", workspace_id=env["org"].id, owner_id=env["user"].id,
                      creator_user_id=env["user"].id)
        db.session.add(agent)
        db.session.commit()
        now = datetime.utcnow()
        # 40 分钟前开始的孤儿 attempt：租约已过期，ended_at 永远为空
        db.session.add(AgentTaskAttempt(
            attempt_id='att-orphan', task_id=task.id, agent_id=agent.id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-orphan', started_at=now - timedelta(minutes=40)))
        db.session.add(AgentTaskLease(
            task_id=task.id, attempt_id='att-orphan', lease_id='lea-orphan',
            agent_id=agent.id, workspace_id=env["org"].id, active=False,
            expires_at=now - timedelta(minutes=39), version=1, created_by='test'))
        # 新 attempt：租约活跃，只跑了 10 秒
        db.session.add(AgentTaskAttempt(
            attempt_id='att-fresh', task_id=task.id, agent_id=agent.id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-fresh', started_at=now - timedelta(seconds=10)))
        db.session.add(AgentTaskLease(
            task_id=task.id, attempt_id='att-fresh', lease_id='lea-fresh',
            agent_id=agent.id, workspace_id=env["org"].id, active=True,
            expires_at=now + timedelta(minutes=5), version=1, created_by='test'))
        db.session.commit()
        # 只算新 attempt 的 10 秒；孤儿行不得计时（旧实现会得到 ~2400s）
        assert 5 <= attempts_seconds(task.id) <= 15

    def test_pull_skips_over_budget_stop_task(self, env):
        from api.agent_runtime_pull import _task_budget_exhausted
        task = _task(env, budget={"tokens_max": 100, "on_overrun": 'stop'})
        task.budget_used_tokens = 200
        db.session.commit()
        assert _task_budget_exhausted(task) is True

        task2 = _task(env, budget={"tokens_max": 100, "on_overrun": 'report'})
        task2.budget_used_tokens = 200
        db.session.commit()
        assert _task_budget_exhausted(task2) is False

    def test_pull_allows_task_without_budget(self, env):
        from api.agent_runtime_pull import _task_budget_exhausted
        assert _task_budget_exhausted(_task(env)) is False


class TestDoneGate:
    """完成门（§3.3 c）：防止「单次推理超上限却标记 DONE」的静默超支。

    这一条来自 LIVE 实测：token 上限 300、实际 19,243 tokens，任务却 DONE。
    本地硬闸按工具调用判定看不到单次推理开销，续约信号 30s 一轮赶不上短任务，
    完成门是最后一道防线。
    """

    def test_no_gate_when_within_budget(self, env):
        from services.task_budget_enforcement import done_gate
        task = _task(env, budget={"tokens_max": 10000})
        task.budget_used_tokens = 100
        db.session.commit()
        assert done_gate(task) is None

    def test_stop_policy_requires_ack(self, env):
        from services.task_budget_enforcement import done_gate
        task = _task(env, budget={"tokens_max": 100, "on_overrun": 'stop'})
        task.budget_used_tokens = 5000
        db.session.commit()
        gate = done_gate(task)
        assert gate and gate['requires_ack'] is True
        assert gate['code'] == 'BUDGET_ACK_REQUIRED'
        assert 'tokens' in gate['budget']['overrun_dimensions']

    def test_ack_releases_the_gate(self, env):
        from services.task_budget_enforcement import done_gate
        from models import AgentTaskEvent
        task = _task(env, budget={"tokens_max": 100, "on_overrun": 'stop'})
        task.budget_used_tokens = 5000
        db.session.commit()
        from datetime import datetime
        db.session.add(AgentTaskEvent(
            task_id=task.id, attempt_id='', agent_id=None,
            workspace_id=env["org"].id, event_type='interaction_approval',
            seq=1, event_timestamp=datetime.utcnow(),
            payload={'interaction_type': 'budget_overrun_ack', 'status': 'acknowledged'},
            message='ack', created_by='user:1'))
        db.session.commit()
        assert done_gate(task) is None

    def test_report_policy_records_event_but_does_not_block(self, env):
        from services.task_budget_enforcement import done_gate
        task = _task(env, budget={"tokens_max": 100, "on_overrun": 'report'})
        task.budget_used_tokens = 5000
        db.session.commit()
        assert done_gate(task) is None
        events = AgentTaskEvent.query.filter_by(
            task_id=task.id, event_type='interaction_request').all()
        assert any((e.payload or {}).get('interaction_type') == 'budget_exceeded'
                   for e in events)


class TestDoneGateCommitPersistence:
    """完成门拒绝时必须落库（LIVE 实测缺陷：409 后事务回滚 → 用量与事件全丢）。"""

    def test_commit_gate_persists_usage_and_event(self, env, client):
        from datetime import datetime, timedelta
        from models import AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease

        user = env["user"]
        agent = Agent(name="w2", workspace_id=env["org"].id, owner_id=user.id,
                      creator_user_id=user.id, runner_enabled=True, status=AgentStatus.ACTIVE)
        db.session.add(agent)
        db.session.commit()
        key_row, raw_key = AgentKey.generate_key(
            name="k2", workspace_id=env["org"].id, agent_id=agent.id, created_by_user_id=user.id)
        db.session.add(key_row)
        db.session.commit()
        auth = client.post(f"{BASE}/agent/auth/introspect", json={"agent_key": raw_key})
        headers = {"Authorization": f"Bearer {auth.get_json()['data']['access_token']}",
                   "Idempotency-Key": "gate-1"}

        task = _task(env, budget={"tokens_max": 300, "on_overrun": 'stop'})
        now = datetime.utcnow()
        db.session.add(AgentTaskAttempt(
            attempt_id='att-g', task_id=task.id, agent_id=agent.id,
            workspace_id=env["org"].id, state=AgentTaskAttemptState.ACTIVE,
            lease_id='lea-g', started_at=now))
        db.session.add(AgentTaskLease(
            task_id=task.id, attempt_id='att-g', lease_id='lea-g',
            agent_id=agent.id, workspace_id=env["org"].id, active=True,
            expires_at=now + timedelta(seconds=600), version=1, created_by='test'))
        db.session.commit()

        resp = client.post(f"{BASE}/agent/tasks/{task.id}/commit", headers=headers, json={
            "attempt_id": "att-g", "lease_id": "lea-g", "status": "succeeded",
            "budget_usage": {"tokens_used": 20000, "seconds_used": 5,
                             "cost_usd": 0.08, "turns_used": 2},
        })
        assert resp.status_code == 409, resp.get_json()
        assert resp.get_json()["error_details"]["code"] == "BUDGET_ACK_REQUIRED"

        # 关键：被拒后用量与审批事件仍然落库（不是回滚成静默）
        db.session.refresh(task)
        assert task.budget_used_tokens == 20000
        assert task.status != TaskStatus.DONE
        events = AgentTaskEvent.query.filter_by(
            task_id=task.id, event_type='interaction_request').all()
        assert any((e.payload or {}).get('interaction_type') == 'budget_exceeded'
                   for e in events)
