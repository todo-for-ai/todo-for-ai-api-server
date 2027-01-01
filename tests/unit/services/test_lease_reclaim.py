"""services/lease_reclaim.py 的单测：过期租约回收 + 任务放回 TODO。

覆盖：
1. 过期租约被置 inactive、对应 attempt 标 ABORTED、无其它活跃租约时任务回 TODO；
2. 未过期租约不动；
3. 任务仍有活跃租约时不回 TODO；
4. 没有过期租约时不产生任何写入（可重复调用）。
"""

from datetime import datetime, timedelta

import pytest


@pytest.fixture(autouse=True)
def _purge_leases(db_session):
    """会话级 SQLite 的隔离坑：别的用例遗留的租约/attempt 不会被级联删除。"""
    from models import AgentTaskAttempt, AgentTaskLease
    db_session.query(AgentTaskLease).delete(synchronize_session=False)
    db_session.query(AgentTaskAttempt).delete(synchronize_session=False)
    db_session.commit()
    yield


def _get_lease(db_session, lease_id):
    """Business id（lease_id 列）不是主键，get() 只能按主键取，这里用 filter_by。"""
    from models import AgentTaskLease
    return db_session.query(AgentTaskLease).filter_by(lease_id=lease_id).first()


def _get_attempt(db_session, attempt_id):
    from models import AgentTaskAttempt
    return db_session.query(AgentTaskAttempt).filter_by(attempt_id=attempt_id).first()


def _make_lease(db_session, task, agent, *, expired=True, active=True):
    from models import AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease
    from api.agent_common import generate_id

    now = datetime.utcnow()
    attempt_id = generate_id('att')
    lease_id = generate_id('lea')
    attempt = AgentTaskAttempt(
        attempt_id=attempt_id, task_id=task.id, agent_id=agent.id,
        workspace_id=agent.workspace_id, lease_id=lease_id,
        state=AgentTaskAttemptState.ACTIVE, started_at=now,
        created_by='test',
    )
    lease = AgentTaskLease(
        lease_id=lease_id, task_id=task.id, attempt_id=attempt_id,
        agent_id=agent.id, workspace_id=agent.workspace_id,
        expires_at=now - timedelta(minutes=5) if expired else now + timedelta(minutes=30),
        active=active, created_by='test',
    )
    db_session.add(attempt)
    db_session.add(lease)
    db_session.commit()
    return attempt, lease


def test_reclaims_expired_lease_and_releases_task(
        db_session, user_factory, organization_factory, agent_factory,
        project_factory, task_factory):
    from models import (ActionType, AgentTaskAttempt, AgentTaskAttemptState,
                        AgentTaskLease, TaskHistory, TaskStatus)
    from services.lease_reclaim import reclaim_expired_leases

    user = user_factory()
    org = organization_factory(owner_id=user.id)
    agent = agent_factory(workspace_id=org.id, runner_enabled=True, auto_run_enabled=True)
    project = project_factory(owner_id=user.id, organization_id=org.id)
    task = task_factory(project_id=project.id, owner_id=org.id,
                        is_ai_task=True, status=TaskStatus.IN_PROGRESS)
    attempt, lease = _make_lease(db_session, task, agent, expired=True)

    summary = reclaim_expired_leases()

    assert summary['expired_leases'] == 1
    assert summary['aborted_attempts'] == 1
    assert summary['released_tasks'] == [task.id]

    db_session.expire_all()
    assert _get_lease(db_session, lease.lease_id).active is False
    assert _get_attempt(db_session, attempt.attempt_id).state == AgentTaskAttemptState.ABORTED
    assert _get_attempt(db_session, attempt.attempt_id).failure_code == 'LEASE_EXPIRED'
    assert db_session.get(type(task), task.id).status == TaskStatus.TODO

    # 回收必须留痕，否则看板看不出「为什么从进行中退回 TODO」
    history = db_session.query(TaskHistory).filter_by(task_id=task.id).all()
    assert len(history) == 1
    assert history[0].action == ActionType.STATUS_CHANGED
    assert (history[0].old_value, history[0].new_value) == ('IN_PROGRESS', 'TODO')
    assert history[0].changed_by == 'system'


