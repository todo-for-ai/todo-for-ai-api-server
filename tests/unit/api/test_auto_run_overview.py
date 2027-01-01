"""自动干活可见性：GET /workspaces/<wid>/auto-run/overview 与阻断持久化。

覆盖三件事：
- 接口按 workspace 鉴权：非成员 403、不存在 404，成员可读；
- 返回 enabled_agents[]（agent_id/name/active_leases/last_block）与
  orphan_todos（IN_PROGRESS 且无未过期活跃租约的任务数）；
- 派发被挡下时阻断原因真的落库（不是只有日志），且同一条阻断被节流、
  接口能读出最近一条。
"""

import uuid
from datetime import datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentActivityEvent,
    AgentKey,
    AgentStatus,
    AgentTaskAttempt,
    AgentTaskLease,
    Organization,
    Project,
    Task,
    TaskStatus,
    User,
    db,
)

BASE_URL = "/todo-for-ai/api/v1"

ALWAYS_SCHEDULE = {
    'enabled': True, 'timezone': 'UTC',
    'includes': [{'type': 'daily', 'start_time': '00:00', 'end_time': '24:00'}],
}


def _u(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _mk_user():
    user = User(username=_u('ou'), email=f"{_u('ou')}@t.io")
    db.session.add(user)
    db.session.flush()
    return user


def _mk_org(owner):
    org = Organization(name=_u('o'), slug=_u('o'), owner_id=owner.id)
    db.session.add(org)
    db.session.flush()
    return org


def _mk_agent(org, creator, **kw):
    defaults = {
        'workspace_id': org.id, 'owner_id': creator.id, 'creator_user_id': creator.id,
        'name': _u('ag'), 'status': AgentStatus.ACTIVE,
    }
    defaults.update(kw)
    agent = Agent(**defaults)
    db.session.add(agent)
    db.session.flush()
    return agent


def _mk_project(owner, org):
    row = Project(name=_u('p'), owner_id=owner.id, organization_id=org.id)
    db.session.add(row)
    db.session.flush()
    return row


def _mk_task(project, owner, **kw):
    defaults = {
        'title': _u('t'), 'content': 'c', 'status': TaskStatus.TODO,
        'priority': 'MEDIUM', 'project_id': project.id, 'owner_id': owner.id,
        'is_ai_task': True,
    }
    defaults.update(kw)
    row = Task(**defaults)
    db.session.add(row)
    db.session.flush()
    return row


def _mk_lease(agent, task, org, active=True, expires_in=3600, **kw):
    now = datetime.utcnow()
    attempt_id = _u('att')
    lease_id = _u('lea')
    db.session.add(AgentTaskAttempt(
        attempt_id=attempt_id, task_id=task.id, agent_id=agent.id,
        workspace_id=org.id, state='ACTIVE', lease_id=lease_id,
        started_at=now, created_by='test',
    ))
    db.session.add(AgentTaskLease(
        lease_id=lease_id, task_id=task.id, attempt_id=attempt_id,
        agent_id=agent.id, workspace_id=org.id,
        expires_at=now + timedelta(seconds=expires_in), active=active,
        created_by='test', **kw,
    ))
    db.session.flush()


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _overview(client, workspace_id, user):
    return client.get(f"{BASE_URL}/workspaces/{workspace_id}/auto-run/overview",
                      headers=_headers(user))


@pytest.fixture(autouse=True)
def _clean_events():
    """活动事件表跨用例残留会让「最近一条」判定错乱，每例先清场。"""
    db.session.query(AgentActivityEvent).delete(synchronize_session=False)
    db.session.query(AgentTaskLease).delete(synchronize_session=False)
    db.session.query(AgentTaskAttempt).delete(synchronize_session=False)
    db.session.commit()
    yield


# ───────────────────── 鉴权 ─────────────────────

def test_overview_requires_workspace_membership(client):
    owner = _mk_user()
    outsider = _mk_user()
    org = _mk_org(owner)

    resp = _overview(client, org.id, outsider)
    assert resp.status_code == 403, resp.get_json()


def test_overview_404_for_unknown_workspace(client):
    user = _mk_user()
    resp = _overview(client, 999_999, user)
    assert resp.status_code == 404, resp.get_json()


# ───────────────────── 数据装配 ─────────────────────

def test_overview_lists_only_auto_run_agents_with_lease_counts(client):
    owner = _mk_user()
    org = _mk_org(owner)
    project = _mk_project(owner, org)
    busy = _mk_agent(org, owner, auto_run_enabled=True, runner_enabled=True,
                     working_schedule=ALWAYS_SCHEDULE)
    idle = _mk_agent(org, owner, auto_run_enabled=True, runner_enabled=True,
                     working_schedule=ALWAYS_SCHEDULE)
    disabled = _mk_agent(org, owner, auto_run_enabled=False, runner_enabled=True)
    task_a = _mk_task(project, owner, status=TaskStatus.IN_PROGRESS)
    _mk_lease(busy, task_a, org)

    resp = _overview(client, org.id, owner)
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']

    ids = [a['agent_id'] for a in data['enabled_agents']]
    assert busy.id in ids and idle.id in ids
    assert disabled.id not in ids, '关闭自动干活的 Agent 不应出现在列表'
    assert data['enabled_agent_count'] == 2
    assert data['active_agent_count'] == 1

    by_id = {a['agent_id']: a for a in data['enabled_agents']}
    assert by_id[busy.id]['active_leases'] == 1
    assert by_id[idle.id]['active_leases'] == 0
    assert by_id[busy.id]['runner_enabled'] is True


def test_overview_reports_orphan_todos_without_active_lease(client):
    owner = _mk_user()
    org = _mk_org(owner)
    project = _mk_project(owner, org)
    agent = _mk_agent(org, owner, auto_run_enabled=True, runner_enabled=True)

    orphan = _mk_task(project, owner, title='orphaned', status=TaskStatus.IN_PROGRESS)
    expired = _mk_task(project, owner, title='expired lease', status=TaskStatus.IN_PROGRESS)
    _mk_lease(agent, expired, org, expires_in=-60)  # 已过期 = 不算在干
    running = _mk_task(project, owner, title='running', status=TaskStatus.IN_PROGRESS)
    _mk_lease(agent, running, org, expires_in=3600)
    todo = _mk_task(project, owner, title='todo', status=TaskStatus.TODO)

    resp = _overview(client, org.id, owner)
    data = resp.get_json()['data']
    # orphan + expired 都没活跃租约；running 有；todo 不属 IN_PROGRESS
    assert data['orphan_todos'] == 2
    item_ids = {i['task_id'] for i in data['orphan_todo_items']}
    assert orphan.id in item_ids and expired.id in item_ids
    assert running.id not in item_ids and todo.id not in item_ids


# ───────────────────── 阻断持久化 ─────────────────────

def test_block_record_is_persisted_and_readable(client):
    from services.auto_run_block_log import record_dispatch_blocked

    owner = _mk_user()
    org = _mk_org(owner)
    project = _mk_project(owner, org)
    agent = _mk_agent(org, owner, auto_run_enabled=True, runner_enabled=True)
    task = _mk_task(project, owner)

    assert record_dispatch_blocked(
        workspace_id=org.id, agent_id=agent.id, gate='working_window', task_id=task.id,
    ) is True

    row = AgentActivityEvent.query.filter_by(
        workspace_id=org.id, event_type='dispatch.blocked',
    ).one()
    assert row.source == 'auto_run'
    assert row.payload['gate'] == 'working_window'
    assert row.payload['blocked'] is True
    assert row.payload['gate_label'] == '不在工作时间区间'

    resp = _overview(client, org.id, owner)
    data = resp.get_json()['data']
    by_id = {a['agent_id']: a for a in data['enabled_agents']}
    block = by_id[agent.id]['last_block']
    assert block['gate'] == 'working_window'
    assert block['hint'], '阻断必须带用户可执行的下一步提示'
    assert block['task_id'] == task.id
    # 列表/纯文本消费方直接可读的一行原因
    assert by_id[agent.id]['last_block_reason'] == '不在工作时间区间'


def test_block_record_is_deduplicated_within_window(client):
    from services.auto_run_block_log import record_dispatch_blocked

    owner = _mk_user()
    org = _mk_org(owner)
    project = _mk_project(owner, org)
    agent = _mk_agent(org, owner, auto_run_enabled=True, runner_enabled=True)
    task = _mk_task(project, owner)

    first = record_dispatch_blocked(
        workspace_id=org.id, agent_id=agent.id, gate='capacity', task_id=task.id,
    )
    second = record_dispatch_blocked(
        workspace_id=org.id, agent_id=agent.id, gate='capacity', task_id=task.id,
    )
    assert first is True and second is False
    assert AgentActivityEvent.query.filter_by(event_type='dispatch.blocked').count() == 1

    # 另一个门 / 另一任务不算重复
    assert record_dispatch_blocked(
        workspace_id=org.id, agent_id=agent.id, gate='budget', task_id=task.id,
    ) is True


def test_workspace_level_block_readable_when_no_agent_matches(client):
    from services.auto_run_block_log import record_dispatch_blocked

    owner = _mk_user()
    org = _mk_org(owner)

    assert record_dispatch_blocked(
        workspace_id=org.id, gate='no_eligible_agent',
    ) is True

    data = _overview(client, org.id, owner).get_json()['data']
    assert data['enabled_agents'] == []
    assert data['workspace_last_block']['gate'] == 'no_eligible_agent'
    assert 'Runner' in data['workspace_last_block']['hint']


def test_block_log_never_breaks_caller(monkeypatch):
    """写入失败只返回 False，绝不抛给调用方（派发路径的关键约束）。"""
    from services import auto_run_block_log

    def _boom(*a, **kw):
        raise RuntimeError('db is gone')

    monkeypatch.setattr(auto_run_block_log.AgentActivityEvent, '__init__', _boom)
    assert auto_run_block_log.record_dispatch_blocked(
        workspace_id=1, agent_id=2, gate='offline',
    ) is False


# ───────────────────── 与 pull 路径联通 ─────────────────────

def test_pull_auto_run_gate_writes_block_event(client, db_session):
    """关闭自动干活的 Agent 拉任务时，阻断必须落库并能被 overview 读出。"""
    user = _mk_user()
    org = _mk_org(user)
    agent = _mk_agent(org, user, auto_run_enabled=False, runner_enabled=True,
                      working_schedule=ALWAYS_SCHEDULE)
    key_row, raw_key = AgentKey.generate_key(
        name='k', workspace_id=org.id, agent_id=agent.id, created_by_user_id=user.id,
    )
    db.session.add(key_row)
    db.session.commit()
    auth = client.post(f"{BASE_URL}/agent/auth/introspect", json={"agent_key": raw_key})
    headers = {"Authorization": f"Bearer {auth.get_json()['data']['access_token']}"}

    project = _mk_project(user, org)
    _mk_task(project, user, title='new todo')

    pull_resp = client.post(f"{BASE_URL}/agent/tasks/pull", json={"max_tasks": 1},
                            headers=headers)
    assert pull_resp.status_code == 200, pull_resp.get_json()
    assert pull_resp.get_json()['data']['auto_run']['blocked'] is True

    row = AgentActivityEvent.query.filter_by(
        workspace_id=org.id, agent_id=agent.id, event_type='dispatch.blocked',
    ).first()
    assert row is not None, '意愿门阻断必须落库，而不是只有日志'
    assert row.payload['gate'] == 'auto_run_disabled'
