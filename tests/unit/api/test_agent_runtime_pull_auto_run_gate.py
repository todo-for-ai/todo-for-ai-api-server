"""自动干活开关（agent.auto_run_enabled）在 pull 领取路径上的意愿门。

语义（与 AgentRuntimeController.auto_assign_task 推送侧的开关一致）：
- 开关表达的是「新出现的 todo 我是否主动抢」，不是「派给我的活我也不接」；
- 关闭时仍然放行两类任务：①已经进过 attempt 的续跑任务（租约过期后领回），
  ②task.assignees 里显式指派给本 Agent 的任务（人工委派 / 编排指定执行者）；
- 开关关闭且没有可续跑/指派的任务时，返回空 tasks 并带可读的 auto_run 阻断块，
  让 runtime 与用户都能看懂「不是故障，是意愿关闭」。
"""

import uuid
from datetime import datetime, timedelta

import pytest

BASE_URL = "/todo-for-ai/api/v1"

ALWAYS_SCHEDULE = {
    'enabled': True, 'timezone': 'UTC',
    'includes': [{'type': 'daily', 'start_time': '00:00', 'end_time': '24:00'}],
}


@pytest.fixture(autouse=True)
def _purge_leftover_leases(db_session):
    """会话级 SQLite 跨用例残留租约会污染领取判定，每例先清场。"""
    from models import AgentTaskAttempt, AgentTaskLease
    db_session.query(AgentTaskLease).delete(synchronize_session=False)
    db_session.query(AgentTaskAttempt).delete(synchronize_session=False)
    db_session.commit()
    yield


def _unique(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _make_agent_key(client, db_session, user_factory, organization_factory,
                    agent_factory, **agent_kwargs):
    """建 user+org+agent（默认 runner_enabled）并换出 runtime 会话头。"""
    from models import AgentKey

    user = user_factory()
    org = organization_factory(owner_id=user.id)
    agent_kwargs.setdefault('runner_enabled', True)
    agent = agent_factory(workspace_id=org.id, owner_id=user.id, **agent_kwargs)
    key_row, raw_key = AgentKey.generate_key(
        name=_unique("auto-run-key"), workspace_id=org.id,
        agent_id=agent.id, created_by_user_id=user.id,
    )
    db_session.add(key_row)
    db_session.commit()

    auth_resp = client.post(f"{BASE_URL}/agent/auth/introspect", json={"agent_key": raw_key})
    assert auth_resp.status_code == 200, auth_resp.get_json()
    headers = {"Authorization": f"Bearer {auth_resp.get_json()['data']['access_token']}"}
    return user, org, agent, headers


def _seed_ai_task(db_session, project_factory, task_factory, user, org,
                  title, assignees=None):
    project = project_factory(owner_id=user.id, organization_id=org.id)
    return task_factory(project_id=project.id, owner_id=org.id, is_ai_task=True,
                        title=title, assignees=assignees)


def _seed_attempt(db_session, agent, org, task, active=False):
    """给任务留下「已有 Agent 摸过」的痕迹：有 attempt 历史 = 续跑任务。"""
    from models import AgentTaskAttempt, AgentTaskAttemptState, AgentTaskLease

    attempt_id = _unique("att")
    lease_id = _unique("lea")
    now = datetime.utcnow()
    db_session.add(AgentTaskAttempt(
        attempt_id=attempt_id, task_id=task.id, agent_id=agent.id,
        workspace_id=org.id, state=AgentTaskAttemptState.ABORTED,
        lease_id=lease_id, started_at=now - timedelta(hours=2),
        ended_at=now - timedelta(hours=1), created_by="test",
    ))
    db_session.add(AgentTaskLease(
        lease_id=lease_id, task_id=task.id, attempt_id=attempt_id,
        agent_id=agent.id, workspace_id=org.id,
        expires_at=now - timedelta(hours=1), active=False, created_by="test",
    ))
    db_session.commit()


def _pull(client, headers, max_tasks=1):
    resp = client.post(f"{BASE_URL}/agent/tasks/pull",
                       json={"max_tasks": max_tasks}, headers=headers)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


# ─────────────── 关闭开关：新 todo 不领，返回可读阻断 ───────────────

def test_pull_blocked_when_auto_run_disabled(client, db_session, user_factory,
                                             organization_factory, agent_factory,
                                             project_factory, task_factory):
    from models import AgentTaskLease

    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=False, working_schedule=ALWAYS_SCHEDULE,
    )
    _seed_ai_task(db_session, project_factory, task_factory, user, org,
                  "brand new todo")

    data = _pull(client, headers)
    assert data["tasks"] == []
    assert "agent_profile" in data
    gate = data["auto_run"]
    assert gate["blocked"] is True
    assert gate["reason"] == "auto_run_disabled"
    # hint 必须是可读的、告诉用户去哪儿打开开关
    assert "自动干活" in gate["hint"]
    assert "auto_run_enabled" in gate["hint"]

    # 没有为「不领的任务」产生任何租约
    assert AgentTaskLease.query.filter_by(agent_id=agent.id).count() == 0


def test_pull_does_not_touch_task_state_when_disabled(client, db_session, user_factory,
                                                      organization_factory, agent_factory,
                                                      project_factory, task_factory):
    from models import TaskStatus

    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=False, working_schedule=ALWAYS_SCHEDULE,
    )
    task = _seed_ai_task(db_session, project_factory, task_factory, user, org,
                         "stays TODO")
    _pull(client, headers)
    db_session.expire_all()
    assert task.status == TaskStatus.TODO


