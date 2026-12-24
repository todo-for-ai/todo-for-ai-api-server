"""个人记忆人工编辑（PATCH /agents/personal/memories/:id）测试。

覆盖三件事：
1. 只改传进来的字段（标题/正文/kind/置信度），其余保持原样，重新可用；
2. 编辑后置 ``human_edited=1``、去重键随新内容重算（同内容再记一次不新建行）；
3. 越权与非法输入：别人的记忆、跨组织、已遗忘 → 404；未知字段、空字段、
   越界置信度、无字段 → 400 且不落库。

约定：自建 User/Organization/Project，不复用会级联删除的 factory。
"""

import hashlib
import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="mem"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io")
    db_session.add(user)
    db_session.commit()
    return user


def _make_org(db_session, owner):
    from models import Organization, OrganizationMember, OrganizationMemberStatus
    org = Organization(owner_id=owner.id, name=f"org_{uuid.uuid4().hex[:6]}",
                       slug=f"org-{uuid.uuid4().hex[:10]}")
    db_session.add(org)
    db_session.commit()
    db_session.add(OrganizationMember(
        organization_id=org.id, user_id=owner.id,
        status=OrganizationMemberStatus.ACTIVE))
    db_session.commit()
    return org


def _provision(client, user):
    resp = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


def _remember(client, user, title="报告偏好", content="周报先给结论，再给风险。"):
    resp = client.post(f"{BASE_URL}/agents/personal/memories", json={
        "title": title, "content": content, "kind": "preference",
    }, headers=_headers(user))
    assert resp.status_code in (200, 201), resp.get_json()
    return resp.get_json()["data"]["memory"]


def _dedupe(title, content):
    normalized = ' '.join(f'{title}\n{content}'.split()).strip().lower()
    return hashlib.sha1(normalized.encode('utf-8')).hexdigest()


def _row(memory_id):
    from models import AgentMemory
    return AgentMemory.query.filter_by(id=memory_id).first()


# ── #1 能改标题/正文，其他字段保持原样 ──────────────────────────────

