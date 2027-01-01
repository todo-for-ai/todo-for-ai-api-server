"""services/lease_reclaim.reclaim_orphan_tasks 的测试：孤儿任务回收 + 幂等。

「孤儿」= 状态 IN_PROGRESS、但没有任何未过期活跃租约、且 updated_at 已超过宽限期。
典型来源：旧数据、派发中途异常提交、人工改状态、评审/grooming 置 IN_PROGRESS 却没配租约。
A 路径（reclaim_expired_leases）从「过期租约」倒推，永远抓不到这类任务。

覆盖：
1. 超过宽限期的孤儿回 TODO 并写历史（changed_by=system_orphan_reclaim）；
2. 未超过宽限期的孤儿不动（刚派发/租约正在建立的窗口）；
3. 有未过期活跃租约的 IN_PROGRESS 任务不动（真在干活）；
4. 回收幂等：第二次调用不改状态、不重复写历史；
5. workspace / project_ids 范围限定生效，空范围退化为「什么都不动」；
6. maintenance health-check 端点一路跑通并把 orphan_reclaimed_tasks 回给调用方。
"""

import datetime as dt
import itertools
import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"
_TASK_BASE = 9_400_000
_IDS = itertools.count(_TASK_BASE + 1)


@pytest.fixture(autouse=True)
def _clean(db_session):
    from models import (AgentTaskAttempt, AgentTaskLease, Notification,
                        Task, TaskHistory)
    db_session.query(AgentTaskLease).delete(synchronize_session=False)
    db_session.query(AgentTaskAttempt).delete(synchronize_session=False)
    db_session.query(TaskHistory).filter(
        TaskHistory.task_id >= _TASK_BASE).delete(synchronize_session=False)
    db_session.query(Notification).delete(synchronize_session=False)
    db_session.query(Task).filter(Task.id >= _TASK_BASE).delete(
        synchronize_session=False)
    db_session.commit()
    yield
    db_session.rollback()
    db_session.query(AgentTaskLease).delete(synchronize_session=False)
    db_session.query(AgentTaskAttempt).delete(synchronize_session=False)
    db_session.query(TaskHistory).filter(
        TaskHistory.task_id >= _TASK_BASE).delete(synchronize_session=False)
    db_session.query(Notification).delete(synchronize_session=False)
    db_session.query(Task).filter(Task.id >= _TASK_BASE).delete(
        synchronize_session=False)
    db_session.commit()


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _mk_user(db_session):
    from models import User
    user = User(username=f"or_{uuid.uuid4().hex[:8]}",
                email=f"or_{uuid.uuid4().hex[:6]}@t.io")
    db_session.add(user)
    db_session.commit()
    return user


def _mk_org(db_session, user):
    from models import Organization
    slug = f"orphan-{uuid.uuid4().hex[:8]}"
    org = Organization(name=f"孤儿回收组织 {slug}", slug=slug, owner_id=user.id)
    db_session.add(org)
    db_session.commit()
    return org


def _mk_project(db_session, user, org):
    from models import Project
    project = Project(name=f"孤儿回收项目 {uuid.uuid4().hex[:6]}",
                      owner_id=user.id, organization_id=org.id)
    db_session.add(project)
    db_session.commit()
    return project


def _mk_agent(db_session, org, user):
    from models import Agent, AgentStatus
    agent = Agent(name=f"or_agent_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                  creator_user_id=user.id,
                  workspace_id=org.id, status=AgentStatus.ACTIVE)
    db_session.add(agent)
    db_session.commit()
    return agent


def _mk_task(db_session, project, user, *, status, updated_at=None, title=None):
    from models import Task, TaskStatus
    task = Task(id=next(_IDS), project_id=project.id, owner_id=user.id,
                title=title or f"孤儿任务 {uuid.uuid4().hex[:6]}",
                content='content', status=status, priority='MEDIUM')
    if updated_at is not None:
        task.updated_at = updated_at
    db_session.add(task)
    db_session.commit()
    return task


