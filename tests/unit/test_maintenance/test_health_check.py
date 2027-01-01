"""maintenance 维护端点的回归测试（validate 指定的路径）。

重点覆盖 T3 新增行为：`POST /agents/maintenance/health-check` 里挂的
「回收过期 AgentTaskLease 并把无租约的 IN_PROGRESS 任务放回 TODO」。
"""

import datetime as dt
import itertools
import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"

_TASK_ID = itertools.count(9_300_001)


@pytest.fixture(autouse=True)
def _clean_tables(db_session):
    """租赁/attempt 不会被级联删除，先清干净再跑，避免手工 id 撞唯一。"""
    from models import (AgentTaskAttempt, AgentTaskLease, Notification,
                        Task, TaskHistory)
    db_session.query(AgentTaskLease).delete(synchronize_session=False)
    db_session.query(AgentTaskAttempt).delete(synchronize_session=False)
    db_session.query(TaskHistory).delete(synchronize_session=False)
    db_session.query(Notification).delete(synchronize_session=False)
    db_session.query(Task).filter(Task.id >= 9_300_000).delete(
        synchronize_session=False)
    db_session.commit()
    yield
    db_session.rollback()
    db_session.query(AgentTaskLease).delete(synchronize_session=False)
    db_session.query(AgentTaskAttempt).delete(synchronize_session=False)
    db_session.query(TaskHistory).delete(synchronize_session=False)
    db_session.query(Notification).delete(synchronize_session=False)
    db_session.query(Task).filter(Task.id >= 9_300_000).delete(
        synchronize_session=False)
    db_session.commit()


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session):
    from models import User
    user = User(username=f"mt_{uuid.uuid4().hex[:8]}",
                email=f"mt_{uuid.uuid4().hex[:6]}@t.io")
    db_session.add(user)
    db_session.commit()
    return user


def _make_in_progress_task_with_expired_lease(db_session, user):
    """组织 + Agent + 项目 + 到期的 pull 租约，返回 (org, task, lease_id, attempt_id)"""
    from models import (Agent, AgentStatus, AgentTaskAttempt,
                        AgentTaskAttemptState, AgentTaskLease, Organization,
                        Project, Task, TaskStatus)
    from api.agent_common import generate_id

    org = Organization(name=f"mo_{uuid.uuid4().hex[:8]}",
                       slug=f"mo-{uuid.uuid4().hex[:8]}", owner_id=user.id)
    db_session.add(org)
    db_session.commit()

    agent = Agent(name=f"ma_{uuid.uuid4().hex[:8]}",
                  display_name="Maintenance Agent",
                  workspace_id=org.id, creator_user_id=user.id,
                  status=AgentStatus.ACTIVE, runner_enabled=True,
                  auto_run_enabled=True,
                  last_seen_at=dt.datetime.utcnow())
    db_session.add(agent)
    db_session.commit()

    project = Project(name=f"mp_{uuid.uuid4().hex[:8]}")
    project.owner_id = user.id
    project.organization_id = org.id
    db_session.add(project)
    db_session.commit()

    task_id = next(_TASK_ID)
    task = Task(id=task_id, title=f"mt task {task_id}", content="x",
                status=TaskStatus.IN_PROGRESS, priority="MEDIUM",
                project_id=project.id, owner_id=org.id, is_ai_task=True)
    db_session.add(task)
    db_session.commit()

    now = dt.datetime.utcnow()
    attempt_id = generate_id('att')
    lease_id = generate_id('lea')
    db_session.add(AgentTaskAttempt(
        attempt_id=attempt_id, task_id=task.id, agent_id=agent.id,
        workspace_id=org.id, lease_id=lease_id,
        state=AgentTaskAttemptState.ACTIVE, started_at=now,
        created_by='test'))
    db_session.add(AgentTaskLease(
        lease_id=lease_id, task_id=task.id, attempt_id=attempt_id,
        agent_id=agent.id, workspace_id=org.id,
        expires_at=now - dt.timedelta(minutes=5), active=True,
        created_by='test'))
    db_session.commit()
    return org, task, lease_id, attempt_id


