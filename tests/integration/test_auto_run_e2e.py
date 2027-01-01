"""端到端验证：开启「自动干活」的 Agent 会自动领取新创建的 AI 任务。

走真实 HTTP 路由（Flask test client，不 mock 派发逻辑）：
建组织 → 建项目 → 建 Agent → PATCH runner-config 打开 auto_run_enabled →
创建 AI 任务 → 断言 attempt + lease 自动建立、任务进入 IN_PROGRESS。

对照组：开关关闭 / 任务项目不在授权范围 / 组织内无可用 Agent / Agent 明确离线
时，任务必须留在 TODO 且无租约。

注意：本文件不监听任何端口，纯 WSGI 进程内调用；「真实进程 + 仅绑
127.0.0.1」的临时实例验证见 scripts/auto_run_e2e_probe.py（跑完即停）。
"""

import uuid
from datetime import datetime, timedelta

import pytest

BASE_URL = "/todo-for-ai/api/v1"


@pytest.fixture(autouse=True)
def _clean_slate(db_session):
    """会话级 SQLite 库的自增 id 会回收：别例遗留的子表行（如 agent_soul_versions）
    会让本文件新建的 Agent 撞 UNIQUE 约束。每例按依赖逆序清空所有表。"""
    from models import db
    for table in reversed(db.metadata.sorted_tables):
        try:
            table.delete().execute()
        except Exception:  # noqa: BLE001 — 个别表在 sqlite 下不可删，跳过不影响
            pass
    db_session.commit()

    # 预热 write_agent_audit 的表探测：该探测用 inspect(db.engine)，
    # 在 sqlite 单连接池下会回滚同 session 未提交的行（见
    # memory/write-agent-audit-rolls-back-session）。首次调用若发生在
    # create_agent 的 flush 之后，会把刚建的 Agent 行一起回滚掉。
    from api.agent_common import _agent_activity_events_table_exists
    _agent_activity_events_table_exists()
    yield


