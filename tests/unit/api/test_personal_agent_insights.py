"""个人代理用量与效果统计（api/personal_agent_insights.py + 端点）测试。

覆盖：空库零值、有数据时的失败率/tokens/工具分布/提醒计数、窗口与隔离。
"""

import uuid
from datetime import datetime, timedelta

BASE_URL = "/todo-for-ai/api/v1"


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa_ins"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io", name="统计用户")
    db_session.add(user)
    db_session.commit()
    return user


def _provision(client, user):
    resp = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


def _seed(profile, *, failed=0, ok=2, errors=1):
    """造一段真实形状的对话数据（user/assistant 交替 + 工具调用）。"""
    from models import db, PersonalAgentChatMessage, PersonalAgentConversation
    conv = PersonalAgentConversation(
        user_id=profile['user_id'], agent_id=profile['agent_id'],
        title='统计会话', kind='chat')
    db.session.add(conv)
    db.session.commit()
    for i in range(ok):
        bad = i < errors
        get_task = {'name': 'get_task', 'call_id': f'g{i}',
                    'status': 'error' if bad else 'ok'}
        if bad:
            get_task['error'] = '任务不存在'
        db.session.add(PersonalAgentChatMessage(
            conversation_id=conv.id, user_id=profile['user_id'],
            agent_id=profile['agent_id'], role='user',
            content=f'第{i}问', status='done'))
        db.session.add(PersonalAgentChatMessage(
            conversation_id=conv.id, user_id=profile['user_id'],
            agent_id=profile['agent_id'], role='assistant',
            content='好的，我查一下', status='done',
            tokens_in=120, tokens_out=60, model='scripted',
            tool_calls=[{'name': 'list_my_tasks', 'call_id': f'c{i}', 'status': 'ok'},
                        get_task]))
    for i in range(failed):
        db.session.add(PersonalAgentChatMessage(
            conversation_id=conv.id, user_id=profile['user_id'],
            agent_id=profile['agent_id'], role='user',
            content=f'失败第{i}问', status='done'))
        db.session.add(PersonalAgentChatMessage(
            conversation_id=conv.id, user_id=profile['user_id'],
            agent_id=profile['agent_id'], role='assistant',
            content='', status='failed',
            payload={'error_code': 'STREAM_ERROR',
                     'error': 'gateway_concurrency_limit: too many'}))
    db.session.commit()
    return conv


def _seed_reminder(profile, status='pending'):
    from models import db, PersonalAgentReminder
    db.session.add(PersonalAgentReminder(
        user_id=profile['user_id'], agent_id=profile['agent_id'],
        content='回评审意见', fire_at=datetime.utcnow() + timedelta(hours=1),
        status=status))
    db.session.commit()


def test_insights_empty_is_zeroed(client, db_session):
    user = _make_user(db_session)
    _provision(client, user)
    resp = client.get(f"{BASE_URL}/agents/personal/insights", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assert data['window_days'] == 30
    assert data['messages']['total'] == 0
    assert data['messages']['failure_rate'] == 0.0
    assert data['tokens']['total'] == 0
    assert data['tools']['calls'] == 0
    assert data['failure_reasons'] == []
    assert data['activity']['last_message_at'] is None
    assert data['reminders'] == {'pending': 0, 'fired': 0, 'cancelled': 0}


def test_insights_reports_failures_tokens_and_tools(client, db_session):
    from api import personal_agent_chat_host as host
    user = _make_user(db_session)
    profile = _provision(client, user)
    _seed(profile, failed=2, ok=2, errors=1)
    _seed_reminder(profile, 'pending')
    _seed_reminder(profile, 'fired')

    data = client.get(f"{BASE_URL}/agents/personal/insights",
                      headers=_headers(user)).get_json()['data']
    assert data['conversations']['total'] == 1
    assert data['conversations']['by_kind'] == {'chat': 1}
    assert data['messages']['user'] == 4
    assert data['messages']['assistant'] == 4
    assert data['messages']['failed'] == 2
    # empty_assistant 只统计「标了 done 却一个字没有」的静默截断；
    # 失败消息本身不计入（它们已经是 failed 了）。
    assert data['messages']['empty_assistant'] == 0    # 失败率按「用户提问轮」计：4 轮里 2 轮失败
    assert data['messages']['failure_rate'] == 0.5
    assert data['tokens'] == {'in': 240, 'out': 120, 'total': 360}
    assert data['tools']['calls'] == 4
    assert data['tools']['by_name'] == {'list_my_tasks': 2, 'get_task': 2}
    assert data['tools']['errors'] == 1
    assert data['failure_reasons'] == [{'reason': 'STREAM_ERROR', 'count': 2}]
    assert data['reminders'] == {'pending': 1, 'fired': 1, 'cancelled': 0}
    assert data['activity']['active_days'] == 1
    assert data['activity']['last_message_at']
    # 绝不返回正文原文（只给计数与错误标签）
    assert '第0问' not in str(data)


def test_insights_is_per_user(client, db_session):
    from models import db, PersonalAgentChatMessage, PersonalAgentConversation
    alice = _make_user(db_session, 'pa_ins_a')
    bob = _make_user(db_session, 'pa_ins_b')
    pa = _provision(client, alice)
    pb = _provision(client, bob)
    conv = _seed(pb, failed=1, ok=1, errors=0)

    # 另一用户的会话不该出现在 alice 的统计里
    db.session.add(PersonalAgentChatMessage(
        conversation_id=conv.id, user_id=alice.id, agent_id=pa['agent_id'],
        role='user', content='不该算', status='done'))
    db.session.commit()

    a = client.get(f"{BASE_URL}/agents/personal/insights",
                   headers=_headers(alice)).get_json()['data']
    assert a['messages']['user'] == 1
    assert a['messages']['failed'] == 0
    b = client.get(f"{BASE_URL}/agents/personal/insights",
                   headers=_headers(bob)).get_json()['data']
    assert b['messages']['failed'] == 1


def test_insights_window_excludes_old_rows(client, db_session, monkeypatch):
    from models import db, PersonalAgentChatMessage, PersonalAgentConversation
    user = _make_user(db_session, 'pa_ins_w')
    profile = _provision(client, user)
    conv = _seed(profile)
    # 把一整轮推到 60 天前
    old = (PersonalAgentChatMessage.query
           .filter_by(conversation_id=conv.id).order_by(
               PersonalAgentChatMessage.id.asc()).first())
    old.created_at = datetime.utcnow() - timedelta(days=60)
    db_session.commit()

    short = client.get(f"{BASE_URL}/agents/personal/insights?window_days=7",
                       headers=_headers(user)).get_json()['data']
    assert short['window_days'] == 7
    assert short['messages']['total'] == 3   # 4 条里少的那条被窗口排除
    long = client.get(f"{BASE_URL}/agents/personal/insights?window_days=90",
                      headers=_headers(user)).get_json()['data']
    assert long['messages']['total'] == 4


def test_insights_window_is_clamped(client, db_session):
    user = _make_user(db_session, 'pa_ins_c')
    _provision(client, user)
    data = client.get(f"{BASE_URL}/agents/personal/insights?window_days=99999",
                      headers=_headers(user)).get_json()['data']
    assert data['window_days'] <= 365
    bad = client.get(f"{BASE_URL}/agents/personal/insights?window_days=abc",
                     headers=_headers(user)).get_json()['data']
    assert bad['window_days'] == 30
