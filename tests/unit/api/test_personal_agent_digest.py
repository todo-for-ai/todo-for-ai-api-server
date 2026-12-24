"""个人代理主动推送（digest 调度）测试。

覆盖三件事：
1. ``profile.settings.push`` 能开关主动推送与间隔（PUT/GET /agents/personal）；
2. 调度按「每个用户自己的设置」决定该不该推，且 ``start()`` 幂等（只起一个线程）；
3. 同一份摘要不重复推（digest signature 去重），关掉的用户一条不推。

约定：不依赖外部模型；``PlatformLLMPort`` 用脚本化替身注入。
"""

import uuid
from datetime import datetime, timedelta

import pytest

BASE_URL = "/todo-for-ai/api/v1"


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa_push"):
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


class ScriptedLLM:
    """替换 ``PlatformLLMPort.complete``：按脚本出结果，不联网。"""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests = []

    def complete(self, request):
        from personal_agent.contracts_chat import LLMResult
        self.requests.append(request)
        if not self.steps:
            return LLMResult(text="（脚本结束）", model="scripted")
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def _install(self, monkeypatch):
        from api import personal_agent_chat_host as host
        monkeypatch.setattr(host.PlatformLLMPort, "complete",
                            lambda _self, request: self.complete(request))
        return self


@pytest.fixture
def digest_module(monkeypatch):
    """拿到 digest 模块并清空进程内状态（避免测试互相影响）。"""
    from api import personal_agent_digest as digest
    monkeypatch.setattr(digest, '_state', {
        'started': False, 'thread': None, 'stop': None,
        'last_push_at': {}, 'last_check_at': {},
    })
    monkeypatch.delenv('PERSONAL_AGENT_DIGEST_ENABLED', raising=False)
    monkeypatch.delenv('PERSONAL_AGENT_DIGEST_INTERVAL', raising=False)
    monkeypatch.delenv('PERSONAL_AGENT_DIGEST_LIMIT', raising=False)
    monkeypatch.delenv('PERSONAL_AGENT_DIGEST_TICK', raising=False)
    yield digest


# ── #1 profile.settings 可开关主动推送与间隔 ────────────────────────