def _unique(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


# ────────────────────────── 造数助手（走真实 API） ──────────────────────────

def _data(resp):
    body = resp.get_json()
    assert resp.status_code in (200, 201), resp.get_data(as_text=True)
    return body.get("data", body)


def _create_org(client, headers):
    return _data(client.post(f"{BASE_URL}/organizations",
                             json={"name": _unique("org")}, headers=headers))


def _create_project(client, headers, org_id):
    return _data(client.post(f"{BASE_URL}/projects",
                             json={"name": _unique("proj"), "organization_id": org_id},
                             headers=headers))


def _create_agent(client, headers, org_id, allowed_project_ids=None):
    payload = {"name": _unique("agent"), "runner_enabled": True,
               "execution_mode": "external_pull"}
    if allowed_project_ids is not None:
        payload["allowed_project_ids"] = allowed_project_ids
    return _data(client.post(f"{BASE_URL}/workspaces/{org_id}/agents",
                             json=payload, headers=headers))


def _set_auto_run(client, headers, org_id, agent_id, enabled):
    """PATCH 开关，再 GET 回读 runner-config（PATCH 只返回 agent 本体，没有 scope）。"""
    _data(client.patch(
        f"{BASE_URL}/workspaces/{org_id}/agents/{agent_id}/runner-config",
        json={"auto_run_enabled": enabled}, headers=headers,
    ))
    return _data(client.get(
        f"{BASE_URL}/workspaces/{org_id}/agents/{agent_id}/runner-config",
        headers=headers,
    ))


def _create_ai_task(client, headers, project_id):
    return _data(client.post(f"{BASE_URL}/tasks",
                             json={"project_id": project_id,
                                   "title": _unique("ai-task"),
                                   "is_ai_task": True},
                             headers=headers))


def _attempts_and_leases(task_id):
    from models import AgentTaskAttempt, AgentTaskLease
    return (
        AgentTaskAttempt.query.filter_by(task_id=task_id).all(),
        AgentTaskLease.query.filter_by(task_id=task_id).all(),
    )


def _strip(body):
    return {k: body.get(k) for k in ("id", "status", "auto_run_enabled", "auto_run_scope")}


# ────────────────────────── 主路径 ──────────────────────────

def test_auto_run_enabled_assigns_new_ai_task_immediately(client, auth_headers):
    """开关开 → 建 AI 任务 → attempt + lease 自动建立，任务进入 IN_PROGRESS。"""
    headers = auth_headers
    org = _create_org(client, headers)
    project = _create_project(client, headers, org["id"])
    agent = _create_agent(client, headers, org["id"])

    # 关闭状态下的基线：新建 AI 任务不会被抢
    baseline = _create_ai_task(client, headers, project["id"])
    assert baseline["status"] == "todo"
    base_attempts, base_leases = _attempts_and_leases(baseline["id"])
    assert base_attempts == [] and base_leases == []

    config = _set_auto_run(client, headers, org["id"], agent["id"], True)
    assert config["auto_run_enabled"] is True
    assert config["auto_run_scope"] == {
        "workspace_id": org["id"], "project_ids": [], "all_projects": True,
    }, config["auto_run_scope"]

    task = _create_ai_task(client, headers, project["id"])
    assert task["status"] == "in_progress", _strip(task)

    attempts, leases = _attempts_and_leases(task["id"])
    assert len(attempts) == 1, [a.attempt_id for a in attempts]
    assert len(leases) == 1, [l.lease_id for l in leases]

    attempt, lease = attempts[0], leases[0]
    assert attempt.agent_id == agent["id"]
    assert str(attempt.state) in ("ACTIVE", "active", "AgentTaskAttemptState.ACTIVE"), attempt.state
    assert lease.agent_id == agent["id"]
    assert lease.active is True
    assert lease.attempt_id == attempt.attempt_id
    assert lease.lease_id == attempt.lease_id
    assert lease.workspace_id == org["id"]
    assert lease.expires_at > lease.created_at


def test_auto_run_disabled_keeps_new_task_in_todo(client, auth_headers):
    """开关关 → 建 AI 任务 → 保持 TODO，无 attempt / 无 lease。"""
    headers = auth_headers
    org = _create_org(client, headers)
    project = _create_project(client, headers, org["id"])
    agent = _create_agent(client, headers, org["id"])

    config = _set_auto_run(client, headers, org["id"], agent["id"], False)
    assert config["auto_run_enabled"] is False

    task = _create_ai_task(client, headers, project["id"])
    assert task["status"] == "todo", _strip(task)

    attempts, leases = _attempts_and_leases(task["id"])
    assert attempts == [] and leases == []


def test_auto_run_scope_respects_allowed_projects(client, auth_headers):
    """开关开但任务项目不在授权范围内 → 不派发；范围内 → 派发。"""
    headers = auth_headers
    org = _create_org(client, headers)
    allowed_project = _create_project(client, headers, org["id"])
    other_project = _create_project(client, headers, org["id"])
    agent = _create_agent(client, headers, org["id"],
                          allowed_project_ids=[allowed_project["id"]])

    config = _set_auto_run(client, headers, org["id"], agent["id"], True)
    scope = config["auto_run_scope"]
    assert scope["all_projects"] is False
    assert scope["project_ids"] == [allowed_project["id"]]
    assert scope["projects"] == [{"id": allowed_project["id"],
                                 "name": allowed_project["name"]}]

    inside = _create_ai_task(client, headers, allowed_project["id"])
    assert inside["status"] == "in_progress", _strip(inside)
    inside_attempts, inside_leases = _attempts_and_leases(inside["id"])
    assert len(inside_attempts) == 1 and len(inside_leases) == 1

    outside = _create_ai_task(client, headers, other_project["id"])
    assert outside["status"] == "todo", _strip(outside)
    outside_attempts, outside_leases = _attempts_and_leases(outside["id"])
    assert outside_attempts == [] and outside_leases == []


def test_no_auto_run_agent_leaves_task_unassigned(client, auth_headers):
    """组织里有 Agent（runner 开）但没开自动干活 → 不派发。"""
    headers = auth_headers
    org = _create_org(client, headers)
    project = _create_project(client, headers, org["id"])
    _create_agent(client, headers, org["id"])

    task = _create_ai_task(client, headers, project["id"])
    assert task["status"] == "todo", _strip(task)
    attempts, leases = _attempts_and_leases(task["id"])
    assert attempts == [] and leases == []


def test_offline_agent_is_not_assigned(client, auth_headers, db_session):
    """Agent 明确离线（心跳过期）时不抢单，任务留 TODO 等 pull 兜底。"""
    from models import Agent

    headers = auth_headers
    org = _create_org(client, headers)
    project = _create_project(client, headers, org["id"])
    agent = _create_agent(client, headers, org["id"])
    _set_auto_run(client, headers, org["id"], agent["id"], True)

    row = Agent.query.filter_by(id=agent["id"]).first()
    row.last_seen_at = datetime.utcnow() - timedelta(hours=3)
    db_session.commit()

    task = _create_ai_task(client, headers, project["id"])
    assert task["status"] == "todo", _strip(task)
    attempts, leases = _attempts_and_leases(task["id"])
    assert attempts == [] and leases == []


# ──────────────────── connector 入站路径（通用 Webhook） ────────────────────

GENERIC_TOKEN = "e2e-generic-token"
# 测试用的固定 Fernet key（与 test_connectors_auto_run.py 同一值，只为加密
# connector secret 用；不是任何环境的真实凭据）。
TEST_ENCRYPTION_KEY = "uCuDTIUbpnE0Z47hrUqyNY8w7SjtIwKxnvZTduXeN30="


@pytest.fixture(autouse=True)
def _encryption_key(monkeypatch):
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY)


