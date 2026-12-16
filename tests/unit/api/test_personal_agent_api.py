"""Personal Agent API（api/agents/personal.py + services/personal_agent.py）测试。

覆盖：幂等 provision、配置更新、上下文包、同侪发现、个人记忆 CRUD、
跨用户私信（共享工作区约束）、任务委托的创建/接受/拒绝/取消与权限。

约定：自建 User/Organization/Project/Task，不复用会级联删除的 factory。
"""

import itertools
import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"
_TASK_ID = itertools.count(9_200_001)


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io")
    db_session.add(user)
    db_session.commit()
    return user


def _make_org(db_session, owner, name=None):
    from models import Organization, OrganizationMember, OrganizationMemberStatus
    org = Organization(owner_id=owner.id, name=name or f"org_{uuid.uuid4().hex[:6]}",
                       slug=f"org-{uuid.uuid4().hex[:10]}")
    db_session.add(org)
    db_session.commit()
    db_session.add(OrganizationMember(
        organization_id=org.id, user_id=owner.id,
        status=OrganizationMemberStatus.ACTIVE,
    ))
    db_session.commit()
    return org


def _join_org(db_session, org, user):
    from models import OrganizationMember, OrganizationMemberStatus
    db_session.add(OrganizationMember(
        organization_id=org.id, user_id=user.id,
        status=OrganizationMemberStatus.ACTIVE,
    ))
    db_session.commit()


def _make_project(db_session, owner, org=None):
    from models import Project
    project = Project(name=f"proj_{uuid.uuid4().hex[:6]}", owner_id=owner.id,
                      organization_id=org.id if org else None, status="ACTIVE")
    db_session.add(project)
    db_session.commit()
    return project


def _make_task(db_session, user, project):
    from models import Task
    task = Task(id=next(_TASK_ID), title=f"task_{uuid.uuid4().hex[:8]}",
                content="do it", project_id=project.id, owner_id=user.id,
                status="TODO", is_ai_task=False)
    db_session.add(task)
    db_session.commit()
    return task


def _provision(client, user):
    resp = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


@pytest.fixture
def duo(db_session):
    """同组织两个用户 + 项目/任务（A 为项目 owner）。"""
    alice = _make_user(db_session, "alice")
    bob = _make_user(db_session, "bob")
    org = _make_org(db_session, alice)
    _join_org(db_session, org, bob)
    project = _make_project(db_session, alice, org)
    task = _make_task(db_session, alice, project)
    return {"alice": alice, "bob": bob, "org": org,
            "project": project, "task": task}


# ───────────────────────── provision / 更新 ─────────────────────────

def test_get_personal_agent_provisions_once(client, db_session):
    from models import Agent, PersonalAgentProfile
    user = _make_user(db_session)
    org = _make_org(db_session, user)

    first = _provision(client, user)
    assert first["created"] is True
    assert first["workspace_id"] == org.id
    assert first["agent"]["id"] == first["agent_id"]
    assert first["agent"]["kind"] == "assistant"

    second = _provision(client, user)
    assert second["created"] is False
    assert second["id"] == first["id"]
    assert PersonalAgentProfile.query.filter_by(user_id=user.id).count() == 1
    assert Agent.query.filter_by(owner_id=user.id).count() == 1


def test_personal_agent_backfills_workspace_after_joining_org(client, db_session):
    from models import Agent, PersonalAgentProfile
    user = _make_user(db_session)
    # 先以个人模式 provision：此时还没有组织
    first = _provision(client, user)
    assert first["workspace_id"] is None

    org = _make_org(db_session, user)
    second = _provision(client, user)
    assert second["created"] is False
    assert second["workspace_id"] == org.id

    profile = PersonalAgentProfile.query.filter_by(user_id=user.id).one()
    assert profile.workspace_id == org.id
    assert db_session.get(Agent, profile.agent_id).workspace_id == org.id

    # 工作区回填后个人记忆立即可用
    resp = client.post(f"{BASE_URL}/agents/personal/memories", json={
        "title": "回填后可写", "content": "workspace backfill works",
    }, headers=_headers(user))
    assert resp.status_code == 201, resp.get_json()


