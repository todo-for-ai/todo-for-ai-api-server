"""Client Sessions API（api/client_sessions.py）单元回归。

覆盖：鉴权、register/heartbeat/progress/end 生命周期、用户隔离、
task/project 归属校验、列表筛选与 stale 派生、客户端目录、
以及 100 个会话同时上报的容量回归。
"""

import time
import uuid
from datetime import datetime, timedelta

import pytest
from flask_jwt_extended import create_access_token

from models import (
    ClientSession,
    ClientSessionEvent,
    Project,
    Task,
    TaskStatus,
    User,
    db,
)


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


BASE = "/todo-for-ai/api/v1/client-sessions"


def _user(prefix="cs"):
    u = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
             email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(u)
    db.session.commit()
    return u


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _project(owner):
    p = Project(name=f"p-{uuid.uuid4().hex[:6]}", owner_id=owner.id)
    db.session.add(p)
    db.session.commit()
    return p


def _task(project, owner):
    t = Task(title=f"t-{uuid.uuid4().hex[:6]}", project_id=project.id,
             owner_id=owner.id, status=TaskStatus.TODO)
    db.session.add(t)
    db.session.commit()
    return t


def test_auth_required(client):
    assert client.get(BASE).status_code == 401
    assert client.post(f"{BASE}/register", json={"session_key": "x"}).status_code == 401


def test_lifecycle_register_heartbeat_progress_end(client):
    user = _user()
    headers = _headers(user)

    resp = client.post(f"{BASE}/register", headers=headers, json={
        "session_key": "cc-1",
        "client": "claude-code",
        "title": "修登录 bug",
        "cwd": "/repo/demo",
        "model": "claude-x",
        "metadata": {"transcript_path": "/tmp/t.jsonl"},
    })
    assert resp.status_code == 200
    session = resp.get_json()["data"]
    assert session["client"] == "claude_code"
    assert session["state"] == "running"
    assert session["effective_state"] == "running"
    assert session["progress_percent"] == 0

    resp = client.post(f"{BASE}/cc-1/heartbeat", headers=headers, json={
        "state": "idle", "progress_percent": 30, "progress_note": "等待输入",
    })
    assert resp.status_code == 200
    assert resp.get_json()["data"]["state"] == "idle"

    resp = client.post(f"{BASE}/cc-1/progress", headers=headers, json={
        "kind": "tool_use", "message": "调用工具 Edit", "percent": 55,
        "state": "running", "tool_name": "Edit",
        "tool_input": {"file_path": "a.py"},
        "usage": {"input_tokens": 10},
    })
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body["event"]["kind"] == "tool_use"
    assert body["session"]["progress_percent"] == 55
    assert body["session"]["state"] == "running"

    resp = client.get(f"{BASE}/cc-1", headers=headers)
    assert resp.status_code == 200
    detail = resp.get_json()["data"]
    assert detail["progress_note"] == "调用工具 Edit"
    assert len(detail["events"]) == 1
    assert detail["events"][0]["tool_name"] == "Edit"
    assert detail["metadata"]["transcript_path"] == "/tmp/t.jsonl"

    resp = client.post(f"{BASE}/cc-1/end", headers=headers, json={
        "state": "completed", "progress_note": "完成",
    })
    assert resp.status_code == 200
    ended = resp.get_json()["data"]
    assert ended["state"] == "completed"
    assert ended["effective_state"] == "completed"
    assert ended["ended_at"] is not None


def test_register_is_idempotent_upsert(client):
    user = _user()
    headers = _headers(user)
    client.post(f"{BASE}/register", headers=headers, json={
        "session_key": "cc-same", "title": "first",
    })
    client.post(f"{BASE}/register", headers=headers, json={
        "session_key": "cc-same", "title": "second",
    })
    assert ClientSession.query.count() == 1
    resp = client.get(f"{BASE}", headers=headers)
    items = resp.get_json()["data"]["items"]
    assert len(items) == 1 and items[0]["title"] == "second"


def test_user_isolation(client):
    alice, bob = _user("a"), _user("b")
    ha, hb = _headers(alice), _headers(bob)
    client.post(f"{BASE}/register", headers=ha, json={"session_key": "shared"})
    assert client.post(f"{BASE}/shared/heartbeat", headers=hb, json={}).status_code == 404
    assert client.post(f"{BASE}/shared/progress", headers=hb, json={"message": "x"}).status_code == 404
    assert client.post(f"{BASE}/shared/end", headers=hb, json={}).status_code == 404
    assert client.get(f"{BASE}/shared", headers=hb).status_code == 404
    assert client.get(BASE, headers=hb).get_json()["data"]["items"] == []

    # 同一 session_key 不同用户互不影响
    client.post(f"{BASE}/register", headers=hb, json={"session_key": "shared"})
    assert ClientSession.query.count() == 2


