"""分析/工作流接口回归：路由注册、模型字段/枚举与 SQL 方言兼容性。

覆盖生产冒烟发现的问题：
- overview 包被同名 shim 遮蔽导致 task-allocation-fairness / workload-forecast 404；
- AgentRunStatus / WorkflowStatus 枚举名错误；
- AuditLog 字段（detail / actor_user_id / action=task.handoff）错误；
- TaskAssignment 不存在 assigned_at / 状态值不匹配；
- `func.extract("epoch", ...)` 在 MySQL 不可移植；
- workflow analytics 双重列表推导导致 `'int' object has no attribute 'id'`；
- SSE 首条 junk/connected 注释应立即输出。
"""

import uuid
from datetime import datetime, timedelta

import pytest

BASE_URL = "/todo-for-ai/api/v1"


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _now(**kw):
    return datetime.utcnow() - timedelta(**kw)


def _make_user(db_session):
    from models import User
    suffix = uuid.uuid4().hex[:8]
    user = User(username=f"af_{suffix}", email=f"af_{suffix}@t.io")
    db_session.add(user)
    db_session.commit()
    return user


def _make_agent(db_session, user, name):
    from models import Agent
    agent = Agent(name=name, owner_id=user.id, creator_user_id=user.id)
    db_session.add(agent)
    db_session.commit()
    return agent


def _make_project(db_session, user):
    from models import Project
    project = Project(owner_id=user.id, name=f"af_proj_{uuid.uuid4().hex[:6]}")
    db_session.add(project)
    db_session.commit()
    return project


def _make_task(db_session, user, project):
    from models import Task
    task = Task(project_id=project.id, owner_id=user.id, title=f"af_task_{uuid.uuid4().hex[:6]}")
    db_session.add(task)
    db_session.commit()
    return task


def _make_workflow(db_session, user, steps):
    """steps: list of (step_key, depends_on)."""
    from models import Workflow, WorkflowStep
    wf = Workflow(owner_id=user.id, name=f"af_wf_{uuid.uuid4().hex[:6]}", definition={})
    db_session.add(wf)
    db_session.flush()
    for idx, (key, deps) in enumerate(steps):
        db_session.add(WorkflowStep(
            workflow_id=wf.id,
            step_key=key,
            name=key.title(),
            order=idx,
            depends_on=deps,
        ))
    db_session.commit()
    return wf


