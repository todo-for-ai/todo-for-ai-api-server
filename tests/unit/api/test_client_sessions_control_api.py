"""Client Sessions 预算 + 接管指令通道单元回归。

覆盖：预算登记/更新/校验、用量累计与超限判定、指令入队/消费/ack、
user_message 事件落库、事件增量拉取、用户隔离、终态拒绝。
"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    ClientSession,
    ClientSessionCommand,
    ClientSessionEvent,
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


def _user(prefix="cc"):
    u = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
             email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(u)
    db.session.commit()
    return u


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _register(client, headers, key="cc-1", **extra):
    body = {"session_key": key, "client": "claude_code"}
    body.update(extra)
    resp = client.post(f"{BASE}/register", headers=headers, json=body)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


def test_register_with_budget_and_invalid_values(client):
    user = _user()
    headers = _headers(user)
    session = _register(
        client, headers,
        time_budget_seconds=3600, token_budget=100000, cost_budget_usd=1.5,
        budget_policy="stop",
    )
    budget = session["budget"]
    assert budget["time_budget_seconds"] == 3600
    assert budget["token_budget"] == 100000
    assert budget["cost_budget_usd"] == 1.5
    assert budget["used_tokens"] == 0 and budget["used_seconds"] == 0
    assert budget["has_budget"] is True
    assert budget["exceeded"] is False
    assert budget["policy"] == "stop"

    for bad in (
        {"time_budget_seconds": -1},
        {"token_budget": "abc"},
        {"cost_budget_usd": -0.1},
        {"budget_policy": "explode"},
    ):
        resp = client.post(f"{BASE}/register", headers=headers,
                           json={"session_key": "bad", **bad})
        assert resp.status_code == 400, bad


def test_usage_accumulates_and_marks_budget_exceeded(client):
    user = _user()
    headers = _headers(user)
    _register(client, headers, time_budget_seconds=10, token_budget=100)

    resp = client.post(f"{BASE}/cc-1/usage", headers=headers, json={
        "input_tokens": 60, "output_tokens": 20,
        "cache_read_input_tokens": 500,
        "cost_usd": 0.02, "elapsed_seconds": 4,
    })
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["budget"]["used_tokens"] == 80
    assert data["budget"]["used_seconds"] == 4
    assert data["budget"]["used_cost_usd"] == 0.02
    assert data["budget"]["token_exceeded"] is False
    assert data["session"]["metadata"]["usage"]["cache_read_input_tokens"] == 500

    resp = client.post(f"{BASE}/cc-1/usage", headers=headers, json={
        "tokens": 30, "elapsed_seconds": 7,
    })
    assert resp.status_code == 200
    budget = resp.get_json()["data"]["budget"]
    assert budget["used_tokens"] == 110
    assert budget["used_seconds"] == 11
    assert budget["token_exceeded"] is True
    assert budget["time_exceeded"] is True
    assert budget["exceeded"] is True
    assert budget["remaining_tokens"] == 0
    assert budget["remaining_seconds"] == 0

    # set 模式覆盖而不是累加
    resp = client.post(f"{BASE}/cc-1/usage", headers=headers, json={
        "mode": "set", "input_tokens": 10, "output_tokens": 5, "elapsed_seconds": 2,
    })
    budget = resp.get_json()["data"]["budget"]
    assert budget["used_tokens"] == 15 and budget["used_seconds"] == 2
    assert budget["exceeded"] is False

    for bad in (
        {"input_tokens": -5}, {"cost_usd": "x"},
        {"elapsed_seconds": -1}, {"mode": "bogus"},
    ):
        assert client.post(f"{BASE}/cc-1/usage", headers=headers,
                           json=bad).status_code == 400, bad


def test_message_command_queue_consume_ack_and_event(client):
    user = _user()
    headers = _headers(user)
    _register(client, headers)

    resp = client.post(f"{BASE}/cc-1/commands", headers=headers, json={
        "kind": "message", "payload": {"text": "  继续第三步  "},
    })
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    cmd = data["command"]
    assert cmd["kind"] == "message"
    assert cmd["payload"] == {"text": "继续第三步"}
    assert cmd["status"] == "pending"
    assert data["event"]["kind"] == "user_message"
    assert data["event"]["message"] == "继续第三步"

    # 用户查看历史不消费
    listed = client.get(f"{BASE}/cc-1/commands", headers=headers).get_json()["data"]
    assert len(listed["items"]) == 1 and listed["items"][0]["status"] == "pending"

    # 客户端消费（consume=1）只拿 pending 并标记 delivered
    consumed = client.get(
        f"{BASE}/cc-1/commands?consume=1&after_id=0", headers=headers
    ).get_json()["data"]
    assert [c["id"] for c in consumed["items"]] == [cmd["id"]]
    assert consumed["items"][0]["status"] == "delivered"
    assert consumed["last_id"] == cmd["id"]

    # 再次消费不再重复投递
    again = client.get(
        f"{BASE}/cc-1/commands?consume=1&after_id=0", headers=headers
    ).get_json()["data"]
    assert again["items"] == []

    # ack 记录结果
    resp = client.post(
        f"{BASE}/cc-1/commands/{cmd['id']}/ack", headers=headers,
        json={"status": "done", "result": "injected"},
    )
    assert resp.status_code == 200
    acked = resp.get_json()["data"]["command"]
    assert acked["status"] == "done" and acked["result"] == "injected"
    assert acked["completed_at"] is not None

    # after_id 翻页：新指令 id 更大
    resp = client.post(f"{BASE}/cc-1/commands", headers=headers, json={
        "kind": "message", "payload": {"text": "第二条"},
    })
    second = resp.get_json()["data"]["command"]
    tail = client.get(
        f"{BASE}/cc-1/commands?consume=1&after_id={cmd['id']}", headers=headers
    ).get_json()["data"]
    assert [c["id"] for c in tail["items"]] == [second["id"]]


def test_takeover_and_handback_commands_queue_with_events(client):
    user = _user()
    headers = _headers(user)
    _register(client, headers, key="cc-control")

    resp = client.post(f"{BASE}/cc-control/commands", headers=headers, json={
        "kind": "takeover", "payload": {"reason": "人工排查", "interrupt": True},
    })
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["command"]["kind"] == "takeover"
    assert data["command"]["payload"] == {
        "reason": "人工排查", "interrupt": True,
    }
    assert data["event"]["kind"] == "command"
    assert "人类接管" in data["event"]["message"]
    assert "人工排查" in data["event"]["message"]

    resp = client.post(f"{BASE}/cc-control/commands", headers=headers, json={
        "kind": "handback", "payload": {"reason": "继续自动运行"},
    })
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["command"]["kind"] == "handback"
    assert data["command"]["payload"] == {"reason": "继续自动运行"}
    assert "交还自动模式" in data["event"]["message"]

    consumed = client.get(
        f"{BASE}/cc-control/commands?consume=1&after_id=0", headers=headers
    ).get_json()["data"]
    assert [c["kind"] for c in consumed["items"]] == ["takeover", "handback"]


def test_budget_command_updates_limits_and_enqueues_snapshot(client):
    user = _user()
    headers = _headers(user)
    _register(client, headers, token_budget=100)

    resp = client.post(f"{BASE}/cc-1/commands", headers=headers, json={
        "kind": "budget",
        "payload": {"add_tokens": 900, "add_time_seconds": 1800,
                    "cost_budget_usd": 2, "budget_policy": "stop"},
    })
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["session"]["budget"]["token_budget"] == 1000
    assert data["session"]["budget"]["time_budget_seconds"] == 1800
    assert data["session"]["budget"]["cost_budget_usd"] == 2
    assert data["session"]["budget"]["policy"] == "stop"
    assert data["command"]["payload"] == {
        "time_budget_seconds": 1800,
        "token_budget": 1000,
        "cost_budget_usd": 2.0,
        "budget_policy": "stop",
    }
    assert data["event"]["kind"] == "command"

    assert client.post(f"{BASE}/cc-1/commands", headers=headers, json={
        "kind": "budget", "payload": {"add_tokens": -1},
    }).status_code == 400
    assert client.post(f"{BASE}/cc-1/commands", headers=headers, json={
        "kind": "budget", "payload": {},
    }).status_code == 400


def test_command_validation_terminal_and_isolation(client):
    alice, bob = _user("a"), _user("b")
    ha, hb = _headers(alice), _headers(bob)
    _register(client, ha, key="s1")

    assert client.post(f"{BASE}/s1/commands", headers=ha,
                       json={"kind": "bogus"}).status_code == 400
    assert client.post(f"{BASE}/s1/commands", headers=ha,
                       json={"kind": "message", "payload": {}}).status_code == 400
    assert client.post(f"{BASE}/s1/commands", headers=ha,
                       json={"kind": "message", "payload": {
                           "text": "x" * 20001}}).status_code == 400
    assert client.post(f"{BASE}/s1/commands", headers=ha,
                       json={"kind": "message", "payload": "not-object"}).status_code == 400

    # 他人不可下发/查看/ack
    assert client.post(f"{BASE}/s1/commands", headers=hb,
                       json={"kind": "interrupt"}).status_code == 404
    assert client.get(f"{BASE}/s1/commands", headers=hb).status_code == 404
    resp = client.post(f"{BASE}/s1/commands", headers=ha, json={"kind": "interrupt"})
    cmd_id = resp.get_json()["data"]["command"]["id"]
    assert client.post(f"{BASE}/s1/commands/{cmd_id}/ack", headers=hb,
                       json={"status": "done"}).status_code == 404

    # 终态会话拒绝新指令
    assert client.post(f"{BASE}/s1/end", headers=ha,
                       json={"state": "stopped"}).status_code == 200
    assert client.post(f"{BASE}/s1/commands", headers=ha,
                       json={"kind": "message", "payload": {"text": "hi"}}).status_code == 409


def test_events_incremental_fetch(client):
    user = _user()
    headers = _headers(user)
    _register(client, headers, key="ev")
    for i in range(5):
        assert client.post(f"{BASE}/ev/progress", headers=headers, json={
            "kind": "note", "message": f"m{i}",
        }).status_code == 200
    page1 = client.get(f"{BASE}/ev/events?after_id=0&limit=2", headers=headers).get_json()["data"]
    assert [e["message"] for e in page1["items"]] == ["m0", "m1"]
    assert page1["has_more"] is True
    page2 = client.get(
        f"{BASE}/ev/events?after_id={page1['last_id']}&limit=10", headers=headers
    ).get_json()["data"]
    assert [e["message"] for e in page2["items"]] == ["m2", "m3", "m4"]
    assert page2["has_more"] is False
    assert page2["last_id"] == page1["last_id"] + 3
    # 用户隔离
    other = _headers(_user("o"))
    assert client.get(f"{BASE}/ev/events", headers=other).status_code == 404


def test_client_session_budget_dict_for_legacy_session_without_budget(client):
    user = _user()
    headers = _headers(user)
    session = _register(client, headers, key="plain")
    budget = session["budget"]
    assert budget["has_budget"] is False
    assert budget["remaining_tokens"] is None
    assert budget["exceeded"] is False
    assert budget["policy"] == "pause"
    assert ClientSession.query.filter_by(session_key="plain").count() == 1
    assert ClientSessionCommand.query.count() == 0
    assert ClientSessionEvent.query.count() == 0