def test_validation_errors(client):
    user = _user()
    headers = _headers(user)
    assert client.post(f"{BASE}/register", headers=headers, json={}).status_code == 400
    assert client.post(f"{BASE}/register", headers=headers,
                       json={"session_key": "x", "state": "bogus"}).status_code == 400
    client.post(f"{BASE}/register", headers=headers, json={"session_key": "x"})
    assert client.post(f"{BASE}/x/end", headers=headers,
                       json={"state": "running"}).status_code == 400
    assert client.post(f"{BASE}/x/heartbeat", headers=headers,
                       json={"state": "bogus"}).status_code == 400
    assert client.post(f"{BASE}/missing/progress", headers=headers,
                       json={"kind": "note"}).status_code == 404


def test_task_and_project_ownership_validation(client):
    alice, bob = _user("a"), _user("b")
    ha, hb = _headers(alice), _headers(bob)
    project = _project(alice)
    task = _task(project, alice)

    resp = client.post(f"{BASE}/register", headers=ha, json={
        "session_key": "cc-task", "project_id": project.id, "task_id": task.id,
    })
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["task_id"] == task.id and data["project_id"] == project.id

    # 他人不能绑定到 alice 的项目/任务
    resp = client.post(f"{BASE}/register", headers=hb, json={
        "session_key": "cc-other", "project_id": project.id,
    })
    assert resp.status_code == 403
    resp = client.post(f"{BASE}/register", headers=hb, json={
        "session_key": "cc-other", "task_id": task.id,
    })
    assert resp.status_code == 403

    # 不存在的资源 404
    assert client.post(f"{BASE}/register", headers=ha, json={
        "session_key": "cc-x", "task_id": 999999,
    }).status_code == 404
    assert client.post(f"{BASE}/register", headers=ha, json={
        "session_key": "cc-x", "project_id": 999999,
    }).status_code == 404


def test_list_filters_summary_and_stale(client):
    user = _user()
    headers = _headers(user)
    client.post(f"{BASE}/register", headers=headers,
                json={"session_key": "run-1", "client": "claude_code"})
    client.post(f"{BASE}/register", headers=headers,
                json={"session_key": "idle-1", "client": "codex"})
    client.post(f"{BASE}/idle-1/heartbeat", headers=headers, json={"state": "idle"})
    client.post(f"{BASE}/register", headers=headers,
                json={"session_key": "done-1", "client": "claude_code"})
    client.post(f"{BASE}/done-1/end", headers=headers, json={"state": "completed"})
    client.post(f"{BASE}/register", headers=headers,
                json={"session_key": "stale-1", "client": "claude_code"})

    stale_row = ClientSession.query.filter_by(session_key="stale-1").first()
    stale_row.last_heartbeat_at = datetime.utcnow() - timedelta(seconds=300)
    db.session.commit()

    data = client.get(BASE, headers=headers).get_json()["data"]
    assert data["total"] == 4
    assert data["summary"]["running"] == 1
    assert data["summary"]["idle"] == 1
    assert data["summary"]["completed"] == 1
    assert data["summary"]["stale"] == 1

    by_state = client.get(f"{BASE}?state=stale", headers=headers).get_json()["data"]
    assert [i["session_key"] for i in by_state["items"]] == ["stale-1"]

    by_client = client.get(f"{BASE}?client=codex", headers=headers).get_json()["data"]
    assert [i["session_key"] for i in by_client["items"]] == ["idle-1"]

    active = client.get(f"{BASE}?active_only=1", headers=headers).get_json()["data"]
    keys = {i["session_key"] for i in active["items"]}
    assert "done-1" not in keys and len(keys) == 3

    paged = client.get(f"{BASE}?limit=1&offset=0", headers=headers).get_json()["data"]
    assert len(paged["items"]) == 1 and paged["total"] == 4