@pytest.fixture(scope="function")
def seed(db_session):
    from models import (
        AgentRun, AgentRunStatus, AuditLog, TaskAssignment, TaskAssignmentState,
        WorkflowRun, WorkflowStatus, WorkflowStepRun, StepStatus,
    )
    user = _make_user(db_session)
    a1 = _make_agent(db_session, user, f"alpha_{uuid.uuid4().hex[:4]}")
    a2 = _make_agent(db_session, user, f"beta_{uuid.uuid4().hex[:4]}")
    project = _make_project(db_session, user)
    task = _make_task(db_session, user, project)

    # TaskAssignment: done/claimed/running/assigned 各 1
    started = _now(days=1)
    for state in (
        TaskAssignmentState.DONE,
        TaskAssignmentState.CLAIMED,
        TaskAssignmentState.RUNNING,
        TaskAssignmentState.ASSIGNED,
    ):
        db_session.add(TaskAssignment(
            task_id=task.id,
            agent_id=a1.id,
            state=state,
            created_at=started,
        ))
    db_session.commit()

    # AgentRun: succeeded 且当天有完成记录
    run_started = _now(minutes=10)
    run_ended = _now(minutes=4)
    db_session.add(AgentRun(
        agent_id=a1.id,
        status=AgentRunStatus.SUCCEEDED,
        started_at=run_started,
        ended_at=run_ended,
    ))
    db_session.commit()

    # task.handoff 审计
    db_session.add(AuditLog(
        action="task.handoff",
        resource_type="task",
        resource_id=task.id,
        actor_type="human",
        actor_user_id=user.id,
        detail={"from_agent_id": a1.id, "to_agent_id": a2.id},
    ))
    db_session.commit()

    # Workflow + 依赖步骤 + 成功/失败运行记录
    wf = _make_workflow(db_session, user, [("build", []), ("test", ["build"])])
    wf_run = WorkflowRun(
        workflow_id=wf.id,
        project_id=project.id,
        owner_id=user.id,
        status=WorkflowStatus.SUCCEEDED,
        started_at=_now(minutes=30),
        finished_at=_now(minutes=5),
    )
    db_session.add(wf_run)
    db_session.flush()
    db_session.add(WorkflowStepRun(
        run_id=wf_run.id, step_key="build", agent_id=a1.id,
        status=StepStatus.SUCCEEDED,
        started_at=_now(minutes=30), finished_at=_now(minutes=20),
    ))
    db_session.add(WorkflowStepRun(
        run_id=wf_run.id, step_key="test", agent_id=a1.id,
        status=StepStatus.SUCCEEDED,
        started_at=_now(minutes=20), finished_at=_now(minutes=5),
    ))
    # 失败步骤（用于 failure correlation / cofailure matrix）
    fail_run = WorkflowRun(
        workflow_id=wf.id,
        project_id=project.id,
        owner_id=user.id,
        status=WorkflowStatus.FAILED,
        started_at=_now(minutes=40),
        finished_at=_now(minutes=2),
    )
    db_session.add(fail_run)
    db_session.flush()
    for key in ("build", "test"):
        db_session.add(WorkflowStepRun(
            run_id=fail_run.id, step_key=key, agent_id=a1.id,
            status=StepStatus.FAILED,
            started_at=_now(minutes=40), finished_at=_now(minutes=2),
        ))
    db_session.commit()

    return {
        "user": user, "headers": _headers(user),
        "a1": a1, "a2": a2, "project": project, "task": task,
        "wf": wf,
    }


def _get(client, path, headers):
    resp = client.get(f"{BASE_URL}{path}", headers=headers)
    assert resp.status_code == 200, f"{path} -> {resp.status_code}: {resp.get_data(as_text=True)[:300]}"
    return resp.get_json()["data"]


def test_task_allocation_fairness_registered_and_buckets(client, seed):
    data = _get(client, "/agents/task-allocation-fairness", seed["headers"])
    assert data["days"] == 30
    assert data["fairness_level"] in ("equal", "moderate", "unequal")
    assert data["total_tasks"] == 4
    agent = next(a for a in data["agents"] if a["name"] == seed["a1"].name)
    assert agent["total"] == 4
    assert agent["completed"] == 1
    assert agent["in_progress"] == 2   # claimed + running
    assert agent["assigned"] == 1


def test_task_allocation_fairness_empty_includes_fairness_level(client, db_session):
    user = _make_user(db_session)
    data = _get(client, "/agents/task-allocation-fairness", _headers(user))
    assert data["fairness_level"] == "equal"
    assert data["agents"] == []
    assert data["total_tasks"] == 0


def test_workload_forecast_registered_and_uses_created_at(client, seed):
    data = _get(client, "/agents/workload-forecast", seed["headers"])
    assert data["days"] == 30
    agent = next(a for a in data["agents"] if a["agent_id"] == seed["a1"].id)
    assert agent["total"] == 4
    assert len(agent["series"]) == 30
    assert len(agent["forecast"]) == 3


def test_run_resource_usage_uses_succeeded_status(client, seed):
    data = _get(client, "/agents/run-resource-usage", seed["headers"])
    assert data["total_runs"] == 1
    item = next(i for i in data["items"] if i["agent_id"] == seed["a1"].id)
    assert item["total_runs"] == 1
    assert item["avg_run_minutes"] > 0


def test_run_resource_trend_aggregates_in_python(client, seed):
    data = _get(client, "/agents/run-resource-trend", seed["headers"])
    agent = next(a for a in data["agents"] if a["agent_id"] == seed["a1"].id)
    assert agent["total_runs"] == 1
    assert sum(agent["count_series"]) == 1
    assert max(agent["duration_series"]) > 0


