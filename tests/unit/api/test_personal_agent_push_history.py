"""主动推送可观测（T4）：推送历史端点 + 已读水位 + 设置归一化边界。

背景：调度线程早就在推 digest/提醒，但网页只能看到「有没有开」，看不到
「推过什么、我读了没」。本文件覆盖：

1. ``GET /agents/personal/push/history`` 只返回本人的推送，他人的一条都看不到；
2. 历史条目带 kind（digest/reminder）、时间、摘要、已读，置读后翻成已读；
3. ``limit`` 收敛到 1..100，别人的会话置读返回 404；
4. 设置归一化边界：0 / 负数 / 1441 一律 400，1 与 1440 收下。

约定：不联网；模型用脚本替身；推送直接调用 ``run_once`` / ``fire_due_reminders``
真实落库，不手搓消息（保证测的是调度器实际写出来的 payload 形状）。
"""

import uuid
from datetime import datetime, timedelta

import pytest

BASE_URL = "/todo-for-ai/api/v1"


# ── 装配 ─────────────────────────────────────────────────────────

def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa_hist"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io", name="推送用户")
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


def _unread_message(db_session, user, agent_id, text):
    from models import PersonalAgentMessage
    row = PersonalAgentMessage(
        from_user_id=user.id, from_agent_id=agent_id,
        to_user_id=user.id, to_agent_id=agent_id, content=text)
    db_session.add(row)
    db_session.commit()
    return row


def _profile_row(db_session, user):
    from models import PersonalAgentProfile
    return PersonalAgentProfile.query.filter_by(user_id=user.id).one()


class ScriptedLLM:
    def __init__(self):
        self.requests = []

    def complete(self, request):
        from personal_agent.contracts_chat import LLMResult
        self.requests.append(request)
        return LLMResult(text="今天有 1 条未读私信，建议先回复。", model="scripted")

    def _install(self, monkeypatch):
        from api import personal_agent_chat_host as host
        monkeypatch.setattr(host.PlatformLLMPort, "complete",
                            lambda _self, request: self.complete(request))
        return self


@pytest.fixture
def digest_module(monkeypatch):
    from api import personal_agent_digest as digest
    monkeypatch.setattr(digest, '_state', {
        'started': False, 'thread': None, 'stop': None,
        'last_push_at': {}, 'last_check_at': {},
    })
    monkeypatch.delenv('PERSONAL_AGENT_DIGEST_ENABLED', raising=False)
    monkeypatch.delenv('PERSONAL_AGENT_DIGEST_INTERVAL', raising=False)
    yield digest


def _push_a_digest(client, db_session, digest_module, monkeypatch, text='有一条新私信'):
    """给用户推一条真实 digest（走 run_once，落库时带 digest_signature）。"""
    ScriptedLLM()._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    _unread_message(db_session, user, profile['agent_id'], text)
    assert digest_module.run_once(respect_interval=False,
                                  only_user_ids=[user.id]) == 1
    return user, profile


# ── #1 历史端点按用户隔离 ──────────────────────────────────────────

def test_history_only_returns_own_pushes(client, db_session, digest_module,
                                         monkeypatch):
    """两个用户各推一条：各自的历史里只有自己那条。"""
    owner_a, profile_a = _push_a_digest(client, db_session, digest_module,
                                        monkeypatch, text='A 的私信')
    owner_b, profile_b = _push_a_digest(client, db_session, digest_module,
                                        monkeypatch, text='B 的私信')

    resp_a = client.get(f"{BASE_URL}/agents/personal/push/history",
                        headers=_headers(owner_a))
    assert resp_a.status_code == 200, resp_a.get_json()
    data_a = resp_a.get_json()['data']
    assert len(data_a['items']) == 1
    assert data_a['items'][0]['summary']

    resp_b = client.get(f"{BASE_URL}/agents/personal/push/history",
                        headers=_headers(owner_b))
    data_b = resp_b.get_json()['data']
    assert len(data_b['items']) == 1
    # id 不同 = 两条物理消息，没有把别人的条目混进来
    assert data_a['items'][0]['id'] != data_b['items'][0]['id']
    assert data_a['items'][0]['conversation_id'] != data_b['items'][0]['conversation_id']