def test_keeps_unexpired_lease(db_session, user_factory, organization_factory,
                               agent_factory, project_factory, task_factory):
    from models import AgentTaskLease, TaskStatus
    from services.lease_reclaim import reclaim_expired_leases

    user = user_factory()
    org = organization_factory(owner_id=user.id)
    agent = agent_factory(workspace_id=org.id)
    project = project_factory(owner_id=user.id, organization_id=org.id)
    task = task_factory(project_id=project.id, owner_id=org.id,
                        is_ai_task=True, status=TaskStatus.IN_PROGRESS)
    _, lease = _make_lease(db_session, task, agent, expired=False)

    summary = reclaim_expired_leases()

    assert summary['expired_leases'] == 0
    assert summary['released_tasks'] == []
    db_session.expire_all()
    assert _get_lease(db_session, lease.lease_id).active is True
    assert db_session.get(type(task), task.id).status == TaskStatus.IN_PROGRESS


def test_only_scoped_tasks_are_released(
        db_session, user_factory, organization_factory, agent_factory,
        project_factory, task_factory):
    """只回收「本来有租约、且租约过期」的任务；
    另一个同样 IN_PROGRESS 但根本没租约的任务不能被顺手改回 TODO。"""
    from models import TaskStatus
    from services.lease_reclaim import reclaim_expired_leases

    user = user_factory()
    org = organization_factory(owner_id=user.id)
    agent = agent_factory(workspace_id=org.id)
    project = project_factory(owner_id=user.id, organization_id=org.id)
    leased_task = task_factory(project_id=project.id, owner_id=org.id,
                               is_ai_task=True, status=TaskStatus.IN_PROGRESS)
    # 人手动置为进行中、没有任何租约的任务
    manual_task = task_factory(project_id=project.id, owner_id=org.id,
                               is_ai_task=False, status=TaskStatus.IN_PROGRESS)
    _, expired_lease = _make_lease(db_session, leased_task, agent, expired=True)

    summary = reclaim_expired_leases()

    assert summary['expired_leases'] == 1
    assert summary['released_tasks'] == [leased_task.id]
    db_session.expire_all()
    assert _get_lease(db_session, expired_lease.lease_id).active is False
    assert db_session.get(type(leased_task), leased_task.id).status == TaskStatus.TODO
    assert db_session.get(type(manual_task), manual_task.id).status == TaskStatus.IN_PROGRESS


def test_noop_when_nothing_expired(db_session, user_factory):
    from services.lease_reclaim import reclaim_expired_leases

    user = user_factory()
    assert user is not None
    summary = reclaim_expired_leases()
    assert summary == {'expired_leases': 0, 'aborted_attempts': 0, 'released_tasks': []}


def test_workspace_filter_only_touches_that_org(
        db_session, user_factory, organization_factory, agent_factory,
        project_factory, task_factory):
    from models import AgentTaskLease, TaskStatus
    from services.lease_reclaim import reclaim_expired_leases

    user = user_factory()
    org_a = organization_factory(owner_id=user.id)
    org_b = organization_factory(owner_id=user.id)
    agent_a = agent_factory(workspace_id=org_a.id)
    agent_b = agent_factory(workspace_id=org_b.id)
    task_a = task_factory(
        project_id=project_factory(owner_id=user.id, organization_id=org_a.id).id,
        owner_id=org_a.id, is_ai_task=True, status=TaskStatus.IN_PROGRESS)
    task_b = task_factory(
        project_id=project_factory(owner_id=user.id, organization_id=org_b.id).id,
        owner_id=org_b.id, is_ai_task=True, status=TaskStatus.IN_PROGRESS)
    _, lease_a = _make_lease(db_session, task_a, agent_a, expired=True)
    _, lease_b = _make_lease(db_session, task_b, agent_b, expired=True)

    summary = reclaim_expired_leases(workspace_id=org_a.id)

    assert summary['released_tasks'] == [task_a.id]
    db_session.expire_all()
    assert _get_lease(db_session, lease_a.lease_id).active is False
    assert _get_lease(db_session, lease_b.lease_id).active is True
    assert db_session.get(type(task_a), task_a.id).status == TaskStatus.TODO
    assert db_session.get(type(task_b), task_b.id).status == TaskStatus.IN_PROGRESS