def test_update_personal_agent_syncs_agent_display_and_soul(client, db_session):
    from models import Agent
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)

    resp = client.put(f"{BASE_URL}/agents/personal", json={
        "display_name": "小艾",
        "persona": "冷静、严谨，优先给出可执行结论。",
        "language": "zh-CN",
        "auto_accept_delegations": True,
        "settings": {"tone": "concise"},
    }, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["display_name"] == "小艾"
    assert data["auto_accept_delegations"] is True

    agent = db_session.get(Agent, profile["agent_id"])
    assert agent.display_name == "小艾"
    assert "冷静、严谨" in (agent.soul_markdown or "")


def test_update_rejects_unknown_fields_and_bad_project(client, db_session):
    other = _make_user(db_session, "other")
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    foreign_project = _make_project(db_session, other)

    resp = client.put(f"{BASE_URL}/agents/personal",
                      json={"unknown_field": 1}, headers=_headers(user))
    assert resp.status_code == 400

    resp = client.put(f"{BASE_URL}/agents/personal",
                      json={"default_project_id": foreign_project.id},
                      headers=_headers(user))
    assert resp.status_code == 400


# ───────────────────────── 记忆 ─────────────────────────

def test_personal_memory_crud(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    created = client.post(f"{BASE_URL}/agents/personal/memories", json={
        "title": "报告偏好",
        "content": "周报先给结论，再给风险，最后给下一步。",
        "kind": "preference",
    }, headers=_headers(user))
    assert created.status_code == 201, created.get_json()
    memory = created.get_json()["data"]["memory"]
    assert created.get_json()["data"]["created"] is True

    # 同内容重复写入 → 幂等命中
    again = client.post(f"{BASE_URL}/agents/personal/memories", json={
        "title": "报告偏好",
        "content": "周报先给结论，再给风险，最后给下一步。",
        "kind": "preference",
    }, headers=_headers(user))
    assert again.status_code == 200
    assert again.get_json()["data"]["created"] is False
    assert again.get_json()["data"]["memory"]["id"] == memory["id"]

    listed = client.get(f"{BASE_URL}/agents/personal/memories?query=周报",
                        headers=_headers(user))
    assert listed.status_code == 200
    assert [m["id"] for m in listed.get_json()["data"]["items"]] == [memory["id"]]

    deleted = client.delete(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                            headers=_headers(user))
    assert deleted.status_code == 200
    assert client.get(f"{BASE_URL}/agents/personal/memories",
                      headers=_headers(user)).get_json()["data"]["items"] == []

    # 重复遗忘 → 404
    assert client.delete(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                         headers=_headers(user)).status_code == 404


def test_personal_memory_requires_workspace(client, db_session):
    user = _make_user(db_session)  # 未加入任何组织
    _provision(client, user)
    resp = client.post(f"{BASE_URL}/agents/personal/memories",
                       json={"title": "t", "content": "c"}, headers=_headers(user))
    assert resp.status_code == 400
    assert "workspace" in resp.get_json()["message"]


def test_forgotten_memory_can_be_remembered_again(client, db_session):
    """遗忘后用相同内容重新记忆：应复用原行并置回有效（不能被软删行噎住）。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    body = {"title": "部署偏好", "content": "发布前先在 127.0.0.1 跑 smoke:pages"}
    first = client.post(f"{BASE_URL}/agents/personal/memories", json=body,
                        headers=_headers(user))
    assert first.status_code == 201
    memory_id = first.get_json()["data"]["memory"]["id"]

    assert client.delete(f"{BASE_URL}/agents/personal/memories/{memory_id}",
                         headers=_headers(user)).status_code == 200

    again = client.post(f"{BASE_URL}/agents/personal/memories", json=body,
                        headers=_headers(user))
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["data"]["created"] is True
    assert again.get_json()["data"]["memory"]["id"] == memory_id
    assert [m["id"] for m in client.get(
        f"{BASE_URL}/agents/personal/memories", headers=_headers(user)
    ).get_json()["data"]["items"]] == [memory_id]


def test_context_recall_returns_memory_hits(client, db_session):
    """context?query= 的记忆召回必须真的返回命中（曾因 hit.kind 取错结构恒为空）。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    client.post(f"{BASE_URL}/agents/personal/memories", json={
        "title": "部署偏好",
        "content": "发布前先在 127.0.0.1 上跑 smoke:pages",
    }, headers=_headers(user))

    resp = client.get(f"{BASE_URL}/agents/personal/context?query=smoke",
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    hits = resp.get_json()["data"]["memory_hits"]
    assert hits, "recall should return at least one hit"
    hit = hits[0]
    assert hit["title"] == "部署偏好"
    assert "smoke:pages" in hit["snippet"]
    # 前端 ProfileCard/MessagesCard 依赖的字段必须在（kind/scope 都是标签）
    assert set(hit) >= {"kind", "title", "snippet", "scope"}


def test_context_bundle_includes_persona_memory_and_pending_counts(client, db_session, duo):
    alice, bob = duo["alice"], duo["bob"]
    _provision(client, alice)
    _provision(client, bob)
    client.put(f"{BASE_URL}/agents/personal",
               json={"persona": "先结论后细节"}, headers=_headers(alice))
    client.post(f"{BASE_URL}/agents/personal/memories",
                json={"title": "偏好", "content": "喜欢表格"}, headers=_headers(alice))
    client.post(f"{BASE_URL}/agents/personal/delegations",
                json={"task_id": duo["task"].id, "to_user_id": bob.id},
                headers=_headers(alice))

    resp = client.get(f"{BASE_URL}/agents/personal/context?query=偏好",
                      headers=_headers(alice))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["personal_agent"]["persona"] == "先结论后细节"
    assert len(data["memories"]) == 1
    assert data["pending_delegations"] == {"incoming": 0, "outgoing": 1}
    assert data["owner"]["id"] == alice.id


# ───────────────────────── 同侪发现 ─────────────────────────

def test_discover_personal_agents_same_org_only(client, db_session, duo):
    alice, bob = duo["alice"], duo["bob"]
    outsider = _make_user(db_session, "outsider")
    _make_org(db_session, outsider)
    _provision(client, alice)
    _provision(client, bob)
    _provision(client, outsider)

    resp = client.get(f"{BASE_URL}/agents/personal/discover", headers=_headers(alice))
    assert resp.status_code == 200
    items = resp.get_json()["data"]["items"]
    assert [item["user_id"] for item in items] == [bob.id]
    assert items[0]["owner"]["id"] == bob.id
    assert items[0]["agent"]["kind"] == "assistant"

    filtered = client.get(f"{BASE_URL}/agents/personal/discover?search=不存在",
                          headers=_headers(alice))
    assert filtered.get_json()["data"]["items"] == []

    by_owner = client.get(
        f"{BASE_URL}/agents/personal/discover?search={bob.username}",
        headers=_headers(alice))
    assert [item["user_id"] for item in by_owner.get_json()["data"]["items"]] == [bob.id]


# ───────────────────────── 跨用户私信 ─────────────────────────

def test_message_between_personal_agents(client, db_session, duo):
    from models import Notification
    alice, bob = duo["alice"], duo["bob"]
    _provision(client, alice)
    bob_profile = _provision(client, bob)

    resp = client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id,
        "content": "帮我看下部署脚本的权限问题",
        "task_id": duo["task"].id,
    }, headers=_headers(alice))
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["to_agent_id"] == bob_profile["agent_id"]

    notes = Notification.query.filter_by(
        user_id=bob.id, event_type="personal_agent.message").all()
    assert len(notes) == 1
    assert notes[0].payload["content"].startswith("帮我看下")
    assert notes[0].payload["task_id"] == duo["task"].id


def test_message_rejects_self_and_non_shared_workspace(client, db_session, duo):
    alice = duo["alice"]
    outsider = _make_user(db_session, "outsider")
    _make_org(db_session, outsider)
    _provision(client, alice)
    _provision(client, outsider)

    assert client.post(f"{BASE_URL}/agents/personal/message",
                       json={"to_user_id": alice.id, "content": "hi"},
                       headers=_headers(alice)).status_code == 400

    resp = client.post(f"{BASE_URL}/agents/personal/message",
                       json={"to_user_id": outsider.id, "content": "hi"},
                       headers=_headers(alice))
    assert resp.status_code == 403


def test_message_unknown_target_and_inaccessible_task(client, db_session, duo):
    alice = duo["alice"]
    stranger = _make_user(db_session, "stranger")
    _provision(client, alice)

    assert client.post(f"{BASE_URL}/agents/personal/message",
                       json={"to_user_id": stranger.id, "content": "x"},
                       headers=_headers(alice)).status_code == 404

    other_project = _make_project(db_session, stranger)
    foreign_task = _make_task(db_session, stranger, other_project)
    from models import PersonalAgentProfile
    # 让对方也在同组织，仅测试任务不可访问
    bob = duo["bob"]
    resp = client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id, "content": "x", "task_id": foreign_task.id,
    }, headers=_headers(alice))
    assert resp.status_code == 404
    assert PersonalAgentProfile.query.filter_by(user_id=bob.id).count() == 0