def test_health_check_returns_summary_without_error(client, db_session):
    """既有的 health-check 冒烟：无脏数据时也返回 200 与计数为 0 的汇总。"""
    user = _make_user(db_session)
    resp = client.post(f"{BASE_URL}/agents/maintenance/health-check",
                       json={}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["reclaimed_agent_leases"] == 0
    assert data["released_task_ids"] == []
    for key in ("stale_agents", "expired_leases", "escalated_tasks"):
        assert key in data


def test_health_check_releases_task_after_lease_expiry(client, db_session):
    """过期租约 → health-check 顺手回收，且任务回到 TODO（T3 核心行为）。"""
    from models import AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease, Task, TaskStatus

    user = _make_user(db_session)
    org, task, lease_id, attempt_id = _make_in_progress_task_with_expired_lease(
        db_session, user)

    resp = client.post(f"{BASE_URL}/agents/maintenance/health-check",
                       json={}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["reclaimed_agent_leases"] == 1
    assert task.id in data["released_task_ids"]

    db_session.expire_all()
    lease = db_session.query(AgentTaskLease).filter_by(lease_id=lease_id).first()
    assert lease.active is False
    attempt = db_session.query(AgentTaskAttempt).filter_by(
        attempt_id=attempt_id).first()
    assert attempt.state == AgentTaskAttemptState.ABORTED
    assert db_session.get(Task, task.id).status == TaskStatus.TODO


def test_health_check_is_idempotent(client, db_session):
    """连跑两次：第二次没有过期租约可回收，任务状态不被反复改。"""
    from models import Task, TaskStatus

    user = _make_user(db_session)
    _org, task, _lease_id, _attempt_id = _make_in_progress_task_with_expired_lease(
        db_session, user)

    first = client.post(f"{BASE_URL}/agents/maintenance/health-check",
                        json={}, headers=_headers(user)).get_json()["data"]
    assert first["reclaimed_agent_leases"] == 1

    second = client.post(f"{BASE_URL}/agents/maintenance/health-check",
                         json={}, headers=_headers(user))
    assert second.status_code == 200
    data = second.get_json()["data"]
    assert data["reclaimed_agent_leases"] == 0
    assert data["released_task_ids"] == []
    db_session.expire_all()
    assert db_session.get(Task, task.id).status == TaskStatus.TODO


def test_health_check_does_not_touch_other_users_orgs(client, db_session):
    """作用域边界：A 调 health-check 不能回收 B 组织里的过期租约。

    这是普通用户可调的端点，无范围过滤会变成「任何登录用户都能把别人
    正在跑的任务打回 TODO」。
    """
    from models import AgentTaskLease, Task, TaskStatus

    owner = _make_user(db_session)
    other = _make_user(db_session)
    _org, other_task, other_lease_id, _aid = _make_in_progress_task_with_expired_lease(
        db_session, other)
    _org2, own_task, own_lease_id, _aid2 = _make_in_progress_task_with_expired_lease(
        db_session, owner)

    resp = client.post(f"{BASE_URL}/agents/maintenance/health-check",
                       json={}, headers=_headers(owner))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["reclaimed_agent_leases"] == 1
    assert data["released_task_ids"] == [own_task.id]

    db_session.expire_all()
    # 自己的被回收
    assert db_session.query(AgentTaskLease).filter_by(
        lease_id=own_lease_id).first().active is False
    assert db_session.get(Task, own_task.id).status == TaskStatus.TODO
    # 别人的原样不动
    assert db_session.query(AgentTaskLease).filter_by(
        lease_id=other_lease_id).first().active is True
    assert db_session.get(Task, other_task.id).status == TaskStatus.IN_PROGRESS
