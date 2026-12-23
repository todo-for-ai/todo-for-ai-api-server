"""站内通知 API 单元回归。

覆盖：鉴权与用户隔离、列表筛选/分页/未读统计、已读/未读/归档/恢复/批量操作、
偏好开关（禁用事件容错）以及 WebSocket 实时推送辅助。
"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import User, UserNotification, UserSettings, db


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


BASE = "/todo-for-ai/api/v1/notifications"


def _user(prefix="n"):
    user = User(
        username=f"{prefix}_{uuid.uuid4().hex[:8]}",
        email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io",
    )
    db.session.add(user)
    db.session.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _notify(user, *, title="标题", category="task", level="info", read=False, archived=False):
    from datetime import datetime
    key = uuid.uuid4().hex
    row = UserNotification(
        user_id=user.id,
        event_id=f"evt-{key}",
        event_type="task.created" if category == "task" else "personal_agent_reminder",
        category=category,
        title=title,
        body=f"正文-{title}",
        level=level,
        link_url="/todo-for-ai/pages/tasks/1",
        resource_type="task" if category == "task" else "personal_agent",
        dedup_key=f"dedup-{key}",
        read_at=datetime.utcnow() if read else None,
        archived_at=datetime.utcnow() if archived else None,
    )
    db.session.add(row)
    db.session.commit()
    return row


def test_auth_required(client):
    assert client.get(BASE).status_code == 401
    assert client.get(f"{BASE}/unread-count").status_code == 401
    assert client.post(f"{BASE}/1/read").status_code == 401


def test_list_filters_and_pagination(client):
    user = _user()
    _notify(user, title="任务1")
    _notify(user, title="任务2", read=True)
    _notify(user, title="提醒1", category="agent")
    _notify(user, title="已归档", archived=True)

    resp = client.get(BASE, headers=_headers(user))
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert len(data["items"]) == 3
    assert data["unread_count"] == 2
    assert data["unread_by_category"] == {"task": 1, "agent": 1}

    resp = client.get(f"{BASE}?unread_only=true", headers=_headers(user))
    assert {item["title"] for item in resp.get_json()["data"]["items"]} == {"任务1", "提醒1"}

    resp = client.get(f"{BASE}?category=task", headers=_headers(user))
    assert {item["title"] for item in resp.get_json()["data"]["items"]} == {"任务1", "任务2"}

    resp = client.get(f"{BASE}?include_archived=true", headers=_headers(user))
    assert len(resp.get_json()["data"]["items"]) == 4

    resp = client.get(f"{BASE}?page=2&per_page=1", headers=_headers(user))
    page_data = resp.get_json()["data"]
    assert len(page_data["items"]) == 1
    assert page_data["pagination"]["page"] == 2
    assert page_data["pagination"]["total"] == 3


def test_unread_count_by_category(client):
    user = _user()
    _notify(user)
    _notify(user, category="agent")
    resp = client.get(f"{BASE}/unread-count", headers=_headers(user))
    assert resp.get_json()["data"] == {
        "count": 2,
        "by_category": {"task": 1, "agent": 1},
    }


def test_read_unread_archive_lifecycle(client):
    user = _user()
    row = _notify(user, title="生命周期")
    headers = _headers(user)

    resp = client.post(f"{BASE}/{row.id}/read", headers=headers)
    assert resp.get_json()["data"]["is_read"] is True

    resp = client.post(f"{BASE}/{row.id}/unread", headers=headers)
    assert resp.get_json()["data"]["is_read"] is False

    resp = client.post(f"{BASE}/{row.id}/archive", headers=headers)
    archived = resp.get_json()["data"]
    assert archived["archived_at"] is not None

    resp = client.get(BASE, headers=headers)
    assert resp.get_json()["data"]["items"] == []
    assert resp.get_json()["data"]["unread_count"] == 0

    resp = client.post(f"{BASE}/{row.id}/unarchive", headers=headers)
    assert resp.get_json()["data"]["archived_at"] is None

    resp = client.get(BASE, headers=headers)
    assert len(resp.get_json()["data"]["items"]) == 1


def test_delete_alias_archives(client):
    user = _user()
    row = _notify(user)
    resp = client.delete(f"{BASE}/{row.id}", headers=_headers(user))
    assert resp.status_code == 200
    assert resp.get_json()["data"]["archived_at"] is not None


def test_read_all_and_archive_read(client):
    user = _user()
    _notify(user, title="未读")
    _notify(user, title="已读", read=True)
    _notify(user, title="已归档", read=True, archived=True)
    headers = _headers(user)

    resp = client.post(f"{BASE}/read-all", headers=headers)
    assert resp.get_json()["data"]["updated"] == 1
    assert client.get(f"{BASE}/unread-count", headers=headers).get_json()["data"]["count"] == 0

    resp = client.post(f"{BASE}/archive-read", headers=headers)
    # 未读已在上一步变已读，所以除已归档那条外全部归档
    assert resp.get_json()["data"]["archived"] == 2
    assert client.get(BASE, headers=headers).get_json()["data"]["items"] == []


def test_cannot_touch_other_users_notification(client):
    owner = _user("o")
    other = _user("x")
    row = _notify(owner)
    headers = _headers(other)
    for method, path in [
        ("post", f"{BASE}/{row.id}/read"),
        ("post", f"{BASE}/{row.id}/unread"),
        ("post", f"{BASE}/{row.id}/archive"),
        ("post", f"{BASE}/{row.id}/unarchive"),
        ("delete", f"{BASE}/{row.id}"),
    ]:
        resp = getattr(client, method)(path, headers=headers)
        assert resp.status_code == 404
    # 其他用户列表也看不到
    assert client.get(BASE, headers=headers).get_json()["data"]["items"] == []


def test_event_catalog_includes_reminder(client):
    user = _user()
    resp = client.get(f"{BASE}/notification-event-catalog", headers=_headers(user))
    items = resp.get_json()["data"]["items"]
    by_type = {item["event_type"]: item for item in items}
    assert "personal_agent_reminder" in by_type
    assert by_type["personal_agent_reminder"]["supports_in_app"] is True


def test_preference_disable_events_tolerates_legacy_entries():
    from api.notification_service import (
        is_in_app_notification_enabled,
        push_in_app_notifications,
    )
    user = _user()
    settings = UserSettings(user_id=user.id, language="zh-CN", settings_data={
        "notification_preferences": {
            "in_app_enabled": True,
            "disabled_events": ["task.completed", "legacy.unknown"],
        },
    })
    db.session.add(settings)
    db.session.commit()
    assert is_in_app_notification_enabled(user.id, "task.completed") is False
    assert is_in_app_notification_enabled(user.id, "task.created") is True
    assert is_in_app_notification_enabled(user.id, "personal_agent_reminder") is True

    settings.settings_data = {"notification_preferences": {"in_app_enabled": False}}
    db.session.commit()
    assert is_in_app_notification_enabled(user.id, "task.created") is False


def test_push_in_app_notifications_emits_to_user(monkeypatch):
    from api import user_websocket
    from api.notification_service import push_in_app_notifications

    user = _user()
    row = _notify(user, title="推送测试")
    calls = []
    monkeypatch.setattr(
        user_websocket,
        "push_to_user",
        lambda uid, event, payload: calls.append((uid, event, payload)),
    )
    pushed = push_in_app_notifications([row])
    assert pushed == 1
    uid, event, payload = calls[0]
    assert uid == user.id
    assert event == "notification"
    assert payload["id"] == row.id
    assert payload["title"] == "推送测试"
    assert payload["link_url"].startswith("/todo-for-ai/pages/tasks/")