# ───────────────────────── 私信收件箱 ─────────────────────────

def test_message_persisted_to_inbox(client, db_session, duo):
    alice, bob, task = duo["alice"], duo["bob"], duo["task"]
    _provision(client, alice)
    _provision(client, bob)

    created = client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id, "content": "收件箱测试", "task_id": task.id,
    }, headers=_headers(alice))
    assert created.status_code == 200, created.get_json()
    message_id = created.get_json()["data"]["message_id"]

    incoming = client.get(f"{BASE_URL}/agents/personal/messages",
                          headers=_headers(bob)).get_json()["data"]
    assert incoming["pagination"]["total"] == 1
    assert incoming["unread_count"] == 1
    item = incoming["items"][0]
    assert item["id"] == message_id
    assert item["direction"] == "incoming"
    assert item["unread"] is True
    assert item["content"] == "收件箱测试"
    assert item["task"]["id"] == task.id

    outgoing = client.get(
        f"{BASE_URL}/agents/personal/messages?direction=outgoing",
        headers=_headers(alice)).get_json()["data"]
    assert [m["id"] for m in outgoing["items"]] == [message_id]
    assert outgoing["items"][0]["direction"] == "outgoing"

    # 发送方收件箱为空
    assert client.get(f"{BASE_URL}/agents/personal/messages",
                      headers=_headers(alice)).get_json()["data"]["items"] == []

    # 按对端过滤
    by_peer = client.get(
        f"{BASE_URL}/agents/personal/messages?peer_user_id={alice.id}",
        headers=_headers(bob)).get_json()["data"]
    assert [m["id"] for m in by_peer["items"]] == [message_id]