def test_history_new_user_is_empty(client, db_session, digest_module):
    """没推送过的用户拿到空列表，不是 500。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = client.get(f"{BASE_URL}/agents/personal/push/history",
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assert data['items'] == []
    assert data['unread'] == 0
    assert data['push']['enabled'] is True


# ── #2 kind / 时间 / 摘要 / 已读，置读后翻面 ────────────────────────

def test_history_reports_kind_time_summary_and_read_state(client, db_session,
                                                          digest_module,
                                                          monkeypatch):
    ScriptedLLM()._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)

    # digest：手动触发一次（带 digest_signature）
    _unread_message(db_session, user, profile['agent_id'], '待回复的私信')
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "提醒", "kind": "digest"},
                       headers=_headers(user)).get_json()['data']

    # 到点提醒：直接建一条到期 reminder，再让调度推
    from models import PersonalAgentReminder
    reminder = PersonalAgentReminder(
        user_id=user.id, agent_id=profile['agent_id'],
        conversation_id=conv['id'], content='回评审意见',
        fire_at=datetime.utcnow() - timedelta(minutes=1), status='pending')
    db_session.add(reminder)
    db_session.commit()
    assert digest_module.fire_due_reminders() == 1
    assert digest_module.run_once(respect_interval=False,
                                  only_user_ids=[user.id]) == 1

    resp = client.get(f"{BASE_URL}/agents/personal/push/history",
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    kinds = sorted(item['kind'] for item in data['items'])
    assert kinds == ['digest', 'reminder']
    for item in data['items']:
        assert item['created_at'].endswith('Z')     # 前端按当地时区还原
        assert item['summary']
        assert item['read'] is False                # 还没打开过
    assert data['unread'] == 2

    # 置读：打开会话 → 水位推到最新 → 两条翻成已读
    resp = client.post(
        f"{BASE_URL}/agents/personal/conversations/{conv['id']}/read",
        json={}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['data']['unread'] == 0

    data = client.get(f"{BASE_URL}/agents/personal/push/history",
                      headers=_headers(user)).get_json()['data']
    assert all(item['read'] for item in data['items'])
    assert data['unread'] == 0


def test_history_ignores_ordinary_chat_messages(client, db_session,
                                                digest_module, monkeypatch):
    """普通对话的助手回复不该出现在「推送历史」里（没有 digest/提醒标记）。"""
    ScriptedLLM()._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "闲聊"}, headers=_headers(user)
                       ).get_json()['data']
    client.post(f"{BASE_URL}/agents/personal/chat",
                json={"text": "今天天气不错", "conversation_id": conv['id']},
                headers=_headers(user))
    data = client.get(f"{BASE_URL}/agents/personal/push/history",
                      headers=_headers(user)).get_json()['data']
    assert data['items'] == []


def test_conversation_list_carries_unread_badge(client, db_session,
                                                digest_module, monkeypatch):
    """会话列表给 digest 会话带上未读数；置读后归零。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "提醒", "kind": "digest"},
                       headers=_headers(user)).get_json()['data']
    from personal_agent.platform import chat_service as chat
    _, prof = _profile_pair(db_session, user)
    conv_row = chat.get_conversation(conv['id'])
    chat._append_message(prof, conv_row, role='assistant',
                         content='⏰ 提醒：回评审意见', status='done',
                         metadata={'reminder_fired': True})

    items = client.get(f"{BASE_URL}/agents/personal/conversations",
                       headers=_headers(user)).get_json()['data']['items']
    by_id = {item['id']: item for item in items}
    assert by_id[conv['id']]['unread'] == 1

    client.post(f"{BASE_URL}/agents/personal/conversations/{conv['id']}/read",
                json={}, headers=_headers(user))
    items = client.get(f"{BASE_URL}/agents/personal/conversations",
                       headers=_headers(user)).get_json()['data']['items']
    by_id = {item['id']: item for item in items}
    assert by_id[conv['id']]['unread'] == 0


def _profile_pair(db_session, user):
    from api import personal_agent_host as pa_host
    from personal_agent.contracts import CallerContext
    owner, profile = pa_host.get_service()._owner_profile(
        CallerContext(user_id=user.id, kind='user'), provision=True)
    return owner, profile