def test_profile_defaults_to_push_enabled(client, db_session, digest_module):
    """新建个人代理默认开启主动推送，间隔 30 分钟。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    data = _provision(client, user)

    assert data['settings'] in (None, {})
    assert data['push'] == {
        'enabled': True,
        'interval_minutes': 30,
        'scheduler_running': False,   # 测试进程没起线程，但用户设置仍是「开」
        'effective': False,
        'last_push_at': None,
    }


def test_put_settings_switches_push_off_and_sets_interval(client, db_session, digest_module):
    """PUT settings.push 同时改开关与间隔，GET 回读一致。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)

    resp = client.put(f"{BASE_URL}/agents/personal",
                      json={'settings': {'push': {'enabled': False,
                                                   'interval_minutes': 120}}},
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assert data['settings']['push'] == {'enabled': False, 'interval_minutes': 120}
    assert data['push']['enabled'] is False
    assert data['push']['interval_minutes'] == 120

    from api import personal_agent_host as pa_host
    from personal_agent.contracts import CallerContext
    _, profile = pa_host.get_service()._owner_profile(
        CallerContext(user_id=user.id, kind='user'), provision=True)
    assert profile.settings['push']['enabled'] is False
    assert digest_module.push_settings(profile) == {
        'enabled': False, 'interval_minutes': 120.0}


def test_put_settings_keeps_unrelated_keys(client, db_session, digest_module):
    """settings 其它键不受影响（契约层允许自由扩展）。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = client.put(f"{BASE_URL}/agents/personal",
                      json={'settings': {'theme': 'dark',
                                         'push': {'interval_minutes': 45}}},
                      headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['data']['settings'] == {
        'theme': 'dark', 'push': {'interval_minutes': 45}}


@pytest.mark.parametrize('settings,message', [
    ({'push': {'enabled': 'yes'}}, 'settings.push.enabled must be a boolean'),
    ({'push': {'interval_minutes': 0}},
     'settings.push.interval_minutes must be between 1 and 1440'),
    ({'push': {'interval_minutes': 'abc'}},
     'settings.push.interval_minutes must be a number'),
    ({'push': 'on'}, 'settings.push must be an object'),
    ('push-on', 'settings must be an object'),
])
def test_put_settings_rejects_bad_push_values(client, db_session, digest_module,
                                              settings, message):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = client.put(f"{BASE_URL}/agents/personal",
                      json={'settings': settings}, headers=_headers(user))
    assert resp.status_code == 400, resp.get_json()
    assert message in resp.get_json()['message']
    # 被拒绝的写入不能落库
    from api import personal_agent_host as pa_host
    from personal_agent.contracts import CallerContext
    _, profile = pa_host.get_service()._owner_profile(
        CallerContext(user_id=user.id, kind='user'), provision=True)
    assert profile.settings in (None, {})


def test_get_push_endpoint_reports_effective_state(client, db_session, digest_module):
    """GET /agents/personal/push 给出设置 + 线程状态 + 上次推送时间。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    resp = client.get(f"{BASE_URL}/agents/personal/push", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assert data['enabled'] is True
    assert data['interval_minutes'] == 30
    assert data['scheduler_running'] is False
    assert data['effective'] is False
    assert data['last_push_at'] is None


# ── #2 调度按设置走，start() 幂等 ──────────────────────────────────

def test_run_once_skips_user_who_turned_push_off(client, db_session, digest_module,
                                                 monkeypatch):
    """关掉推送的用户：即使有未读私信，调度也不推。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    _unread_message(db_session, user, profile['agent_id'], '在吗？')
    client.put(f"{BASE_URL}/agents/personal",
               json={'settings': {'push': {'enabled': False}}},
               headers=_headers(user))

    assert digest_module.run_once(respect_interval=False, only_user_ids=[user.id]) == 0
    from models import PersonalAgentChatMessage
    assert PersonalAgentChatMessage.query.filter_by(
        user_id=user.id, role='assistant').count() == 0


def test_run_once_pushes_enabled_user_and_records_time(client, db_session,
                                                       digest_module, monkeypatch):
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    _unread_message(db_session, user, profile['agent_id'], '看下这个')

    now = datetime(2026, 1, 1, 12, 0, 0)
    assert digest_module.run_once(now=now, only_user_ids=[user.id]) == 1
    assert digest_module._state['last_push_at'][user.id] == now
    from models import PersonalAgentChatMessage
    rows = PersonalAgentChatMessage.query.filter_by(
        user_id=user.id, role='assistant').all()
    assert len(rows) == 1
    assert rows[0].payload.get('digest_signature')


def test_run_once_respects_interval_and_catches_up_later(client, db_session,
                                                         digest_module, monkeypatch):
    """间隔没到不推（哪怕有新消息）；间隔到了再推。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    client.put(f"{BASE_URL}/agents/personal",
               json={'settings': {'push': {'interval_minutes': 10}}},
               headers=_headers(user))
    _unread_message(db_session, user, profile['agent_id'], '第一条')

    start = datetime(2026, 1, 1, 12, 0, 0)
    assert digest_module.run_once(now=start, only_user_ids=[user.id]) == 1

    _unread_message(db_session, user, profile['agent_id'], '第二条')
    assert digest_module.run_once(now=start + timedelta(minutes=1), only_user_ids=[user.id]) == 0
    assert digest_module.run_once(now=start + timedelta(minutes=10), only_user_ids=[user.id]) == 1


def test_run_once_only_processes_profiles_with_push_enabled(client, db_session,
                                                            digest_module,
                                                            monkeypatch):
    """两个用户：一个开着、一个关掉，只推开着的那位。"""
    ScriptedLLM([])._install(monkeypatch)
    on_user = _make_user(db_session, prefix="pa_push_on")
    off_user = _make_user(db_session, prefix="pa_push_off")
    for owner in (on_user, off_user):
        _make_org(db_session, owner)
    on_profile = _provision(client, on_user)
    off_profile = _provision(client, off_user)
    _unread_message(db_session, on_user, on_profile['agent_id'], '要推送的')
    _unread_message(db_session, off_user, off_profile['agent_id'], '不该推送的')
    client.put(f"{BASE_URL}/agents/personal",
               json={'settings': {'push': {'enabled': False}}},
               headers=_headers(off_user))

    assert digest_module.run_once(
        respect_interval=False,
        only_user_ids=[on_user.id, off_user.id]) == 1
    from models import PersonalAgentChatMessage
    assert PersonalAgentChatMessage.query.filter_by(
        user_id=on_user.id, role='assistant').count() >= 1
    assert PersonalAgentChatMessage.query.filter_by(
        user_id=off_user.id, role='assistant').count() == 0


def test_start_is_idempotent(digest_module, monkeypatch):
    """重复 start() 只起一个线程（返回 True 一次，之后 False）。"""
    import threading as _threading

    started = []

    def _fake_loop(stop, tick, limit):
        started.append((tick, limit))
        stop.wait(5)

    monkeypatch.setattr(digest_module, '_loop', _fake_loop)
    real_thread = digest_module.threading.Thread

    created = []

    def _tracking_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        created.append(thread)
        return thread

    monkeypatch.setattr(digest_module.threading, 'Thread', _tracking_thread)

    assert digest_module.start() is True
    assert digest_module.is_running() is True
    assert digest_module.start() is False          # 第二次不再起线程
    assert len(created) == 1
    assert created[0].daemon is True
    assert created[0].name == 'personal-agent-digest'

    digest_module.stop()
    created[0].join(timeout=1)
    assert digest_module.is_running() is False
    # stop 之后可以重新起（运维重启场景）
    assert digest_module.start() is True
    digest_module.stop()


def test_env_kill_switch_prevents_start(digest_module, monkeypatch):
    """PERSONAL_AGENT_DIGEST_ENABLED=0 是全局急停：线程不起。"""
    monkeypatch.setenv('PERSONAL_AGENT_DIGEST_ENABLED', '0')
    assert digest_module.start() is False
    assert digest_module.is_running() is False

    monkeypatch.setenv('PERSONAL_AGENT_DIGEST_ENABLED', '1')
    monkeypatch.setenv('PERSONAL_AGENT_DIGEST_INTERVAL', '0')   # 旧口径也关
    assert digest_module.start() is False

    monkeypatch.delenv('PERSONAL_AGENT_DIGEST_INTERVAL')
    monkeypatch.setattr(digest_module, '_loop', lambda stop, tick, limit: None)
    assert digest_module.start() is True
    digest_module.stop()


def test_default_interval_falls_back_to_env(digest_module, monkeypatch):
    """用户没显式设间隔时，env 里的秒级配置（旧部署口径）仍能生效。"""
    monkeypatch.setenv('PERSONAL_AGENT_DIGEST_INTERVAL', '3600')
    assert digest_module.default_interval_minutes() == 60.0


# ── #3 同一份摘要不重复推 ─────────────────────────────────────────

def test_same_digest_is_not_pushed_twice(client, db_session, digest_module,
                                         monkeypatch):
    """没有任何新情况时，第二轮（忽略间隔）也不推。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    _unread_message(db_session, user, profile['agent_id'], '唯一一条')

    assert digest_module.run_once(respect_interval=False, only_user_ids=[user.id]) == 1
    assert digest_module.run_once(respect_interval=False, only_user_ids=[user.id]) == 0
    from models import PersonalAgentChatMessage
    assert PersonalAgentChatMessage.query.filter_by(
        user_id=user.id, role='assistant').count() == 1


def test_new_unread_changes_signature_and_pushes(client, db_session, digest_module,
                                                 monkeypatch):
    """收件箱里的未读变多了 → 摘要签名变了 → 再推一次。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    _unread_message(db_session, user, profile['agent_id'], '第一条')

    assert digest_module.run_once(respect_interval=False, only_user_ids=[user.id]) == 1
    _unread_message(db_session, user, profile['agent_id'], '第二条')
    assert digest_module.run_once(respect_interval=False, only_user_ids=[user.id]) == 1


def test_scheduler_restart_keeps_rhythm(client, db_session, digest_module,
                                        monkeypatch):
    """进程重启后从最近一次 digest 时间接上节奏，不会一重启就重复推。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    _unread_message(db_session, user, profile['agent_id'], '一条消息')

    # 库里的 created_at 是真实时间，假时钟要从「现在」往后推
    now = datetime.utcnow()
    assert digest_module.run_once(now=now, only_user_ids=[user.id]) == 1
    digest_module._state['last_push_at'] = {}
    last = digest_module.last_digest_at(_profile_row(db_session, user))
    assert last is not None
    assert digest_module.run_once(now=now + timedelta(minutes=5), only_user_ids=[user.id]) == 0
    # 再有一条新消息（签名变了），但间隔已到 → 推
    _unread_message(db_session, user, profile['agent_id'], '一条新消息')
    assert digest_module.run_once(now=now + timedelta(minutes=31), only_user_ids=[user.id]) == 1


def test_manual_digest_still_works_when_push_off(client, db_session, digest_module,
                                                 monkeypatch):
    """关掉主动推送是「别主动打扰我」，手动「现在给我摘要」仍然可用。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    _unread_message(db_session, user, profile['agent_id'], '手动来一条')
    client.put(f"{BASE_URL}/agents/personal",
               json={'settings': {'push': {'enabled': False}}},
               headers=_headers(user))

    resp = client.post(f"{BASE_URL}/agents/personal/chat/digest",
                       json={}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assert data['pushed'] is True
    assert data['push']['enabled'] is False       # 前端据此提示「定时推送已关闭」


def test_manual_digest_response_reports_push_settings(client, db_session,
                                                      digest_module, monkeypatch):
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    client.put(f"{BASE_URL}/agents/personal",
               json={'settings': {'push': {'interval_minutes': 15}}},
               headers=_headers(user))
    resp = client.post(f"{BASE_URL}/agents/personal/chat/digest",
                       json={}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assert data['pushed'] is False                 # 没有新情况
    assert data['push']['enabled'] is True
    assert data['push']['interval_minutes'] == 15


def _profile_row(db_session, user):
    from models import PersonalAgentProfile
    return PersonalAgentProfile.query.filter_by(user_id=user.id).one()


def test_last_digest_at_ignores_chat_messages(client, db_session, digest_module,
                                               monkeypatch):
    """用户自己在普通会话里说话，不该被当成「刚推送过」。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    profile = _provision(client, user)
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "闲聊"}, headers=_headers(user)).get_json()["data"]
    client.post(f"{BASE_URL}/agents/personal/chat",
                json={"content": "今天天气不错", "conversation_id": conv["id"]},
                headers=_headers(user))
    digest_module._state['last_push_at'] = {}
    assert digest_module.last_digest_at(_profile_row(db_session, user)) is None


def test_checked_but_nothing_new_throttles_next_check(client, db_session,
                                                      digest_module, monkeypatch):
    """巡检过但没有新情况：下一步要等该用户的间隔，不必每分钟再查一遍。"""
    ScriptedLLM([])._install(monkeypatch)
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)          # 收件箱为空 → digest_items 为空，不推
    uid = user.id
    start = datetime.utcnow()
    assert digest_module.run_once(now=start, only_user_ids=[uid]) == 0
    assert digest_module._state['last_check_at'][uid] == start
    _unread_message(db_session, user, _agent_id(db_session, user), '刚来的')
    assert digest_module.run_once(now=start + timedelta(minutes=1),
                                  only_user_ids=[uid]) == 0    # 间隔没到
    assert digest_module.run_once(now=start + timedelta(minutes=31),
                                  only_user_ids=[uid]) == 1


def _agent_id(db_session, user):
    from models import PersonalAgentProfile
    return PersonalAgentProfile.query.filter_by(user_id=user.id).one().agent_id