def test_message_read_single_and_batch(client, db_session, duo):
    alice, bob = duo["alice"], duo["bob"]
    _provision(client, alice)
    _provision(client, bob)

    first = client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id, "content": "第一条",
    }, headers=_headers(alice)).get_json()["data"]["message_id"]
    second = client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id, "content": "第二条",
    }, headers=_headers(alice)).get_json()["data"]["message_id"]

    # 非收件人不能标记
    assert client.post(
        f"{BASE_URL}/agents/personal/messages/{first}/read",
        headers=_headers(alice)).status_code == 404

    read = client.post(f"{BASE_URL}/agents/personal/messages/{first}/read",
                       headers=_headers(bob))
    assert read.status_code == 200, read.get_json()
    assert read.get_json()["data"]["unread"] is False

    unread = client.get(
        f"{BASE_URL}/agents/personal/messages?unread_only=true",
        headers=_headers(bob)).get_json()["data"]
    assert [m["id"] for m in unread["items"]] == [second]

    batch = client.post(f"{BASE_URL}/agents/personal/messages/read",
                        json={"message_ids": [second]}, headers=_headers(bob))
    assert batch.status_code == 200, batch.get_json()
    assert batch.get_json()["data"] == {"updated": 1, "unread_count": 0}

    # 再来一条，按对端批量已读
    third = client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id, "content": "第三条",
    }, headers=_headers(alice)).get_json()["data"]["message_id"]
    peer_read = client.post(f"{BASE_URL}/agents/personal/messages/read",
                            json={"peer_user_id": alice.id}, headers=_headers(bob))
    assert peer_read.status_code == 200
    assert peer_read.get_json()["data"]["updated"] == 1

    all_read = client.post(f"{BASE_URL}/agents/personal/messages/read",
                           json={"all": True}, headers=_headers(bob))
    assert all_read.status_code == 200
    assert all_read.get_json()["data"]["unread_count"] == 0
    assert client.get(
        f"{BASE_URL}/agents/personal/messages?unread_only=1",
        headers=_headers(bob)).get_json()["data"]["items"] == []
    # 已读不改变消息本身
    assert client.get(f"{BASE_URL}/agents/personal/messages",
                      headers=_headers(bob)).get_json()["data"]["pagination"]["total"] == 3
    assert third


