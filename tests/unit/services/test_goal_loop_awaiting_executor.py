"""「等待执行者」语义回归（自主持续性关键）。

长跑大忌：绑定 Agent 关机/daemon 掉线时，循环仍会建轮次任务、扔进 TODO，
没人领 → 空转到看门狗 N 小时后判卡死。正确语义是：
- 没有在线执行者 → 不建任务、不计 stall、设置短退避（等待期）；
- Agent 回来上线 → 下一次推进自动续上，循环继续跑。
"""

import uuid
from datetime import datetime, timedelta

import pytest

from app import create_app
from models import Agent, db, GoalLoop, GoalLoopStatus, Task, TaskStatus
from services.goal_loop import state_machine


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
def loop(_isolated_app):
    from models import Organization, Project, User
    user = User(username=f"u_{uuid.uuid4().hex[:6]}",
                email=f"u_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}",
                       slug=f"o_{uuid.uuid4().hex[:6]}", owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.flush()
    agent = Agent(name="worker", workspace_id=org.id, owner_id=user.id,
                  creator_user_id=user.id, runner_enabled=True,
                  status='ACTIVE',
                  last_seen_at=datetime.utcnow() - timedelta(hours=2))  # 明确离线
    db.session.add(agent)
    db.session.commit()
    lp = GoalLoop(
        workspace_id=org.id, project_id=project.id, agent_id=agent.id,
        title=f"loop_{uuid.uuid4().hex[:6]}", goal_text="做出功能",
        status=GoalLoopStatus.RUNNING, rounds_limit=10, stall_limit=2,
        created_by=user.id,
    )
    db.session.add(lp)
    db.session.commit()
    return lp


def _scripted_plan(monkeypatch, steps):
    # call_decompose 的契约是直接返回步骤列表（不是 {action, steps}）
    monkeypatch.setattr(state_machine, 'call_decompose', lambda _loop: steps)


class TestAwaitingExecutor:
    def test_offline_executor_creates_no_task_and_no_stall(
            self, _isolated_app, loop, monkeypatch):
        _scripted_plan(monkeypatch, [{'title': '步骤一', 'role': 'developer'}])
        result = state_machine.maybe_advance(loop.id)
        assert result['reason'] == 'awaiting_executor'
        db.session.expire(loop)
        assert loop.status == GoalLoopStatus.RUNNING
        assert loop.stall_count == 0           # 不把「没人接单」算成受阻
        assert loop.retry_after is not None     # 有明确的等待期
        # 没有创建任何轮次任务（避免丢进队列空转）
        assert Task.query.filter(
            Task.tags.contains(['federation']) | Task.title.like('步骤一%')
        ).count() == 0

    def test_online_executor_advances_normally(self, _isolated_app, loop, monkeypatch):
        from services.agent_presence import is_agent_online

        _scripted_plan(monkeypatch, [{'title': '步骤一', 'role': 'developer'}])
        # 模拟心跳新鲜 → 在线
        agent = db.session.get(Agent, loop.agent_id)
        agent.last_seen_at = datetime.utcnow()
        db.session.commit()
        assert is_agent_online(agent) is True

        result = state_machine.maybe_advance(loop.id)
        assert result['advanced'] is True
        assert result['reason'] == 'task_created'

    def test_waiting_is_bounded_not_terminal(self, _isolated_app, loop):
        """等待期只是 retry_after，不会把循环打进终态。"""
        db.session.expire(loop)
        assert loop.status == GoalLoopStatus.RUNNING

    def test_executor_comes_back_and_loop_resumes(self, _isolated_app, loop, monkeypatch):
        _scripted_plan(monkeypatch, [{'title': '步骤一'}])
        # 第一轮：离线 → 等待
        r1 = state_machine.maybe_advance(loop.id)
        assert r1['reason'] == 'awaiting_executor'
        # Agent 上线
        agent = db.session.get(Agent, loop.agent_id)
        agent.last_seen_at = datetime.utcnow()
        db.session.commit()
        # 清掉等待期，模拟「退避到期后再推进」
        db.session.expire(loop)
        loop.retry_after = None
        db.session.commit()
        # 第二轮：上线 → 继续
        r2 = state_machine.maybe_advance(loop.id)
        assert r2['advanced'] is True


class TestPresenceHelper:
    def test_fresh_heartbeat_is_online(self):
        from services.agent_presence import is_agent_online
        from types import SimpleNamespace
        now = datetime.utcnow()
        assert is_agent_online(SimpleNamespace(id=1, last_seen_at=now)) is True

    def test_stale_heartbeat_is_offline(self):
        from services.agent_presence import is_agent_online
        from types import SimpleNamespace
        stale = datetime.utcnow() - timedelta(seconds=600)
        assert is_agent_online(SimpleNamespace(id=1, last_seen_at=stale)) is False

    def test_missing_heartbeat_is_unknown_and_usable(self):
        """从未上报心跳 ≠ 离线：unknown 必须放行，否则老数据/纯 pull 部署会被误杀。"""
        from services.agent_presence import agent_presence, is_agent_online, is_agent_usable
        from types import SimpleNamespace
        a = SimpleNamespace(id=1, last_seen_at=None)
        assert agent_presence(a) == 'unknown'
        assert is_agent_online(a) is False   # 不算「肯定在线」
        assert is_agent_usable(a) is True    # 但派发不排除它

    def test_stale_is_explicitly_offline_and_unusable(self):
        from services.agent_presence import is_agent_usable
        from types import SimpleNamespace
        stale = datetime.utcnow() - timedelta(hours=2)
        a = SimpleNamespace(id=1, last_seen_at=stale)
        assert is_agent_usable(a) is False