def test_clients_catalog(client):
    user = _user()
    headers = _headers(user)
    client.post(f"{BASE}/register", headers=headers,
                json={"session_key": "c1", "client": "claude_code"})
    data = client.get(f"{BASE}/clients", headers=headers).get_json()["data"]
    keys = [item["key"] for item in data["items"]]
    assert "claude_code" in keys and "codex" in keys
    claude = next(i for i in data["items"] if i["key"] == "claude_code")
    assert claude["capabilities"]["supports_hooks"] is True
    assert claude["session_count"] == 1


def test_hundred_sessions_reporting(client):
    """100 个会话并发上报的容量回归（单进程 test client 顺序压测）。"""
    user = _user("h")
    headers = _headers(user)
    started = time.time()
    for i in range(100):
        key = f"cc-100-{i}"
        resp = client.post(f"{BASE}/register", headers=headers, json={
            "session_key": key, "client": "claude_code",
            "title": f"session {i}", "cwd": f"/repo/proj-{i % 5}",
        })
        assert resp.status_code == 200
        assert client.post(f"{BASE}/{key}/heartbeat", headers=headers, json={
            "state": "running", "progress_percent": 10,
        }).status_code == 200
        assert client.post(f"{BASE}/{key}/progress", headers=headers, json={
            "kind": "tool_use", "message": "调用工具 Read", "percent": 20 + i % 60,
            "tool_name": "Read",
        }).status_code == 200
    elapsed = time.time() - started

    data = client.get(f"{BASE}?limit=500", headers=headers).get_json()["data"]
    assert data["total"] == 100
    assert len(data["items"]) == 100
    assert data["summary"].get("running") == 100
    assert ClientSessionEvent.query.count() == 100
    assert elapsed < 30, f"100 sessions reporting too slow: {elapsed:.2f}s"


def test_agent_session_token_auth_maps_to_agent_owner(client):
    """agent-runtime 用 ags_ 会话令牌上报，会话归属 Agent 所有者用户。"""
    from models import Agent, AgentSession

    owner = _user("agent_owner")
    other = _user("agent_other")
    agent = Agent(name=f"runner-{uuid.uuid4().hex[:6]}", owner_id=owner.id, workspace_id=1)
    db.session.add(agent)
    db.session.commit()
    session_row, raw_token = AgentSession.create_session(agent.id, 1, ttl_seconds=900)
    db.session.add(session_row)
    db.session.commit()
    headers = {"Authorization": f"Bearer {raw_token}"}

    resp = client.post(f"{BASE}/register", headers=headers, json={
        "session_key": "cc-agent-1",
        "client": "claude_code",
        "title": "runtime 托管任务",
        "cwd": "/workspace/task-1",
        "metadata": {"host": "runner-1", "process_managed": True},
    })
    assert resp.status_code == 200
    assert resp.get_json()["data"]["title"] == "runtime 托管任务"
    assert client.post(f"{BASE}/cc-agent-1/progress", headers=headers, json={
        "kind": "tool_use", "message": "调用工具 Edit", "percent": 60,
        "tool_name": "Edit",
    }).status_code == 200
    assert client.post(f"{BASE}/cc-agent-1/end", headers=headers, json={
        "state": "completed",
        "metadata": {"exit_code": 0, "duration_ms": 1234},
    }).status_code == 200

    # 所有者用户能在看板看到；其它用户不可见
    data = client.get(f"{BASE}?include_ended=1", headers=_headers(owner)).get_json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["session_key"] == "cc-agent-1"
    assert data["items"][0]["effective_state"] == "completed"
    assert data["items"][0]["metadata"]["host"] == "runner-1"
    assert data["items"][0]["metadata"]["exit_code"] == 0
    assert client.get(f"{BASE}", headers=_headers(other)).get_json()["data"]["total"] == 0
    assert client.get(f"{BASE}/cc-agent-1", headers=_headers(other)).status_code == 404


def test_agent_session_token_rejects_inactive_or_revoked(client):
    from models import Agent, AgentSession, AgentStatus

    owner = _user("agent_inactive_owner")
    agent = Agent(name=f"runner-{uuid.uuid4().hex[:6]}", owner_id=owner.id,
                  workspace_id=1, status=AgentStatus.INACTIVE)
    db.session.add(agent)
    db.session.commit()
    session_row, raw_token = AgentSession.create_session(agent.id, 1, ttl_seconds=900)
    db.session.add(session_row)
    db.session.commit()
    headers = {"Authorization": f"Bearer {raw_token}"}
    assert client.get(BASE, headers=headers).status_code == 401
    assert client.post(f"{BASE}/register", headers=headers,
                       json={"session_key": "x"}).status_code == 401