def test_messages_validation_and_context_unread_count(client, db_session, duo):
    alice, bob = duo["alice"], duo["bob"]
    _provision(client, alice)
    _provision(client, bob)
    client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id, "content": "待读",
    }, headers=_headers(alice))

    ctx = client.get(f"{BASE_URL}/agents/personal/context",
                     headers=_headers(bob)).get_json()["data"]
    assert ctx["unread_messages"] == 1

    assert client.get(f"{BASE_URL}/agents/personal/messages?direction=bogus",
                      headers=_headers(bob)).status_code == 400
    assert client.post(f"{BASE_URL}/agents/personal/messages/read",
                       json={"unknown": 1}, headers=_headers(bob)).status_code == 400
    assert client.post(f"{BASE_URL}/agents/personal/messages/read",
                       json={}, headers=_headers(bob)).status_code == 400
    assert client.post(f"{BASE_URL}/agents/personal/messages/read",
                       headers=_headers(bob)).status_code == 400


# ───────────────────────── 运行时收件箱 ─────────────────────────

def test_runtime_inbox_bundles_messages_delegations_and_assignments(client, db_session, duo):
    alice, bob, task = duo["alice"], duo["bob"], duo["task"]
    _provision(client, alice)
    bob_profile = _provision(client, bob)

    message_id = client.post(f"{BASE_URL}/agents/personal/message", json={
        "to_user_id": bob.id, "content": "请处理", "task_id": task.id,
    }, headers=_headers(alice)).get_json()["data"]["message_id"]
    delegation_id = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task.id, "to_user_id": bob.id,
    }, headers=_headers(alice)).get_json()["data"]["id"]

    inbox = client.get(f"{BASE_URL}/agents/personal/inbox",
                       headers=_headers(bob))
    assert inbox.status_code == 200, inbox.get_json()
    data = inbox.get_json()["data"]
    assert data["counts"] == {
        "messages": 1, "pending_delegations": 1, "active_assignments": 0,
    }
    assert data["unread_count"] == 1
    assert [m["id"] for m in data["messages"]] == [message_id]
    assert [d["id"] for d in data["pending_delegations"]] == [delegation_id]
    assert data["cursor"]["message_id"] == message_id
    assert data["cursor"]["delegation_id"] == delegation_id
    assert data["personal_agent"]["agent_id"] == bob_profile["agent_id"]

    # 已读后不再出现在 inbox
    client.post(f"{BASE_URL}/agents/personal/messages/{message_id}/read",
                headers=_headers(bob))
    after = client.get(f"{BASE_URL}/agents/personal/inbox",
                       headers=_headers(bob)).get_json()["data"]
    assert after["messages"] == []
    assert after["unread_count"] == 0
    assert after["counts"]["pending_delegations"] == 1

    # 发送方自己的 inbox 不含这条消息
    own = client.get(f"{BASE_URL}/agents/personal/inbox",
                     headers=_headers(alice)).get_json()["data"]
    assert own["messages"] == []
    assert own["counts"]["pending_delegations"] == 0

    # 接受委托后，活跃分配出现在运行时收件箱
    accepted = client.post(
        f"{BASE_URL}/agents/personal/delegations/{delegation_id}/accept",
        headers=_headers(bob)).get_json()["data"]
    after_accept = client.get(f"{BASE_URL}/agents/personal/inbox",
                              headers=_headers(bob)).get_json()["data"]
    assert after_accept["counts"]["pending_delegations"] == 0
    assert after_accept["counts"]["active_assignments"] == 1
    assert [a["id"] for a in after_accept["active_assignments"]] == [accepted["assignment_id"]]
    assert after_accept["cursor"]["assignment_id"] == accepted["assignment_id"]


# ───────────────────────── 任务委托 ─────────────────────────