def _enable_generic(client, headers, org_id, project_id, secret=GENERIC_TOKEN):
    resp = client.put(
        f"{BASE_URL}/workspaces/{org_id}/connectors/generic",
        json={"enabled": True, "secret": secret, "default_project_id": project_id},
        headers=headers,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)


def _generic_ingest(client, org_id, title, token=GENERIC_TOKEN, request_id=None):
    body = {"title": title}
    hdrs = {"X-Todo4AI-Token": token}
    if request_id:
        hdrs["X-Request-ID"] = request_id
    resp = client.post(f"{BASE_URL}/connectors/generic/{org_id}/ingest",
                       json=body, headers=hdrs)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return _data(resp)


def test_connector_ingest_triggers_auto_run_when_enabled(client, auth_headers, db_session):
    """connector 入站建的任务（非 REST 建任务路径）同样触发自动派发。"""
    headers = auth_headers
    org = _create_org(client, headers)
    project = _create_project(client, headers, org["id"])
    agent = _create_agent(client, headers, org["id"])
    _set_auto_run(client, headers, org["id"], agent["id"], True)
    _enable_generic(client, headers, org["id"], project["id"])

    result = _generic_ingest(client, org["id"], _unique("from-generic"))
    assert result["created"] is True
    assert result["auto_run"]["dispatched"] is True, result

    task_id = result["task_id"]
    from models import Task, TaskStatus
    task = db_session.get(Task, task_id)
    assert task.status == TaskStatus.IN_PROGRESS, task.status
    attempts, leases = _attempts_and_leases(task_id)
    assert len(attempts) == 1 and len(leases) == 1
    assert leases[0].agent_id == agent["id"] and leases[0].active is True


def test_connector_ingest_stays_todo_when_auto_run_disabled(client, auth_headers, db_session):
    """开关关闭时 connector 入站建的任务留在 TODO，不建租约。"""
    headers = auth_headers
    org = _create_org(client, headers)
    project = _create_project(client, headers, org["id"])
    agent = _create_agent(client, headers, org["id"])
    _set_auto_run(client, headers, org["id"], agent["id"], False)
    _enable_generic(client, headers, org["id"], project["id"])

    result = _generic_ingest(client, org["id"], _unique("from-generic-off"))
    assert result["created"] is True
    assert result["auto_run"]["dispatched"] is False, result

    from models import Task, TaskStatus
    task = db_session.get(Task, result["task_id"])
    assert task.status == TaskStatus.TODO, task.status
    attempts, leases = _attempts_and_leases(result["task_id"])
    assert attempts == [] and leases == []


def test_non_ai_task_is_never_auto_assigned(client, auth_headers):
    """普通（非 AI）任务不进自动派发，即使开关开着。"""
    headers = auth_headers
    org = _create_org(client, headers)
    project = _create_project(client, headers, org["id"])
    agent = _create_agent(client, headers, org["id"])
    _set_auto_run(client, headers, org["id"], agent["id"], True)

    task = _data(client.post(f"{BASE_URL}/tasks",
                             json={"project_id": project["id"],
                                   "title": _unique("human-task")},
                             headers=headers))
    assert task["status"] == "todo", _strip(task)
    assert task.get("is_ai_task") in (False, None), task.get("is_ai_task")
    attempts, leases = _attempts_and_leases(task["id"])
    assert attempts == [] and leases == []