def test_patch_updates_title_and_content_only(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    memory = _remember(client, user)

    resp = client.patch(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                        json={"title": "周报偏好", "content": "先给结论，再给风险，最后给下一步。"},
                        headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]["memory"]
    assert data["id"] == memory["id"]
    assert data["title"] == "周报偏好"
    assert data["content"] == "先给结论，再给风险，最后给下一步。"
    # 未传的字段保持原样
    assert data["kind"] == "preference"
    assert data["confidence"] == memory["confidence"]

    # 列表里读到的是改后的版本
    listed = client.get(f"{BASE_URL}/agents/personal/memories",
                        headers=_headers(user)).get_json()["data"]["items"]
    assert [m["title"] for m in listed if m["id"] == memory["id"]] == ["周报偏好"]


def test_patch_kind_and_confidence_are_normalized(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    memory = _remember(client, user)

    resp = client.patch(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                        json={"kind": "  workflow  ", "confidence": 95},
                        headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]["memory"]
    assert data["kind"] == "workflow"
    assert data["confidence"] == 95
    assert data["title"] == memory["title"]      # 没传就不动


# ── #2 human_edited 与去重键 ────────────────────────────────────────

def test_patch_marks_human_edited_and_rehashes_dedupe(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    memory = _remember(client, user)
    row = _row(memory["id"])
    assert row.human_edited == 1          # 手工创建本身就标了
    old_key = row.dedupe_key

    # 用 agent 写的一条（human_edited=0）来验证「编辑后置 1」
    from models import AgentMemory, MemoryScopeType
    from services.memory.scopes import MemoryScopeRef
    from services.memory import store as memory_store
    profile_org_id = row.organization_id
    agent_memory = memory_store.remember(
        MemoryScopeRef(MemoryScopeType.USER, user.id, profile_org_id),
        'preference', '构建偏好', '默认 linux/amd64',
        source_type='loop_done', confidence=70, human_edited=False,
    )['memory']
    assert agent_memory.human_edited == 0
    assert agent_memory.dedupe_key == _dedupe('构建偏好', '默认 linux/amd64')

    # 先把「默认 linux/amd64」正文改成另一段（不同键），再改成目标正文，
    # 避免与同一组织里已有的同文本记忆撞唯一键（去重键本来就是全局同域唯一）
    resp = client.patch(
        f"{BASE_URL}/agents/personal/memories/{agent_memory.id}",
        json={"content": "Apple Silicon 需要 --platform=linux/amd64"},
        headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    refetched = _row(agent_memory.id)
    target = 'Apple Silicon 必须加 --platform linux/amd64'
    assert refetched.dedupe_key == _dedupe('构建偏好',
                                           'Apple Silicon 需要 --platform=linux/amd64')

    resp = client.patch(
        f"{BASE_URL}/agents/personal/memories/{agent_memory.id}",
        json={"content": target},
        headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]["memory"]
    assert data["human_edited"] is True
    refetched = _row(agent_memory.id)
    assert refetched.human_edited == 1
    # 标题没变、正文变了 → 去重键按新内容重算
    assert refetched.dedupe_key == _dedupe('构建偏好', target)
    assert refetched.dedupe_key != old_key

    # 改后的内容再「记一次」命中同一条（不会新建行，也不再撞旧键）
    again = client.post(f"{BASE_URL}/agents/personal/memories", json={
        "title": "构建偏好",
        "content": "Apple Silicon 必须加 --platform linux/amd64",
        "kind": "preference",
    }, headers=_headers(user))
    assert again.status_code == 200, again.get_json()
    assert again.get_json()["data"]["created"] is False
    assert again.get_json()["data"]["memory"]["id"] == agent_memory.id


def test_patch_without_fields_is_rejected(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    memory = _remember(client, user)

    resp = client.patch(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                        json={}, headers=_headers(user))
    assert resp.status_code == 400
    payload = resp.get_json()
    assert (payload.get('error_details') or {}).get('code') == 'MEMORY_NO_FIELDS', payload
    # 文本没被改动
    listed = client.get(f"{BASE_URL}/agents/personal/memories",
                        headers=_headers(user)).get_json()["data"]["items"]
    assert [m["title"] for m in listed if m["id"] == memory["id"]] == [memory["title"]]


# ── #3 越权与非法输入 ──────────────────────────────────────────────

def test_patch_other_users_memory_is_404(client, db_session):
    from models import OrganizationMember, OrganizationMemberStatus
    alice = _make_user(db_session, "alice")
    bob = _make_user(db_session, "bob")
    org = _make_org(db_session, alice)
    db_session.add(OrganizationMember(organization_id=org.id, user_id=bob.id,
                                      status=OrganizationMemberStatus.ACTIVE))
    db_session.commit()
    _provision(client, alice)
    _provision(client, bob)

    alice_memory = _remember(client, alice, "alice 的偏好", "只有 alice 能改")

    # bob 改 alice 的记忆：bob 意料之外地拿到了同一组织，但作用域是 alice
    # 的 user scope → 仍然 404（不泄漏存在性）
    resp = client.patch(
        f"{BASE_URL}/agents/personal/memories/{alice_memory['id']}",
        json={"content": "bob 想改"}, headers=_headers(bob))
    assert resp.status_code == 404, resp.get_json()
    assert _row(alice_memory["id"]).content == "只有 alice 能改"


def test_patch_forgotten_memory_is_404(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    memory = _remember(client, user)

    deleted = client.delete(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                            headers=_headers(user))
    assert deleted.status_code == 200

    resp = client.patch(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                        json={"content": "还能改吗"}, headers=_headers(user))
    assert resp.status_code == 404, resp.get_json()


def test_patch_unknown_memory_is_404(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    resp = client.patch(f"{BASE_URL}/agents/personal/memories/9999999",
                        json={"content": "x"}, headers=_headers(user))
    assert resp.status_code == 404, resp.get_json()


@pytest.mark.parametrize('body,code', [
    ({"title": "   "}, 'MEMORY_FIELD_EMPTY'),
    ({"content": ""}, 'MEMORY_FIELD_EMPTY'),
    ({"kind": "  "}, 'MEMORY_FIELD_EMPTY'),
    ({"confidence": "abc"}, 'MEMORY_CONFIDENCE_INVALID'),
    ({"confidence": True}, 'MEMORY_CONFIDENCE_INVALID'),
    ({"confidence": 120}, 'MEMORY_CONFIDENCE_INVALID'),
    ({"content": "x", "human_edited": True}, None),   # 未知字段
    ({"content": "x", "owner": 1}, None),
])
def test_patch_rejects_bad_input_without_touching_memory(client, db_session, body, code):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    memory = _remember(client, user)

    resp = client.patch(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                        json=body, headers=_headers(user))
    assert resp.status_code == 400, resp.get_json()
    if code:
        # 信封是扁平的：{code: <http>, error_details: {code: <业务码>}, message}
        payload = resp.get_json()
        details = payload.get('error_details') or {}
        assert (details.get('code') or payload.get('error_code')) == code, payload
    # 一条都没落库：正文与标记保持原样
    row = _row(memory["id"])
    assert row.content == memory["content"]
    assert row.title == memory["title"]
    assert row.confidence == memory["confidence"]


def test_patch_requires_auth(client, db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    memory = _remember(client, user)

    resp = client.patch(f"{BASE_URL}/agents/personal/memories/{memory['id']}",
                        json={"title": "x"})
    assert resp.status_code in (401, 403)