def test_delegation_accept_creates_assignment_and_cross_project_grant(client, db_session, duo):
    from models import (AgentRun, CrossProjectAgent, PersonalAgentDelegation,
                        TaskAssignment, TaskAssignmentState)
    alice, bob, task = duo["alice"], duo["bob"], duo["task"]
    _provision(client, alice)
    bob_profile = _provision(client, bob)

    created = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task.id, "to_user_id": bob.id, "note": "这部分你更熟",
    }, headers=_headers(alice))
    assert created.status_code == 201, created.get_json()
    delegation = created.get_json()["data"]
    assert delegation["status"] == "pending"

    # 同任务重复委托 → 幂等返回同一条
    again = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task.id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert again.status_code == 200
    assert again.get_json()["data"]["id"] == delegation["id"]

    incoming = client.get(f"{BASE_URL}/agents/personal/delegations?direction=incoming",
                          headers=_headers(bob))
    assert [item["id"] for item in incoming.get_json()["data"]["items"]] == [delegation["id"]]

    accepted = client.post(
        f"{BASE_URL}/agents/personal/delegations/{delegation['id']}/accept",
        json={"note": "接了"}, headers=_headers(bob))
    assert accepted.status_code == 200, accepted.get_json()
    data = accepted.get_json()["data"]
    assert data["status"] == "accepted"
    assert data["assignment_id"]

    assignment = db_session.get(TaskAssignment, data["assignment_id"])
    assert assignment.agent_id == bob_profile["agent_id"]
    assert assignment.state == TaskAssignmentState.CLAIMED
    assert AgentRun.query.filter_by(assignment_id=assignment.id).count() == 1

    grant = CrossProjectAgent.query.filter_by(
        agent_id=bob_profile["agent_id"], project_id=duo["project"].id,
        is_active=True).first()
    assert grant is not None and grant.authorized_by == bob.id

    assert db_session.get(PersonalAgentDelegation, delegation["id"]).decided_at is not None


def test_delegation_permissions_and_decline_cancel(client, db_session, duo):
    from models import PersonalAgentDelegation, DelegationStatus
    alice, bob, task = duo["alice"], duo["bob"], duo["task"]
    _provision(client, alice)
    _provision(client, bob)

    created = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task.id, "to_user_id": bob.id,
    }, headers=_headers(alice)).get_json()["data"]

    # 发起方不能替对方接受
    assert client.post(
        f"{BASE_URL}/agents/personal/delegations/{created['id']}/accept",
        headers=_headers(alice)).status_code == 403

    declined = client.post(
        f"{BASE_URL}/agents/personal/delegations/{created['id']}/decline",
        json={"note": "排期满了"}, headers=_headers(bob))
    assert declined.status_code == 200
    assert declined.get_json()["data"]["status"] == DelegationStatus.DECLINED
    row = db_session.get(PersonalAgentDelegation, created["id"])
    assert row.status == DelegationStatus.DECLINED

    # 已决委托不能再次接受
    assert client.post(
        f"{BASE_URL}/agents/personal/delegations/{created['id']}/accept",
        headers=_headers(bob)).status_code == 400

    # 发起方取消 pending
    second = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task.id, "to_user_id": bob.id,
    }, headers=_headers(alice)).get_json()["data"]
    cancelled = client.post(
        f"{BASE_URL}/agents/personal/delegations/{second['id']}/cancel",
        headers=_headers(alice))
    assert cancelled.status_code == 200
    assert cancelled.get_json()["data"]["status"] == DelegationStatus.CANCELLED

    # 受托方不能取消发起方的委托
    third = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task.id, "to_user_id": bob.id,
    }, headers=_headers(alice)).get_json()["data"]
    assert client.post(
        f"{BASE_URL}/agents/personal/delegations/{third['id']}/cancel",
        headers=_headers(bob)).status_code == 403

    # 空 JSON 体接受（无备注）也必须可用
    empty_body = client.post(
        f"{BASE_URL}/agents/personal/delegations/{third['id']}/accept",
        json={}, headers=_headers(bob))
    assert empty_body.status_code == 200, empty_body.get_json()
    assert empty_body.get_json()["data"]["status"] == "accepted"


def test_delegation_auto_accept_policy(client, db_session, duo):
    from models import AgentRun, Notification, TaskAssignment
    alice, bob, task = duo["alice"], duo["bob"], duo["task"]
    _provision(client, alice)
    bob_profile = _provision(client, bob)
    client.put(f"{BASE_URL}/agents/personal",
               json={"auto_accept_delegations": True}, headers=_headers(bob))

    created = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task.id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert created.status_code == 201, created.get_json()
    data = created.get_json()["data"]
    assert data["status"] == "accepted"
    assert data["assignment_id"]

    assignment = db_session.get(TaskAssignment, data["assignment_id"])
    assert assignment.agent_id == bob_profile["agent_id"]
    assert AgentRun.query.filter_by(assignment_id=assignment.id).count() == 1

    # 自动接受时不产生“待处理”通知，只通知发起方已接受
    assert Notification.query.filter_by(
        user_id=bob.id, event_type="personal_agent.delegation_requested").count() == 0
    assert Notification.query.filter_by(
        user_id=alice.id, event_type="personal_agent.delegation_accepted").count() == 1