# ─────────────── 关闭开关但仍放行：续跑 与 显式指派 ───────────────

def test_pull_allows_resume_task_with_attempt_history(client, db_session, user_factory,
                                                      organization_factory, agent_factory,
                                                      project_factory, task_factory):
    """开关关闭只拦「新出现」的 todo；已经进过 attempt 的续跑必须放行，
    否则关开关会把在途工作冻死（租约过期后永远领不回）。"""
    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=False, working_schedule=ALWAYS_SCHEDULE,
    )
    resume_task = _seed_ai_task(db_session, project_factory, task_factory, user, org,
                                "in-flight work")
    _seed_attempt(db_session, agent, org, resume_task)
    _seed_ai_task(db_session, project_factory, task_factory, user, org,
                  "brand new todo")

    data = _pull(client, headers)
    assert len(data["tasks"]) == 1
    assert data["tasks"][0]["task_id"] == resume_task.id
    # 有被意愿门跳过的新 todo → 成功响应也要说清楚，但不是 blocked
    gate = data.get("auto_run") or {}
    assert gate.get("blocked") is False
    assert gate.get("enabled") is False
    assert gate.get("skipped_new_todos", 0) >= 1


def test_pull_allows_task_explicitly_assigned_to_agent(client, db_session, user_factory,
                                                       organization_factory, agent_factory,
                                                       project_factory, task_factory):
    """人工委派 / 编排指定执行者写进 assignees 的任务，开关关闭也要能领。"""
    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=False, working_schedule=ALWAYS_SCHEDULE,
    )
    delegated = _seed_ai_task(
        db_session, project_factory, task_factory, user, org,
        "delegated to me", assignees=[{'type': 'agent', 'id': agent.id, 'name': agent.name}],
    )

    data = _pull(client, headers)
    assert len(data["tasks"]) == 1
    assert data["tasks"][0]["task_id"] == delegated.id


def test_pull_assignment_to_other_agent_is_not_a_pass(client, db_session, user_factory,
                                                      organization_factory, agent_factory,
                                                      project_factory, task_factory):
    """assignees 里写的是别的 Agent：不能当作「指派给我」的免死金牌。"""
    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=False, working_schedule=ALWAYS_SCHEDULE,
    )
    other = agent_factory(workspace_id=org.id, owner_id=user.id, runner_enabled=True,
                          auto_run_enabled=True)
    _seed_ai_task(
        db_session, project_factory, task_factory, user, org,
        "someone else's job", assignees=[{'type': 'agent', 'id': other.id}],
    )

    data = _pull(client, headers)
    assert data["tasks"] == []
    assert data["auto_run"]["blocked"] is True


# ─────────────── 打开开关：行为与改动前一致 ───────────────

def test_pull_enabled_agent_claims_new_todo(client, db_session, user_factory,
                                            organization_factory, agent_factory,
                                            project_factory, task_factory):
    from models import AgentTaskLease, TaskStatus

    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=True, working_schedule=ALWAYS_SCHEDULE,
    )
    task = _seed_ai_task(db_session, project_factory, task_factory, user, org,
                         "auto run me")

    data = _pull(client, headers)
    assert len(data["tasks"]) == 1
    assert data["tasks"][0]["task_id"] == task.id
    # 开关打开时响应不带意愿门信息（与改动前完全一致）
    assert "auto_run" not in data
    assert AgentTaskLease.query.filter_by(agent_id=agent.id, active=True).count() == 1
    db_session.expire_all()
    assert task.status == TaskStatus.IN_PROGRESS


# ─────────────── 意愿门位置：其它门先于/后于它的语义 ───────────────

def test_no_auto_run_block_when_there_are_no_candidates(client, db_session, user_factory,
                                                        organization_factory, agent_factory):
    """没有候选任务时空手而归，不能把空白报成「开关关闭阻断」。"""
    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=False, working_schedule=ALWAYS_SCHEDULE,
    )
    data = _pull(client, headers)
    assert data["tasks"] == []
    assert "auto_run" not in data


def test_dependency_blocked_task_is_not_reported_as_auto_run_skip(client, db_session,
                                                                 user_factory,
                                                                 organization_factory,
                                                                 agent_factory,
                                                                 project_factory,
                                                                 task_factory):
    """候选被依赖门挡下时，空手而归的原因是「依赖未解除」而不是「开关关闭」。
    意愿门必须放在可行性门之后，否则会给出误导性的阻断原因。"""
    from models import Task, TaskStatus

    user, org, agent, headers = _make_agent_key(
        client, db_session, user_factory, organization_factory, agent_factory,
        auto_run_enabled=False, working_schedule=ALWAYS_SCHEDULE,
    )
    # blocker 用非 AI 任务：它本身不进候选池，候选里只剩被它挡住的那一个，
    # 这样能干净地验证「依赖门挡下的任务不会被算成意愿门跳过」。
    project = project_factory(owner_id=user.id, organization_id=org.id)
    blocker = task_factory(project_id=project.id, owner_id=org.id,
                           is_ai_task=False, title="human blocker")
    blocked = _seed_ai_task(db_session, project_factory, task_factory, user, org,
                            "waits for blocker")
    blocked.blocked_by_task_ids = [blocker.id]
    db_session.commit()

    data = _pull(client, headers)
    assert data["tasks"] == []
    db_session.expire_all()
    assert db_session.get(Task, blocker.id).status == TaskStatus.TODO
    # 依赖门给出的信号优先，且不把「关着开关」当成原因
    assert data.get("dependency_gate", {}).get("skipped_blocked") == 1
    assert "auto_run" not in data