def _add_live_lease(db_session, task, agent, *, minutes=30):
    from models import AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease
    from api.agent_common import generate_id
    now = dt.datetime.utcnow()
    attempt_id, lease_id = generate_id('att'), generate_id('lea')
    db_session.add(AgentTaskAttempt(
        attempt_id=attempt_id, task_id=task.id, agent_id=agent.id,
        workspace_id=agent.workspace_id, lease_id=lease_id,
        state=AgentTaskAttemptState.ACTIVE, started_at=now, created_by='test'))
    db_session.add(AgentTaskLease(
        lease_id=lease_id, task_id=task.id, attempt_id=attempt_id,
        agent_id=agent.id, workspace_id=agent.workspace_id,
        expires_at=now + dt.timedelta(minutes=minutes), active=True,
        created_by='test'))
    db_session.commit()


def _fixture_chain(db_session, *, slug='a'):
    from models import TaskStatus
    user = _mk_user(db_session)
    org = _mk_org(db_session, user)
    project = _mk_project(db_session, user, org)
    agent = _mk_agent(db_session, org, user)
    return user, org, project, agent, TaskStatus


def test_releases_orphan_task_past_grace(db_session):
    """IN_PROGRESS + 无任何租约 + updated_at 超宽限期 → 回 TODO 并写历史。"""
    from models import Task, TaskStatus, TaskHistory
    from services.lease_reclaim import reclaim_orphan_tasks, ORPHAN_HISTORY_ACTOR

    user, org, project, _agent, TaskStatusE = _fixture_chain(db_session)
    now = dt.datetime.utcnow()
    orphan = _mk_task(db_session, project, user, status=TaskStatusE.IN_PROGRESS,
                      updated_at=now - dt.timedelta(hours=2))
    silent = _mk_task(db_session, project, user, status=TaskStatusE.TODO)

    summary = reclaim_orphan_tasks(project_ids=[project.id], now=now)

    assert summary['orphan_released'] == [orphan.id]
    db_session.expire_all()
    assert db_session.get(Task, orphan.id).status == TaskStatus.TODO
    assert db_session.get(Task, silent.id).status == TaskStatus.TODO  # 本来就不是 IN_PROGRESS
    history = db_session.query(TaskHistory).filter_by(task_id=orphan.id).all()
    assert len(history) == 1
    assert history[0].changed_by == ORPHAN_HISTORY_ACTOR
    assert (history[0].old_value, history[0].new_value) == ('IN_PROGRESS', 'TODO')
    assert '活跃租约' in (history[0].comment or '')


def test_keeps_orphan_inside_grace_window(db_session):
    """刚被置 IN_PROGRESS、updated_at 在宽限期内 → 不动（避免误回收）。"""
    from models import Task, TaskStatus
    from services.lease_reclaim import reclaim_orphan_tasks

    user, org, project, _agent, _TS = _fixture_chain(db_session)
    now = dt.datetime.utcnow()
    fresh = _mk_task(db_session, project, user, status=TaskStatus.IN_PROGRESS,
                     updated_at=now - dt.timedelta(seconds=90))

    summary = reclaim_orphan_tasks(project_ids=[project.id], now=now,
                                  grace_seconds=1800)

    assert summary['orphan_released'] == []
    db_session.expire_all()
    assert db_session.get(Task, fresh.id).status == TaskStatus.IN_PROGRESS


def test_keeps_task_with_live_lease(db_session):
    """有未过期活跃租约的 IN_PROGRESS 任务不算孤儿，不能被回收。"""
    from models import Task, TaskStatus
    from services.lease_reclaim import reclaim_orphan_tasks

    user, org, project, agent, _TS = _fixture_chain(db_session)
    now = dt.datetime.utcnow()
    running = _mk_task(db_session, project, user, status=TaskStatus.IN_PROGRESS,
                       updated_at=now - dt.timedelta(hours=3))
    _add_live_lease(db_session, running, agent)

    summary = reclaim_orphan_tasks(project_ids=[project.id], now=now)

    assert summary['orphan_released'] == []
    db_session.expire_all()
    assert db_session.get(Task, running.id).status == TaskStatus.IN_PROGRESS