def test_delegation_policy_enforced(client, db_session, duo):
    alice, bob = duo["alice"], duo["bob"]
    _provision(client, alice)
    _provision(client, bob)

    def set_policy(policy):
        return client.put(f"{BASE_URL}/agents/personal",
                          json={"delegation_policy": policy},
                          headers=_headers(bob))

    # 黑名单来源 → 403
    assert set_policy({"blocked_user_ids": [alice.id]}).status_code == 200
    blocked = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": duo["task"].id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert blocked.status_code == 403, blocked.get_json()

    # 白名单只允许 alice → 放行
    assert set_policy({"allowed_user_ids": [alice.id]}).status_code == 200
    allowed = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": duo["task"].id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert allowed.status_code == 201, allowed.get_json()

    # 白名单不含 alice → 403（换一个任务避免命中 pending 幂等）
    task2 = _make_task(db_session, alice, duo["project"])
    assert set_policy({"allowed_user_ids": [bob.id]}).status_code == 200
    denied = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task2.id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert denied.status_code == 403

    # 工作区限制：来源工作区不在白名单 → 403
    assert set_policy({"allowed_workspace_ids": [999_999]}).status_code == 200
    wrong_workspace = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task2.id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert wrong_workspace.status_code == 403


def test_delegation_policy_limits_and_note(client, db_session, duo):
    alice, bob = duo["alice"], duo["bob"]
    _provision(client, alice)
    _provision(client, bob)

    def set_policy(policy):
        return client.put(f"{BASE_URL}/agents/personal",
                          json={"delegation_policy": policy},
                          headers=_headers(bob))

    task2 = _make_task(db_session, alice, duo["project"])
    task3 = _make_task(db_session, alice, duo["project"])

    # 备注必填
    assert set_policy({"require_note": True}).status_code == 200
    missing_note = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task2.id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert missing_note.status_code == 400
    assert "note" in missing_note.get_json()["message"]
    with_note = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task2.id, "to_user_id": bob.id, "note": "请接手",
    }, headers=_headers(alice))
    assert with_note.status_code == 201, with_note.get_json()

    # 待处理上限（已有 1 条 pending）
    assert set_policy({"max_pending_delegations": 1}).status_code == 200
    over_limit = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task3.id, "to_user_id": bob.id, "note": "x",
    }, headers=_headers(alice))
    assert over_limit.status_code == 400
    assert "max_pending_delegations" in over_limit.get_json()["message"]

    # 活跃分配上限为 0 → 直接拒绝
    assert set_policy({"max_active_assignments": 0}).status_code == 200
    no_capacity = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": task3.id, "to_user_id": bob.id, "note": "x",
    }, headers=_headers(alice))
    assert no_capacity.status_code == 400
    assert "max_active_assignments" in no_capacity.get_json()["message"]


def test_delegation_policy_validation(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    for bad in (
        {"allowed_user_ids": "alice"},
        {"allowed_user_ids": [True]},
        {"max_pending_delegations": -1},
        {"max_pending_delegations": True},
        {"require_note": "yes"},
        [],
    ):
        resp = client.put(f"{BASE_URL}/agents/personal",
                          json={"delegation_policy": bad}, headers=_headers(user))
        assert resp.status_code == 400, (bad, resp.get_json())


def test_delegation_requires_accessible_task(client, db_session, duo):
    alice, bob = duo["alice"], duo["bob"]
    outsider = _make_user(db_session, "outsider")
    _make_org(db_session, outsider)
    _provision(client, alice)
    _provision(client, bob)
    foreign_task = _make_task(db_session, outsider, _make_project(db_session, outsider))

    resp = client.post(f"{BASE_URL}/agents/personal/delegations", json={
        "task_id": foreign_task.id, "to_user_id": bob.id,
    }, headers=_headers(alice))
    assert resp.status_code == 404