def test_read_ignores_message_from_another_conversation(client, db_session,
                                                       digest_module,
                                                       monkeypatch):
    """置读只认本会话里真实存在的消息 id。

    传一个更大会话的消息 id（甚至不存在的 id）若不校验，水位会越过尚未产生的
    消息，之后真到的推送就永远算「已读」——用户再也看不到角标。
    """
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    from personal_agent.platform import chat_service as chat
    _, prof = _profile_pair(db_session, user)
    conv_a = client.post(f"{BASE_URL}/agents/personal/conversations",
                         json={"title": "A", "kind": "digest"},
                         headers=_headers(user)).get_json()['data']
    conv_b = client.post(f"{BASE_URL}/agents/personal/conversations",
                         json={"title": "B", "kind": "digest"},
                         headers=_headers(user)).get_json()['data']
    chat._append_message(prof, chat.get_conversation(conv_a['id']), role='assistant',
                         content='A 的提醒', status='done',
                         metadata={'reminder_fired': True})
    # B 里塞一条更大的 id（B 后建，消息 id 必然大于 A）
    chat._append_message(prof, chat.get_conversation(conv_b['id']), role='assistant',
                         content='B 的提醒', status='done',
                         metadata={'reminder_fired': True})
    from models import PersonalAgentChatMessage
    msg_b = (PersonalAgentChatMessage.query
             .filter_by(conversation_id=conv_b['id'], role='assistant')
             .order_by(PersonalAgentChatMessage.id.desc()).first())

    resp = client.post(
        f"{BASE_URL}/agents/personal/conversations/{conv_a['id']}/read",
        json={"message_id": int(msg_b.id)}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    # 越界 id 不被采纳 → 水位最多推到 A 自己最新一条，A 的 1 条算已读
    assert data['unread'] == 0
    a_row = chat.get_conversation(conv_a['id'])
    assert int(a_row.last_read_message_id or 0) < int(msg_b.id)

    # 之后往 A 再推一条：新消息必须仍算未读（水位没被顶到未来）
    chat._append_message(prof, chat.get_conversation(conv_a['id']), role='assistant',
                         content='A 的第二条提醒', status='done',
                         metadata={'reminder_fired': True})
    items = client.get(f"{BASE_URL}/agents/personal/conversations",
                       headers=_headers(user)).get_json()['data']['items']
    by_id = {item['id']: item for item in items}
    assert by_id[conv_a['id']]['unread'] == 1


def test_own_user_messages_never_count_as_unread(client, db_session,
                                                 digest_module, monkeypatch):
    """用户自己发的话不算「助手推给我还没看」——角标只数 assistant。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "闲聊"}, headers=_headers(user)
                       ).get_json()['data']
    from personal_agent.platform import chat_service as chat
    _, prof = _profile_pair(db_session, user)
    chat._append_message(prof, chat.get_conversation(conv['id']),
                         role='user', content='我自己说的', status='done')
    items = client.get(f"{BASE_URL}/agents/personal/conversations",
                       headers=_headers(user)).get_json()['data']['items']
    by_id = {item['id']: item for item in items}
    assert by_id[conv['id']]['unread'] == 0


# ── #3 limit 收敛与跨用户置读 404 ─────────────────────────────────

def test_history_limit_is_clamped(client, db_session, digest_module,
                                 monkeypatch):
    """limit 超界收敛到 1..100；非法值回落到 20，不报 500。"""
    ScriptedLLM()._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    # 造 3 条真实 digest：每次换一条未读私信让签名变化
    for i in range(3):
        _unread_message(db_session, user, profile['agent_id'], f'第 {i} 条')
        digest_module._state['last_check_at'] = {}
        digest_module.run_once(respect_interval=False, only_user_ids=[user.id])

    data = client.get(f"{BASE_URL}/agents/personal/push/history?limit=2",
                      headers=_headers(user)).get_json()['data']
    assert len(data['items']) == 2
    # 最新在前
    assert data['items'][0]['id'] > data['items'][1]['id']

    resp = client.get(f"{BASE_URL}/agents/personal/push/history?limit=0",
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    assert len(resp.get_json()['data']['items']) <= 1   # 收敛到 1
    resp = client.get(f"{BASE_URL}/agents/personal/push/history?limit=9999",
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    assert len(resp.get_json()['data']['items']) == 3

    resp = client.get(f"{BASE_URL}/agents/personal/push/history?limit=abc",
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    assert len(resp.get_json()['data']['items']) == 3   # 回落到 20


def test_foreign_conversation_read_returns_404(client, db_session, digest_module,
                                               monkeypatch):
    """别人的会话置读一律 404，不泄露存在性。"""
    owner_a, _ = _push_a_digest(client, db_session, digest_module, monkeypatch)
    owner_b = _make_user(db_session)
    _make_org(db_session, owner_b)
    _provision(client, owner_b)
    from models import PersonalAgentConversation
    conv_a = (PersonalAgentConversation.query
              .filter_by(user_id=owner_a.id).first())
    resp = client.post(
        f"{BASE_URL}/agents/personal/conversations/{conv_a.id}/read",
        json={}, headers=_headers(owner_b))
    assert resp.status_code == 404, resp.get_json()


# ── #4 设置归一化边界：0 / 负数 / 超大 ─────────────────────────────

@pytest.mark.parametrize('value', [0, -5, -0.5, 1441, 100000])
def test_put_interval_out_of_range_is_rejected(client, db_session,
                                               digest_module, value):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = client.put(f"{BASE_URL}/agents/personal",
                      json={'settings': {'push': {'interval_minutes': value}}},
                      headers=_headers(user))
    assert resp.status_code == 400, resp.get_json()
    assert 'between 1 and 1440' in resp.get_json()['message']
    assert _profile_row(db_session, user).settings in (None, {})


@pytest.mark.parametrize('value', [1, 1440, 15, 60])
def test_put_interval_inside_range_is_stored(client, db_session,
                                             digest_module, value):
    """验收要求的档位（15/30/60）都能存下，GET 回读一致。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = client.put(f"{BASE_URL}/agents/personal",
                      json={'settings': {'push': {'interval_minutes': value}}},
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['data']['push']['interval_minutes'] == value
    back = client.get(f"{BASE_URL}/agents/personal/push",
                      headers=_headers(user)).get_json()['data']
    assert back['interval_minutes'] == value


@pytest.mark.parametrize('payload', [
    {'settings': {'push': {'enabled': 'yes'}}},
    {'settings': {'push': 'on'}},
    {'settings': 'push-on'},
])
def test_put_bad_push_shape_is_rejected(client, db_session, digest_module,
                                        payload):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = client.put(f"{BASE_URL}/agents/personal", json=payload,
                      headers=_headers(user))
    assert resp.status_code == 400, resp.get_json()
    assert _profile_row(db_session, user).settings in (None, {})