def test_reclaim_is_idempotent(db_session):
    """第二次调用：任务已是 TODO（不在候选），不改状态、不重复写历史。"""
    from models import ActionType, Task, TaskHistory, TaskStatus
    from services.lease_reclaim import reclaim_orphan_tasks, ORPHAN_HISTORY_ACTOR

    user, org, project, _agent, _TS = _fixture_chain(db_session)
    now = dt.datetime.utcnow()
    orphan = _mk_task(db_session, project, user, status=TaskStatus.IN_PROGRESS,
                      updated_at=now - dt.timedelta(hours=2))

    first = reclaim_orphan_tasks(project_ids=[project.id], now=now)
    second = reclaim_orphan_tasks(project_ids=[project.id], now=now)

    assert first['orphan_released'] == [orphan.id]
    assert second['orphan_released'] == []
    db_session.expire_all()
    assert db_session.get(Task, orphan.id).status == TaskStatus.TODO
    history = db_session.query(TaskHistory).filter(
        TaskHistory.task_id == orphan.id,
        TaskHistory.changed_by == ORPHAN_HISTORY_ACTOR).all()
    assert len(history) == 1, '重复回收不能重复写历史'


def test_scope_limits_and_empty_scope_is_noop(db_session):
    """范围限定：只回收给定项目；空 project_ids 退化为什么都不动。"""
    from models import Task, TaskStatus
    from services.lease_reclaim import reclaim_orphan_tasks

    user = _mk_user(db_session)
    org_a, org_b = _mk_org(db_session, user), _mk_org(db_session, user)
    proj_a, proj_b = _mk_project(db_session, user, org_a), _mk_project(
        db_session, user, org_b)
    now = dt.datetime.utcnow()
    orphan_a = _mk_task(db_session, proj_a, user, status=TaskStatus.IN_PROGRESS,
                        updated_at=now - dt.timedelta(hours=2))
    orphan_b = _mk_task(db_session, proj_b, user, status=TaskStatus.IN_PROGRESS,
                        updated_at=now - dt.timedelta(hours=2))

    scoped = reclaim_orphan_tasks(project_ids=[proj_a.id], now=now)
    assert scoped['orphan_released'] == [orphan_a.id]

    db_session.expire_all()
    assert db_session.get(Task, orphan_a.id).status == TaskStatus.TODO
    assert db_session.get(Task, orphan_b.id).status == TaskStatus.IN_PROGRESS

    empty = reclaim_orphan_tasks(project_ids=[], now=now)
    assert empty == {'orphan_released': []}

    # workspace 限定：org_b 的孤儿只能被 org_b 范围回收
    by_ws = reclaim_orphan_tasks(workspace_id=org_b.id, now=now)
    assert by_ws['orphan_released'] == [orphan_b.id]


def test_health_check_endpoint_reclaims_orphan(client, db_session):
    """maintenance health-check 一路：孤儿被回收，响应里带 orphan_reclaimed_tasks。"""
    from models import Task, TaskStatus

    user, org, project, _agent, _TS = _fixture_chain(db_session)
    now = dt.datetime.utcnow()
    orphan = _mk_task(db_session, project, user, status=TaskStatus.IN_PROGRESS,
                      updated_at=now - dt.timedelta(hours=2))

    resp = client.post(f"{BASE_URL}/agents/maintenance/health-check", json={},
                       headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assert data['orphan_reclaimed_tasks'] == [orphan.id]

    db_session.expire_all()
    assert db_session.get(Task, orphan.id).status == TaskStatus.TODO