def test_task_handoff_stats_reads_detail_and_actor(client, seed):
    data = _get(client, "/agents/task-handoff-stats", seed["headers"])
    assert data["days"] == 30
    assert len(data["handoffs"]) == 1
    h = data["handoffs"][0]
    assert h["from_agent"] == seed["a1"].name
    assert h["to_agent"] == seed["a2"].name
    assert h["count"] == 1


def test_workflow_run_duration_percentiles_succeeded(client, seed):
    data = _get(client, "/agents/workflows/run-duration-percentiles", seed["headers"])
    # 该接口是全局窗口统计（共享测试库可能含其他用例数据），只校验结构与本用例贡献
    assert data["total_runs"] >= 1
    assert data["buckets"]
    assert sum(b["count"] for b in data["buckets"]) == data["total_runs"]
    assert data["total_avg_duration"] > 0


def test_workflow_failure_correlation_routes(client, seed):
    data = _get(client, "/agents/workflows/failure-correlation", seed["headers"])
    assert data["total_failed_steps"] >= 2

    data = _get(client, "/agents/workflows/failure-correlation-by-step", seed["headers"])
    assert {"build", "test"}.issubset({i["step_key"] for i in data["items"]})

    data = _get(client, "/agents/workflows/step-cofailure-matrix", seed["headers"])
    assert data["max_cofailure"] >= 1
    assert data["total_runs_with_multi_failure"] >= 1


def test_workflow_step_dependency_bottleneck(client, seed):
    data = _get(client, "/agents/workflows/step-dependency-bottleneck", seed["headers"])
    assert data["workflows"], data
    wf_data = next(w for w in data["workflows"] if w["workflow_id"] == seed["wf"].id)
    keys = {s["step_key"] for s in wf_data["all_steps"]}
    assert keys == {"build", "test"}
    assert [s["step_key"] for s in wf_data["critical_path"]] == ["build", "test"]
    assert wf_data["critical_path_duration"] > 0


def test_sse_stream_yields_initial_connected_comment_immediately(client, db_session):
    from api.sse import _sse_stream

    user = _make_user(db_session)
    gen = _sse_stream(user.id, None)
    try:
        first = next(gen)
    finally:
        gen.close()
    assert first == ": connected\n\n"

    # 路由层同样应立刻产出首个 chunk（不等待 30s keepalive）
    from flask_jwt_extended import create_access_token
    token = create_access_token(identity=str(user.id))
    resp = client.get(
        f"{BASE_URL}/sse/collaboration?token={token}",
        buffered=False,
    )
    try:
        assert resp.status_code == 200
        first_bytes = next(iter(resp.response))
        if isinstance(first_bytes, bytes):
            first_text = first_bytes.decode("utf-8")
        else:
            first_text = first_bytes
        assert first_text == ": connected\n\n"
    finally:
        resp.close()


def test_cross_project_query_params_are_read_from_request_args(client, db_session):
    """capabilities/capability/limit 等自定义查询参数不能被 get_request_args 吞掉。"""
    user = _make_user(db_session)
    agent = _make_agent(db_session, user, f"cap_{uuid.uuid4().hex[:4]}")
    project = _make_project(db_session, user)
    headers = _headers(user)

    resp = client.get(
        f"{BASE_URL}/agents/cross-project/capable-agents?capabilities=test",
        headers=headers,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    assert resp.get_json()["data"] == []

    resp = client.get(
        f"{BASE_URL}/agents/cross-project/discover-agents?capability=test",
        headers=headers,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]

    resp = client.get(
        f"{BASE_URL}/agents/{agent.id}/cross-project-tasks?limit=5",
        headers=headers,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    assert resp.get_json()["data"] == []

    resp = client.get(
        f"{BASE_URL}/agents/protocols/analytics?days=7",
        headers=headers,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    assert resp.get_json()["data"]["total_protocols"] == 0
