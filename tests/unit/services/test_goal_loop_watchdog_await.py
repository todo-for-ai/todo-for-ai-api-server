"""看门狗在等待执行者期间的幂等推进。"""
import uuid
from datetime import datetime, timedelta
import pytest
from app import create_app
from models import Agent, db, GoalLoop, GoalLoopStatus


@pytest.fixture(scope="function", autouse=True)
def _iso():
    app = create_app("testing")
    app.config.update({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                       "SQLALCHEMY_ENGINE_OPTIONS": {}})
    ctx = app.app_context(); ctx.push(); db.create_all()
    yield app
    db.session.remove(); db.drop_all(); ctx.pop()


def _mk(stale_hours=None):
    from models import Organization, Project, User
    u = User(username=f"u_{uuid.uuid4().hex[:6]}", email=f"u_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(u); db.session.flush()
    o = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}", owner_id=u.id)
    db.session.add(o); db.session.flush()
    p = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=u.id, organization_id=o.id)
    db.session.add(p); db.session.flush()
    seen = (datetime.utcnow() - timedelta(hours=stale_hours)) if stale_hours else None
    a = Agent(name="w", workspace_id=o.id, owner_id=u.id, creator_user_id=u.id,
              runner_enabled=True, status='ACTIVE', last_seen_at=seen)
    db.session.add(a); db.session.commit()
    lp = GoalLoop(workspace_id=o.id, project_id=p.id, agent_id=a.id,
                  title=f"l_{uuid.uuid4().hex[:6]}", goal_text="g",
                  status=GoalLoopStatus.RUNNING, rounds_limit=3, stall_limit=2, created_by=u.id)
    db.session.add(lp); db.session.commit()
    return lp, a, p


def test_watchdog_kicks_after_executor_returns(monkeypatch):
    from services.goal_loop import state_machine, watchdog
    lp, a, _ = _mk(stale_hours=2)

    # 规划器给一个步骤；等待期设为已过期，模拟「退避到点」
    monkeypatch.setattr(state_machine, 'call_decompose', lambda _l: [{'title': 's1'}])
    lp.retry_after = datetime.utcnow() - timedelta(seconds=1)
    db.session.commit()

    # 等待期间：看门狗不推进（无活跃任务，但 retry_after 未到 / 已到则推进）
    swept = watchdog.watchdog_sweep()
    db.session.expire(lp)
    # 离线 → maybe_advance 会再次置 await；但至少不会把循环判死
    assert lp.status == GoalLoopStatus.RUNNING

    # Agent 上线后，看门狗下一轮应推进出任务
    a.last_seen_at = datetime.utcnow()
    db.session.commit()
    db.session.expire(lp)
    lp.retry_after = None
    db.session.commit()
    swept2 = watchdog.watchdog_sweep()
    db.session.expire(lp)
    assert lp.status == GoalLoopStatus.RUNNING
    assert lp.last_task_id is not None, f"sweep={swept2}"
