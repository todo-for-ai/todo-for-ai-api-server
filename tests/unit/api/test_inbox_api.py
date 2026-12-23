"""统一站内信 API 测试。

覆盖：
- 鉴权隔离：用户 JWT 与 Agent Session 令牌互不通用；
- 四类通信：真实用户 ↔ 真实用户、真实用户 ↔ Agent（含普通与个人 Agent）、
  Agent ↔ Agent、Agent ↔ 真实用户，双向收发、列表、未读、已读、归档；
- 通信资格：共享组织/项目、自有 Agent、同工作区/同所有者；跨工作区、禁用、
  非 ACTIVE、暂停、不存在的目标；
- 边界校验：JSON 形状、未知字段、content 空/长度、目标二选一、bool/非正数/
  小数、metadata 类型/大小、client_message_id 幂等；
- 参与者隔离与视图语义：第三方 404、发送方不可标记/归档、归档只影响接收方；
- 任务关联：发送者无权任务 404、接收者无权时不泄露任务标题；
- 筛选、分页、q 字面量搜索、批量已读、全部已读、归档已读、会话列表、未读统计、
  可通信目录 peers；
- 站内通知打通：UserNotification 生成、通知偏好抑制、WS/SSE 推送、事件目录。
"""

import itertools
import json
import uuid
from datetime import datetime

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentSession,
    AgentStatus,
    CrossProjectAgent,
    InboxMessage,
    Organization,
    OrganizationMember,
    OrganizationMemberStatus,
    PersonalAgentProfile,
    Project,
    ProjectMember,
    ProjectMemberStatus,
    Task,
    TaskAssignment,
    TaskAssignmentState,
    User,
    UserNotification,
    UserSettings,
    UserStatus,
    db,
)
from services import personal_agent as pa


BASE = '/todo-for-ai/api/v1/inbox'
AGENT_BASE = '/todo-for-ai/api/v1/agent/inbox'
NOTIF_BASE = '/todo-for-ai/api/v1/notifications'

_TASK_ID = itertools.count(7_700_001)


@pytest.fixture(scope='function', autouse=True)
def _isolated_app():
    from app import create_app
    app = create_app('testing')
    app.config.update({
        'TESTING': True,
        'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
        'SQLALCHEMY_ENGINE_OPTIONS': {},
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


def _user_headers(user):
    return {
        'Authorization': (
            f'Bearer {create_access_token(identity=str(user.id))}'
        ),
    }


def _session_headers(agent):
    row, raw = AgentSession.create_session(
        agent_id=agent.id, workspace_id=agent.workspace_id, ttl_seconds=900,
    )
    db.session.add(row)
    db.session.commit()
    return {'Authorization': f'Bearer {raw}'}


def _user(prefix='u', name=None, status=UserStatus.ACTIVE):
    token = uuid.uuid4().hex[:8]
    user = User(
        username=f'{prefix}_{token}',
        email=f'{prefix}_{token}@t.io',
        name=name or f'{prefix} name',
        nickname=None,
        status=status,
    )
    db.session.add(user)
    db.session.commit()
    return user


def _org(owner, name=None):
    org = Organization(
        owner_id=owner.id,
        name=name or f'org_{uuid.uuid4().hex[:6]}',
        slug=f'org-{uuid.uuid4().hex[:10]}',
    )
    db.session.add(org)
    db.session.commit()
    db.session.add(OrganizationMember(
        organization_id=org.id, user_id=owner.id,
        status=OrganizationMemberStatus.ACTIVE,
    ))
    db.session.commit()
    return org


def _join_org(org, user):
    db.session.add(OrganizationMember(
        organization_id=org.id, user_id=user.id,
        status=OrganizationMemberStatus.ACTIVE,
    ))
    db.session.commit()


def _agent(name, owner, org=None, status=AgentStatus.ACTIVE, **kwargs):
    agent = Agent(
        name=name,
        display_name=kwargs.pop('display_name', name),
        description=kwargs.pop('description', f'{name} desc'),
        workspace_id=org.id if org else None,
        owner_id=owner.id,
        creator_user_id=owner.id,
        status=status,
        **kwargs,
    )
    db.session.add(agent)
    db.session.commit()
    return agent


def _project(owner, org, name=None):
    project = Project(
        name=name or f'proj_{uuid.uuid4().hex[:6]}',
        owner_id=owner.id,
        organization_id=org.id if org else None,
        status='ACTIVE',
    )
    db.session.add(project)
    db.session.commit()
    return project


def _task(owner, project, title=None):
    task = Task(
        id=next(_TASK_ID),
        title=title or f'task_{uuid.uuid4().hex[:8]}',
        content='do it',
        project_id=project.id if project else None,
        owner_id=owner.id,
        status='TODO',
        is_ai_task=False,
    )
    db.session.add(task)
    db.session.commit()
    return task


@pytest.fixture
def world(_isolated_app):
    alice = _user('alice', name='Alice Zhang')
    bob = _user('bob', name='Bob Li')
    carol = _user('carol', name='Carol Wang')
    charlie = _user('charlie', name='Charlie Out')
    org = _org(alice, name='Acme Org')
    _join_org(org, bob)
    _join_org(org, carol)
    outsider_org = _org(charlie, name='Other Org')

    project = _project(alice, org, name='Core Project')
    task = _task(alice, project, title='核心任务')

    alice_agent = _agent('Alice Helper', alice, org)
    bob_agent = _agent('Bob Helper', bob, org)
    alice_plain_agent = _agent('Alice Plain', alice, outsider_org)
    outsider_agent = _agent('Outsider Agent', charlie, outsider_org)

    alice_profile, _ = pa.provision(alice, org.id)
    db.session.commit()
    bob_profile, _ = pa.provision(bob, org.id)
    db.session.commit()

    return {
        'alice': alice, 'bob': bob, 'carol': carol, 'charlie': charlie,
        'org': org, 'outsider_org': outsider_org,
        'project': project, 'task': task,
        'alice_agent': alice_agent, 'bob_agent': bob_agent,
        'alice_plain_agent': alice_plain_agent,
        'outsider_agent': outsider_agent,
        'alice_personal': alice_profile.agent,
        'bob_personal': bob_profile.agent,
        'alice_profile': alice_profile,
        'bob_profile': bob_profile,
        'alice_headers': _user_headers(alice),
        'bob_headers': _user_headers(bob),
        'carol_headers': _user_headers(carol),
        'charlie_headers': _user_headers(charlie),
        'alice_agent_headers': _session_headers(alice_agent),
        'bob_agent_headers': _session_headers(bob_agent),
        'alice_plain_headers': _session_headers(alice_plain_agent),
        'alice_personal_headers': _session_headers(alice_profile.agent),
        'outsider_agent_headers': _session_headers(outsider_agent),
    }


def _post(client, base, url_path, headers, payload):
    return client.post(f'{base}{url_path}', json=payload, headers=headers)


def _get(client, base, url_path, headers):
    return client.get(f'{base}{url_path}', headers=headers)


def _data(resp, expected_code=200):
    body = resp.get_json()
    assert resp.status_code == expected_code, (resp.status_code, body)
    return body['data']


# ───────────────────────── 鉴权 ─────────────────────────


def test_auth_required_and_token_kinds_are_isolated(client, world):
    assert client.get(f'{BASE}/messages').status_code == 401
    assert client.get(f'{BASE}/conversations').status_code == 401
    assert client.get(f'{BASE}/unread-count').status_code == 401
    assert client.get(f'{BASE}/peers').status_code == 401
    assert client.post(f'{BASE}/messages', json={'content': 'x'}).status_code == 401

    assert client.get(f'{AGENT_BASE}/messages').status_code == 401
    assert client.post(f'{AGENT_BASE}/messages', json={'content': 'x'}).status_code == 401

    # 用户 JWT 不能访问 Agent 站内信
    assert _get(client, AGENT_BASE, '/messages', world['alice_headers']).status_code == 401
    # Agent 令牌不能访问用户站内信
    assert _get(client, BASE, '/messages', world['alice_agent_headers']).status_code == 401


# ───────────────────────── 用户 ↔ 用户 ─────────────────────────


def test_user_to_user_full_flow_and_notification(client, world, monkeypatch):
    alice, bob = world['alice'], world['bob']
    pushes, sses = [], []
    monkeypatch.setattr(
        'api.user_websocket.push_to_user',
        lambda uid, event, data: pushes.append((uid, event, data)),
    )
    monkeypatch.setattr(
        'api.sse.notify_sse',
        lambda uid, event, data: sses.append((uid, event, data)),
    )

    created = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id,
        'content': '  你好 Bob  ',
        'metadata': {'priority': 1, 'tags': ['hi']},
        'client_message_id': 'c-1',
    })
    msg = _data(created, 201)
    assert msg['content'] == '你好 Bob'
    assert msg['direction'] == 'outgoing'
    assert msg['thread_key'] == '|'.join(sorted([f'u:{alice.id}', f'u:{bob.id}']))
    assert msg['sender'] == {
        **msg['sender'],
        'type': 'user', 'id': alice.id, 'display_name': 'Alice Zhang',
    }
    assert msg['sender_type'] == 'user'
    assert msg['sender_id'] == alice.id
    assert msg['sender_user_id'] == alice.id
    assert msg['sender_agent_id'] is None
    assert msg['recipient_type'] == 'user'
    assert msg['recipient_id'] == bob.id
    assert msg['recipient_user_id'] == bob.id
    assert msg['from_user_id'] == alice.id
    assert msg['to_user_id'] == bob.id
    assert msg['metadata'] == {'priority': 1, 'tags': ['hi']}
    assert msg['client_message_id'] == 'c-1'
    assert msg['unread'] is False
    assert msg['is_archived'] is False
    assert msg['task'] is None

    # 接收方站内通知中心联动
    notif = UserNotification.query.filter_by(
        user_id=bob.id, event_type='inbox.message',
    ).one()
    assert notif.category == 'message'
    assert notif.event_id == f'inbox:{msg["id"]}'
    assert notif.resource_type == 'inbox_message'
    assert notif.resource_id == msg['id']
    assert notif.actor_user_id == alice.id
    assert 'Alice Zhang' in notif.title
    assert '/todo-for-ai/pages/inbox' in notif.link_url
    assert f'message={msg["id"]}' in notif.link_url
    assert notif.extra_payload['thread_key'] == msg['thread_key']
    assert notif.dedup_key == f'inbox:{msg["id"]}:{bob.id}'

    # WS/SSE 推送：notification + inbox.message
    assert any(
        uid == bob.id and ev == 'notification'
        and data['event_type'] == 'inbox.message'
        for uid, ev, data in pushes
    ), pushes
    assert any(
        uid == bob.id and ev == 'inbox.message' and data['id'] == msg['id']
        for uid, ev, data in pushes
    ), pushes
    assert any(
        uid == bob.id and ev == 'inbox.message' and data['id'] == msg['id']
        for uid, ev, data in sses
    ), sses

    # 接收方视角
    incoming = _data(_get(
        client, BASE, '/messages?direction=incoming', world['bob_headers'],
    ))
    assert [m['id'] for m in incoming['items']] == [msg['id']]
    assert incoming['unread_count'] == 1
    item = incoming['items'][0]
    assert item['direction'] == 'incoming'
    assert item['unread'] is True
    assert item['is_read'] is False
    assert item['read_at'] is None
    assert item['sender']['display_name'] == 'Alice Zhang'
    assert item['recipient']['display_name'] == 'Bob Li'

    # 发送方视图无未读
    outgoing = _data(_get(
        client, BASE, '/messages?direction=outgoing', world['alice_headers'],
    ))
    assert [m['id'] for m in outgoing['items']] == [msg['id']]
    assert outgoing['unread_count'] == 0
    assert outgoing['items'][0]['direction'] == 'outgoing'
    assert outgoing['items'][0]['unread'] is False

    # 未读计数
    unread = _data(_get(client, BASE, '/unread-count', world['bob_headers']))
    assert unread['count'] == 1
    assert unread['threads'] == [
        {'thread_key': msg['thread_key'], 'unread_count': 1},
    ]

    # 已读 + 幂等
    read = _data(_post(
        client, BASE, f'/messages/{msg["id"]}/read',
        world['bob_headers'], {},
    ))
    assert read['is_read'] is True
    assert read['unread'] is False
    assert read['read_at']
    read_again = _post(
        client, BASE, f'/messages/{msg["id"]}/read',
        world['bob_headers'], {},
    )
    assert read_again.status_code == 200
    assert _data(_get(client, BASE, '/unread-count', world['bob_headers']))['count'] == 0
    assert _data(_get(
        client, BASE, '/messages?unread_only=true', world['bob_headers'],
    ))['items'] == []

    # 发送方可见对方已读状态（outgoing）
    alice_view = _data(_get(
        client, BASE, '/messages?direction=outgoing', world['alice_headers'],
    ))['items'][0]
    assert alice_view['is_read'] is True
    assert alice_view['unread'] is False

    # 接收方标回未读
    unread_again = _data(_post(
        client, BASE, f'/messages/{msg["id"]}/unread',
        world['bob_headers'], {},
    ))
    assert unread_again['is_read'] is False
    assert _data(_get(client, BASE, '/unread-count', world['bob_headers']))['count'] == 1

    # 接收方归档 → 默认列表隐藏、可 include_archived 查看
    archived = _data(_post(
        client, BASE, f'/messages/{msg["id"]}/archive',
        world['bob_headers'], {},
    ))
    assert archived['is_archived'] is True
    assert archived['archived_at']
    assert _data(_get(
        client, BASE, '/messages', world['bob_headers'],
    ))['items'] == []
    assert len(_data(_get(
        client, BASE, '/messages?include_archived=true', world['bob_headers'],
    ))['items']) == 1
    # 归档不影响未读统计排除
    assert _data(_get(client, BASE, '/unread-count', world['bob_headers']))['count'] == 0
    # 归档不隐藏发送方的发出记录
    alice_out = _data(_get(
        client, BASE, '/messages?direction=outgoing', world['alice_headers'],
    ))
    assert [m['id'] for m in alice_out['items']] == [msg['id']]

    restored = _data(_post(
        client, BASE, f'/messages/{msg["id"]}/unarchive',
        world['bob_headers'], {},
    ))
    assert restored['is_archived'] is False
    assert len(_data(_get(
        client, BASE, '/messages', world['bob_headers'],
    ))['items']) == 1


def test_participant_isolation_and_role_permissions(client, world):
    alice, bob, carol = world['alice'], world['bob'], world['carol']
    msg = _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id, 'content': '私密对话',
    }), 201)

    # 第三方（同组织）不可见
    assert _get(client, BASE, f'/messages/{msg["id"]}', world['carol_headers']).status_code == 404
    assert _post(client, BASE, f'/messages/{msg["id"]}/read', world['carol_headers'], {}).status_code == 404
    assert _post(client, BASE, f'/messages/{msg["id"]}/archive', world['carol_headers'], {}).status_code == 404
    assert _data(_get(client, BASE, '/messages', world['carol_headers']))['items'] == []
    assert _data(_get(client, BASE, '/conversations', world['carol_headers']))['items'] == []

    # 发送方不能标记已读/未读/归档/恢复
    for action in ('read', 'unread', 'archive', 'unarchive'):
        resp = _post(
            client, BASE, f'/messages/{msg["id"]}/{action}',
            world['alice_headers'], {},
        )
        assert resp.status_code == 403, (action, resp.get_json())
        assert 'recipient' in resp.get_json()['message']

    # 发送方可以读取单条消息
    got = _data(_get(
        client, BASE, f'/messages/{msg["id"]}', world['alice_headers'],
    ))
    assert got['id'] == msg['id']
    # 接收方也可以
    got_bob = _data(_get(
        client, BASE, f'/messages/{msg["id"]}', world['bob_headers'],
    ))
    assert got_bob['direction'] == 'incoming'

    # 发送方批量已读不会动到发给别人的消息
    bulk = _data(_post(client, BASE, '/messages/read', world['alice_headers'], {
        'all': True,
    }))
    assert bulk['updated'] == 0
    assert _data(_get(client, BASE, '/unread-count', world['bob_headers']))['count'] == 1


# ───────────────────────── 通信资格 / 状态边界 ─────────────────────────


def test_user_user_communication_eligibility(client, world):
    alice, bob, charlie = world['alice'], world['bob'], world['charlie']

    # 不共享组织/项目 → 403
    resp = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': charlie.id, 'content': 'out of context',
    })
    assert resp.status_code == 403
    assert 'workspace or project' in resp.get_json()['message']

    # 仅共享项目（不同组织）→ 允许
    outsider_project = _project(charlie, None, name='Cross Org Project')
    db.session.add(ProjectMember(
        project_id=outsider_project.id, user_id=alice.id,
        status=ProjectMemberStatus.ACTIVE,
    ))
    db.session.commit()
    ok = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': charlie.id, 'content': 'project 共享可以通信',
    })
    assert ok.status_code == 201, ok.get_json()

    # 发给自己 → 400
    self_msg = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': alice.id, 'content': 'self',
    })
    assert self_msg.status_code == 400
    assert 'yourself' in self_msg.get_json()['message']

    # 目标用户不存在 → 404
    assert _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': 9999999, 'content': 'ghost',
    }).status_code == 404

    # 目标用户非 ACTIVE → 403
    inactive = _user('inactive', status=UserStatus.INACTIVE)
    _join_org(world['org'], inactive)
    resp = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': inactive.id, 'content': 'inactive target',
    })
    assert resp.status_code == 403
    assert 'inactive' in resp.get_json()['message']

    # 目标用户被暂停 → 403
    suspended = _user('suspended', status=UserStatus.SUSPENDED)
    _join_org(world['org'], suspended)
    assert _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': suspended.id, 'content': 'suspended target',
    }).status_code == 403

    assert bob.id != alice.id


def test_user_agent_communication_eligibility(client, world):
    alice, charlie = world['alice'], world['charlie']
    org = world['org']

    # 用户 → 同工作区普通 Agent（组织成员 bob 也可发给同组织的 alice_agent）
    ok = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_agent_id': world['alice_agent'].id, 'content': 'hi agent',
    })
    assert ok.status_code == 201, ok.get_json()
    ok_bob = _post(client, BASE, '/messages', world['bob_headers'], {
        'to_agent_id': world['alice_agent'].id, 'content': 'bob to same org agent',
    })
    assert ok_bob.status_code == 201, ok_bob.get_json()

    # 用户 → 自有但位于异地工作区的 Agent → 允许（owner 关系）
    ok_own = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_agent_id': world['alice_plain_agent'].id, 'content': 'own plain agent',
    })
    assert ok_own.status_code == 201, ok_own.get_json()

    # 用户 → 外部 Agent → 403
    denied = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_agent_id': world['outsider_agent'].id, 'content': 'nope',
    })
    assert denied.status_code == 403

    # 用户 → 自身 Personal Agent → 允许
    ok_personal = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_agent_id': world['alice_personal'].id, 'content': 'hi my personal',
    })
    assert ok_personal.status_code == 201, ok_personal.get_json()

    # 不存在的 Agent → 404
    assert _post(client, BASE, '/messages', world['alice_headers'], {
        'to_agent_id': 8888888, 'content': 'ghost agent',
    }).status_code == 404

    # 非 ACTIVE Agent → 403
    paused = _agent('Paused Agent', alice, org, status=AgentStatus.PAUSED)
    resp = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_agent_id': paused.id, 'content': 'paused',
    })
    assert resp.status_code == 403
    assert 'inactive' in resp.get_json()['message']

    # Personal Agent profile 禁用 → 403（即使 Agent 仍 ACTIVE）
    world['bob_profile'].is_enabled = False
    db.session.commit()
    resp = _post(client, BASE, '/messages', world['bob_headers'], {
        'to_agent_id': world['bob_personal'].id, 'content': 'disabled profile',
    })
    assert resp.status_code == 403
    assert 'disabled' in resp.get_json()['message']
    world['bob_profile'].is_enabled = True
    db.session.commit()

    # 发给 Agent 的消息不产生 UserNotification（接收方是 Agent）
    assert UserNotification.query.count() == 0


# ───────────────────────── 用户 ↔ Agent 双向 ─────────────────────────


@pytest.mark.parametrize('agent_key', ['alice_agent', 'alice_plain_agent', 'alice_personal'])
def test_user_agent_roundtrip(client, world, agent_key, monkeypatch):
    alice = world['alice']
    agent = world[agent_key]
    headers = {
        'alice_agent': world['alice_agent_headers'],
        'alice_plain_agent': world['alice_plain_headers'],
        'alice_personal': world['alice_personal_headers'],
    }[agent_key]

    pushes, sses = [], []
    monkeypatch.setattr(
        'api.user_websocket.push_to_user',
        lambda uid, event, data: pushes.append((uid, event, data)),
    )
    monkeypatch.setattr(
        'api.sse.notify_sse',
        lambda uid, event, data: sses.append((uid, event, data)),
    )

    # 用户 → Agent
    sent = _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_agent_id': agent.id, 'content': '请帮我整理任务',
        'client_message_id': f'ask-{agent_key}',
    }), 201)
    assert sent['recipient_type'] == 'agent'
    assert sent['recipient_id'] == agent.id
    assert sent['to_agent_id'] == agent.id
    assert sent['sender']['type'] == 'user'
    assert sent['recipient']['is_personal_agent'] is (
        agent_key == 'alice_personal'
    )
    # 接收方是 Agent：不生成 UserNotification
    assert UserNotification.query.count() == 0
    # 推送到 Agent 所有者房间
    assert any(
        uid == alice.id and ev == 'inbox.message' and data['id'] == sent['id']
        for uid, ev, data in pushes
    ), pushes
    assert any(
        uid == alice.id and ev == 'inbox.message' and data['id'] == sent['id']
        for uid, ev, data in sses
    ), sses

    # Agent 会话读 incoming
    agent_in = _data(_get(client, AGENT_BASE, '/messages?direction=incoming', headers))
    assert [m['id'] for m in agent_in['items']] == [sent['id']]
    assert agent_in['unread_count'] == 1
    assert agent_in['items'][0]['direction'] == 'incoming'
    assert agent_in['items'][0]['unread'] is True
    assert agent_in['items'][0]['sender']['id'] == alice.id
    assert agent_in['items'][0]['recipient']['id'] == agent.id

    # Agent 标记已读
    read = _data(_post(
        client, AGENT_BASE, f'/messages/{sent["id"]}/read', headers, {},
    ))
    assert read['is_read'] is True
    assert read['unread'] is False
    assert _data(_get(client, AGENT_BASE, '/unread-count', headers))['count'] == 0

    # Agent → 用户回复
    reply = _data(_post(client, AGENT_BASE, '/messages', headers, {
        'to_user_id': alice.id, 'content': '已整理完毕',
        'client_message_id': f'reply-{agent_key}',
    }), 201)
    assert reply['sender_type'] == 'agent'
    assert reply['sender_id'] == agent.id
    assert reply['sender_agent_id'] == agent.id
    assert reply['recipient_type'] == 'user'
    assert reply['to_user_id'] == alice.id
    assert reply['thread_key'] == sent['thread_key']
    assert reply['metadata'] == {}

    # 用户站内通知：来自 Agent
    notif = UserNotification.query.filter_by(
        user_id=alice.id, event_type='inbox.message',
    ).one()
    assert notif.resource_id == reply['id']
    assert 'Alice Helper' in notif.title or agent.display_name in notif.title
    assert notif.actor_user_id == alice.id
    assert any(
        uid == alice.id and ev == 'inbox.message' and data['id'] == reply['id']
        for uid, ev, data in pushes
    ), pushes

    # 用户列表 incoming 能看到 Agent 回复
    user_in = _data(_get(
        client, BASE, '/messages?direction=incoming', world['alice_headers'],
    ))
    assert [m['id'] for m in user_in['items']] == [reply['id']]
    assert user_in['unread_count'] == 1

    # 发送方（Agent）outgoing 可见原消息
    agent_out = _data(_get(client, AGENT_BASE, '/messages?direction=outgoing', headers))
    assert [m['id'] for m in agent_out['items']] == [reply['id']]
    # Agent 对用户发来的消息无权限标记（不是接收方）
    forbidden = _post(
        client, AGENT_BASE, f'/messages/{reply["id"]}/read', headers, {},
    )
    assert forbidden.status_code == 403

    # Agent 不能给自己发
    self_resp = _post(client, AGENT_BASE, '/messages', headers, {
        'to_agent_id': agent.id, 'content': 'self',
    })
    assert self_resp.status_code == 400


def test_agent_cannot_message_unrelated_user_or_agent(client, world):
    alice_headers = world['alice_agent_headers']

    # 跨工作区用户（无组织/项目关系）
    resp = _post(client, AGENT_BASE, '/messages', alice_headers, {
        'to_user_id': world['charlie'].id, 'content': 'nope',
    })
    assert resp.status_code == 403

    # 跨工作区/跨所有者的 Agent
    resp = _post(client, AGENT_BASE, '/messages', alice_headers, {
        'to_agent_id': world['outsider_agent'].id, 'content': 'nope',
    })
    assert resp.status_code == 403

    # 目标用户不存在
    assert _post(client, AGENT_BASE, '/messages', alice_headers, {
        'to_user_id': 9999999, 'content': 'ghost',
    }).status_code == 404

    # 目标用户非 ACTIVE
    inactive = _user('inactive_agent_target', status=UserStatus.INACTIVE)
    _join_org(world['org'], inactive)
    assert _post(client, AGENT_BASE, '/messages', alice_headers, {
        'to_user_id': inactive.id, 'content': 'inactive',
    }).status_code == 403

    # 不存在的 Agent
    assert _post(client, AGENT_BASE, '/messages', alice_headers, {
        'to_agent_id': 9999999, 'content': 'ghost',
    }).status_code == 404

    # 自身
    assert _post(client, AGENT_BASE, '/messages', alice_headers, {
        'to_agent_id': world['alice_agent'].id, 'content': 'self',
    }).status_code == 400


# ───────────────────────── Agent ↔ Agent ─────────────────────────


def test_agent_to_agent_roundtrip_and_visibility(client, world, monkeypatch):
    pushes, sses = [], []
    monkeypatch.setattr(
        'api.user_websocket.push_to_user',
        lambda uid, event, data: pushes.append((uid, event, data)),
    )
    monkeypatch.setattr(
        'api.sse.notify_sse',
        lambda uid, event, data: sses.append((uid, event, data)),
    )

    a_headers = world['alice_agent_headers']
    b_headers = world['bob_agent_headers']
    agent_a, agent_b = world['alice_agent'], world['bob_agent']

    # 同组织 Agent ↔ Agent
    sent = _data(_post(client, AGENT_BASE, '/messages', a_headers, {
        'to_agent_id': agent_b.id, 'content': '协作请求：请处理子任务',
        'metadata': {'task': 'handoff'},
        'client_message_id': 'a2b-1',
    }), 201)
    assert sent['sender_type'] == 'agent'
    assert sent['sender_id'] == agent_a.id
    assert sent['recipient_type'] == 'agent'
    assert sent['recipient_id'] == agent_b.id
    assert sent['from_agent_id'] == agent_a.id
    assert sent['to_agent_id'] == agent_b.id
    assert sent['from_user_id'] is None
    assert sent['to_user_id'] is None
    assert sent['sender']['is_personal_agent'] is False
    assert sent['recipient']['display_name'] == 'Bob Helper'
    assert sent['metadata'] == {'task': 'handoff'}
    assert UserNotification.query.count() == 0

    # 推送到接收 Agent 的所有者房间（bob）
    assert any(
        uid == world['bob'].id and ev == 'inbox.message'
        and data['id'] == sent['id']
        for uid, ev, data in pushes
    ), pushes
    assert any(
        uid == world['bob'].id and ev == 'inbox.message'
        and data['id'] == sent['id']
        for uid, ev, data in sses
    ), sses

    # B 读取并已读
    b_in = _data(_get(client, AGENT_BASE, '/messages', b_headers))
    assert [m['id'] for m in b_in['items']] == [sent['id']]
    assert b_in['unread_count'] == 1
    assert b_in['items'][0]['sender_agent_id'] == agent_a.id
    _data(_post(client, AGENT_BASE, f'/messages/{sent["id"]}/read', b_headers, {}))
    assert _data(_get(client, AGENT_BASE, '/unread-count', b_headers))['count'] == 0

    # B 回复 A
    reply = _data(_post(client, AGENT_BASE, '/messages', b_headers, {
        'to_agent_id': agent_a.id, 'content': '收到，马上处理',
    }), 201)
    a_in = _data(_get(client, AGENT_BASE, '/messages?unread_only=true', a_headers))
    assert [m['id'] for m in a_in['items']] == [reply['id']]
    assert a_in['items'][0]['sender_agent_id'] == agent_b.id

    # 会话列表按线程聚合
    convs = _data(_get(client, AGENT_BASE, '/conversations', a_headers))
    assert len(convs['items']) == 1
    conv = convs['items'][0]
    assert conv['thread_key'] == sent['thread_key']
    assert conv['peer']['type'] == 'agent'
    assert conv['peer']['id'] == agent_b.id
    assert conv['last_message_id'] == reply['id']
    assert conv['unread_count'] == 1
    assert conv['message_count'] == 2

    # 同所有者不同工作区 Agent 可通信
    own_plain = world['alice_plain_agent']
    same_owner = _post(client, AGENT_BASE, '/messages', a_headers, {
        'to_agent_id': own_plain.id, 'content': '同 owner',
    })
    # 不一定是同 owner? alice_plain_agent owner alice, alice_agent owner alice → 允许
    assert same_owner.status_code == 201, same_owner.get_json()

    # 跨组织的 Personal Agent（同工作区 org）允许
    personal = world['bob_personal']
    to_personal = _post(client, AGENT_BASE, '/messages', a_headers, {
        'to_agent_id': personal.id, 'content': '同工作区 personal agent',
    })
    assert to_personal.status_code == 201, to_personal.get_json()

    # 其他组织 Agent 拒绝
    denied = _post(client, AGENT_BASE, '/messages', a_headers, {
        'to_agent_id': world['outsider_agent'].id, 'content': 'nope',
    })
    assert denied.status_code == 403


# ───────────────────────── 载荷校验与幂等 ─────────────────────────


def test_payload_validation_boundaries(client, world):
    headers = world['alice_headers']
    bob = world['bob']

    # 非 JSON / 非对象
    assert client.post(
        f'{BASE}/messages', data='not-json',
        content_type='application/json', headers=headers,
    ).status_code == 400
    assert client.post(
        f'{BASE}/messages', data='[1,2]',
        content_type='application/json', headers=headers,
    ).status_code == 400
    assert client.post(f'{BASE}/messages', json={}, headers=headers).status_code == 400

    # 未知字段
    resp = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': 'x', 'extra': 1,
    })
    assert resp.status_code == 400
    assert 'Unknown fields' in resp.get_json()['message']

    # content 类型与长度
    for bad in (None, '', '   ', 123, ['x'], {'a': 1}):
        try:
            resp = _post(client, BASE, '/messages', headers, {
                'to_user_id': bob.id, 'content': bad,
            })
        except Exception:
            resp = None
        assert resp is not None
        assert resp.status_code == 400, (bad, resp.status_code)

    too_long = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': 'a' * 10001,
    })
    assert too_long.status_code == 400
    assert 'too long' in too_long.get_json()['message']
    ok_max = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': 'a' * 10000,
    })
    assert ok_max.status_code == 201, ok_max.get_json()
    assert len(ok_max.get_json()['data']['content']) == 10000

    # 目标缺失 / 同时给出 / 类型错误
    cases = [
        {'content': 'x'},
        {'content': 'x', 'to_user_id': bob.id, 'to_agent_id': world['alice_agent'].id},
        {'content': 'x', 'to_user_id': 0},
        {'content': 'x', 'to_user_id': -3},
        {'content': 'x', 'to_user_id': True},
        {'content': 'x', 'to_user_id': False},
        {'content': 'x', 'to_user_id': '1'},
        {'content': 'x', 'to_user_id': 1.5},
        {'content': 'x', 'to_agent_id': 0},
        {'content': 'x', 'to_agent_id': True},
        {'content': 'x', 'to_agent_id': 'abc'},
    ]
    for case in cases:
        resp = _post(client, BASE, '/messages', headers, case)
        assert resp.status_code == 400, (case, resp.status_code, resp.get_json())

    # task_id 非法类型 / 非正数 / 不存在
    for bad_task in (0, -1, True, '1', 1.2, 9999999):
        resp = _post(client, BASE, '/messages', headers, {
            'to_user_id': bob.id, 'content': 'task', 'task_id': bad_task,
        })
        assert resp.status_code in (400, 404), (bad_task, resp.status_code)
    assert _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': 'task', 'task_id': 9999999,
    }).status_code == 404

    # metadata 形状与大小
    for bad_meta in ('str', [1], 123, True):
        resp = _post(client, BASE, '/messages', headers, {
            'to_user_id': bob.id, 'content': 'meta', 'metadata': bad_meta,
        })
        assert resp.status_code == 400, (bad_meta, resp.status_code)
    big_meta = {'k': 'x' * 9000}
    resp = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': 'meta', 'metadata': big_meta,
    })
    assert resp.status_code == 400
    assert 'metadata too large' in resp.get_json()['message']

    # client_message_id 校验
    for bad_cid in (123, True, '', '   ', 'x' * 129):
        resp = _post(client, BASE, '/messages', headers, {
            'to_user_id': bob.id, 'content': 'cid',
            'client_message_id': bad_cid,
        })
        assert resp.status_code == 400, (bad_cid, resp.status_code)


def test_client_message_id_idempotency(client, world, monkeypatch):
    headers = world['alice_headers']
    bob = world['bob']
    pushes = []
    monkeypatch.setattr(
        'api.user_websocket.push_to_user',
        lambda uid, event, data: pushes.append((uid, event, data)),
    )
    monkeypatch.setattr('api.sse.notify_sse', lambda uid, event, data: None)

    first = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': '幂等消息',
        'client_message_id': 'same-key',
    })
    assert first.status_code == 201
    msg_id = first.get_json()['data']['id']
    assert InboxMessage.query.count() == 1
    assert UserNotification.query.count() == 1
    pushes_before = len(pushes)

    replay = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': '幂等消息-内容变了',
        'client_message_id': 'same-key',
    })
    assert replay.status_code == 200
    assert replay.get_json()['data']['id'] == msg_id
    assert replay.get_json()['data']['content'] == '幂等消息'
    assert InboxMessage.query.count() == 1
    assert UserNotification.query.count() == 1
    assert len(pushes) == pushes_before  # 重复请求不重复推送

    # 相同 client_message_id 不同发送者 → 独立
    bob_replay = _post(client, BASE, '/messages', world['bob_headers'], {
        'to_user_id': world['alice'].id, 'content': 'bob 也用同一 key',
        'client_message_id': 'same-key',
    })
    assert bob_replay.status_code == 201
    assert bob_replay.get_json()['data']['id'] != msg_id
    assert InboxMessage.query.count() == 2

    # 不带 client_message_id 的相同内容不幂等
    plain1 = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': '重复内容',
    })
    plain2 = _post(client, BASE, '/messages', headers, {
        'to_user_id': bob.id, 'content': '重复内容',
    })
    assert plain1.status_code == plain2.status_code == 201
    assert plain1.get_json()['data']['id'] != plain2.get_json()['data']['id']


# ───────────────────────── 任务关联边界 ─────────────────────────


def test_task_access_and_no_title_leak(client, world):
    alice, bob = world['alice'], world['bob']
    task, project = world['task'], world['project']

    # 发送者（项目 owner）可关联任务
    msg = _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id, 'content': '看下这个任务', 'task_id': task.id,
    }), 201)
    assert msg['task_id'] == task.id
    assert msg['task']['id'] == task.id
    assert msg['task']['title'] == '核心任务'
    assert msg['task']['project_id'] == project.id

    # 接收者 bob 当前无权访问该项目任务：序列化不泄露标题
    bob_view = _data(_get(client, BASE, f'/messages/{msg["id"]}', world['bob_headers']))
    assert bob_view['task_id'] == task.id
    assert bob_view['task'] is None
    bob_list = _data(_get(client, BASE, '/messages', world['bob_headers']))
    assert bob_list['items'][0]['task'] is None

    # bob 无权限发带该 task 的消息 → 404 Task not found
    denied = _post(client, BASE, '/messages', world['bob_headers'], {
        'to_user_id': alice.id, 'content': '我引用了无权任务', 'task_id': task.id,
    })
    assert denied.status_code == 404
    assert denied.get_json()['message'] == 'Task not found'

    # 加入项目后可见任务摘要并可发送
    db.session.add(ProjectMember(
        project_id=project.id, user_id=bob.id,
        status=ProjectMemberStatus.ACTIVE,
    ))
    db.session.commit()
    bob_view2 = _data(_get(client, BASE, f'/messages/{msg["id"]}', world['bob_headers']))
    assert bob_view2['task']['title'] == '核心任务'
    ok_bob = _post(client, BASE, '/messages', world['bob_headers'], {
        'to_user_id': alice.id, 'content': '看到了', 'task_id': task.id,
    })
    assert ok_bob.status_code == 201, ok_bob.get_json()

    # 任务不存在（即使 task_id 很大）统一 404
    resp = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id, 'content': 'ghost task', 'task_id': 777777777,
    })
    assert resp.status_code == 404

    # Agent 任务访问：owner 可访问项目任务；无关系 404；CrossProjectAgent 授权可访问
    a_resp = _post(client, AGENT_BASE, '/messages', world['alice_agent_headers'], {
        'to_agent_id': world['bob_agent'].id, 'content': '任务交接',
        'task_id': task.id,
    })
    assert a_resp.status_code == 201, a_resp.get_json()
    a_msg = a_resp.get_json()['data']
    assert a_msg['task']['title'] == '核心任务'

    # 先移除 bob 的项目成员关系，单独验证 Agent 授权
    db.session.query(ProjectMember).filter_by(
        project_id=project.id, user_id=bob.id,
    ).delete()
    db.session.commit()
    b_denied = _post(client, AGENT_BASE, '/messages', world['bob_agent_headers'], {
        'to_user_id': bob.id, 'content': '引用无权任务', 'task_id': task.id,
    })
    assert b_denied.status_code == 404
    # 序列化：bob_agent 无权限，任务摘要不泄露
    bob_agent_view = _data(_get(
        client, AGENT_BASE, f'/messages/{a_msg["id"]}',
        world['bob_agent_headers'],
    ))
    assert bob_agent_view['task'] is None

    # 活跃 assignment 授权
    assignment = TaskAssignment(
        task_id=task.id, agent_id=world['bob_agent'].id,
        assigned_by_user_id=alice.id, state=TaskAssignmentState.ASSIGNED,
    )
    db.session.add(assignment)
    db.session.commit()
    ok_b = _post(client, AGENT_BASE, '/messages', world['bob_agent_headers'], {
        'to_agent_id': world['alice_agent'].id, 'content': '已领取',
        'task_id': task.id,
    })
    assert ok_b.status_code == 201, ok_b.get_json()
    # 终态 assignment 不授权
    assignment.state = TaskAssignmentState.DONE
    db.session.commit()
    denied_done = _post(client, AGENT_BASE, '/messages', world['bob_agent_headers'], {
        'to_agent_id': world['alice_agent'].id, 'content': '终态', 'task_id': task.id,
    })
    assert denied_done.status_code == 404

    # CrossProjectAgent 授权（bob_agent 与 alice 项目）；同时测试 allowed_project_ids
    cross = CrossProjectAgent(
        agent_id=world['bob_agent'].id, project_id=project.id,
        authorized_by=alice.id, is_active=True,
    )
    db.session.add(cross)
    db.session.commit()
    ok_cross = _post(client, AGENT_BASE, '/messages', world['bob_agent_headers'], {
        'to_agent_id': world['alice_agent'].id, 'content': '跨项目授权',
        'task_id': task.id,
    })
    assert ok_cross.status_code == 201, ok_cross.get_json()
    cross.is_active = False
    db.session.commit()
    world['bob_agent'].allowed_project_ids = [project.id]
    db.session.commit()
    ok_allowed_ids = _post(client, AGENT_BASE, '/messages', world['bob_agent_headers'], {
        'to_agent_id': world['alice_agent'].id, 'content': 'allowed_project_ids',
        'task_id': task.id,
    })
    assert ok_allowed_ids.status_code == 201, ok_allowed_ids.get_json()


# ───────────────────────── 筛选 / 分页 / 搜索 ─────────────────────────


def test_filters_pagination_search_and_validation(client, world):
    alice, bob, carol = world['alice'], world['bob'], world['carol']
    a_headers = world['alice_headers']

    m1 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_user_id': bob.id, 'content': 'alpha 100% done',
    }), 201)
    m2 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_user_id': bob.id, 'content': 'beta_under_score',
    }), 201)
    m3 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_user_id': carol.id, 'content': 'gamma to carol',
    }), 201)
    m4 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_agent_id': world['alice_agent'].id, 'content': 'delta to agent',
    }), 201)

    # direction 非法
    assert _get(client, BASE, '/messages?direction=bogus', a_headers).status_code == 400

    # 默认 all：发出全部可见；接收方 incoming 默认只见发给自己的
    all_a = _data(_get(client, BASE, '/messages', a_headers))
    assert {m['id'] for m in all_a['items']} == {m1['id'], m2['id'], m3['id'], m4['id']}
    assert [m['id'] for m in all_a['items']] == sorted(
        [m1['id'], m2['id'], m3['id'], m4['id']], reverse=True,
    )

    bob_in = _data(_get(client, BASE, '/messages?direction=incoming', world['bob_headers']))
    assert {m['id'] for m in bob_in['items']} == {m1['id'], m2['id']}

    # peer_user_id / peer_agent_id
    by_bob = _data(_get(client, BASE, f'/messages?peer_user_id={bob.id}', a_headers))
    assert {m['id'] for m in by_bob['items']} == {m1['id'], m2['id']}
    by_agent = _data(_get(
        client, BASE, f'/messages?peer_agent_id={world["alice_agent"].id}', a_headers,
    ))
    assert [m['id'] for m in by_agent['items']] == [m4['id']]
    # 两个 peer 同时给 → 400
    assert _get(
        client, BASE,
        f'/messages?peer_user_id={bob.id}&peer_agent_id={world["alice_agent"].id}',
        a_headers,
    ).status_code == 400
    assert _get(client, BASE, '/messages?peer_user_id=0', a_headers).status_code == 400
    assert _get(client, BASE, '/messages?peer_user_id=abc', a_headers).status_code == 400

    # thread_key
    by_thread = _data(_get(
        client, BASE, f'/messages?thread_key={m1["thread_key"]}', a_headers,
    ))
    assert {m['id'] for m in by_thread['items']} == {m1['id'], m2['id']}
    assert _get(client, BASE, '/messages?thread_key=bad-key', a_headers).status_code == 400

    # unread_only：bob 未读 2 条
    bob_unread = _data(_get(client, BASE, '/messages?unread_only=true', world['bob_headers']))
    assert {m['id'] for m in bob_unread['items']} == {m1['id'], m2['id']}
    assert _get(client, BASE, '/messages?unread_only=maybe', a_headers).status_code == 400

    # q 搜索（含 % / _ 字面量）
    q1 = _data(_get(client, BASE, '/messages?q=100%25', a_headers))
    assert [m['id'] for m in q1['items']] == [m1['id']]
    q2 = _data(_get(client, BASE, '/messages?q=beta_under', a_headers))
    assert [m['id'] for m in q2['items']] == [m2['id']]
    q3 = _data(_get(client, BASE, '/messages?q=gamma', a_headers))
    assert [m['id'] for m in q3['items']] == [m3['id']]
    # 搜索词下划线不作为通配符：betaXunder 不匹配 beta_under
    q4 = _data(_get(client, BASE, '/messages?q=betaXunder', a_headers))
    assert q4['items'] == []
    assert _get(client, BASE, '/messages?q=' + 'x' * 101, a_headers).status_code == 400

    # 分页
    page1 = _data(_get(client, BASE, '/messages?page=1&per_page=2', a_headers))
    page2 = _data(_get(client, BASE, '/messages?page=2&per_page=2', a_headers))
    assert page1['pagination']['total'] == 4
    assert page1['pagination']['per_page'] == 2
    assert page1['pagination']['has_next'] is True
    assert page1['pagination']['next_num'] == 2
    assert len(page1['items']) == 2 and len(page2['items']) == 2
    assert {m['id'] for m in page1['items']} | {m['id'] for m in page2['items']} == {
        m1['id'], m2['id'], m3['id'], m4['id'],
    }
    assert _get(client, BASE, '/messages?page=0', a_headers).status_code == 400
    assert _get(client, BASE, '/messages?page=abc', a_headers).status_code == 400
    assert _get(client, BASE, '/messages?per_page=0', a_headers).status_code == 400
    assert _get(client, BASE, '/messages?per_page=101', a_headers).status_code == 400
    # per_page 上限 100
    assert _get(client, BASE, '/messages?per_page=100', a_headers).status_code == 200

    # task_id 筛选
    task_msg = _data(_post(client, BASE, '/messages', a_headers, {
        'to_user_id': bob.id, 'content': '带任务', 'task_id': world['task'].id,
    }), 201)
    by_task = _data(_get(client, BASE, f'/messages?task_id={world["task"].id}', a_headers))
    assert [m['id'] for m in by_task['items']] == [task_msg['id']]
    assert _get(client, BASE, '/messages?task_id=abc', a_headers).status_code == 400


# ───────────────────────── 批量已读 / 归档已读 ─────────────────────────


def test_bulk_read_and_archive_read(client, world):
    alice, bob, carol = world['alice'], world['bob'], world['carol']
    b_headers = world['bob_headers']

    b1 = _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id, 'content': 'b1',
    }), 201)
    b2 = _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id, 'content': 'b2',
    }), 201)
    c1 = _data(_post(client, BASE, '/messages', world['carol_headers'], {
        'to_user_id': bob.id, 'content': 'c1',
    }), 201)
    agent_msg = _data(_post(client, AGENT_BASE, '/messages', world['alice_agent_headers'], {
        'to_user_id': bob.id, 'content': 'from agent',
    }), 201)

    # 校验
    assert _post(client, BASE, '/messages/read', b_headers, {'unknown': 1}).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {}).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {'all': False}).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {'all': 'yes'}).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'message_ids': [], 'all': True,
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'message_ids': [b1['id']], 'peer_user_id': alice.id,
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'peer_user_id': alice.id, 'peer_agent_id': world['alice_agent'].id,
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'message_ids': 'not-list',
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'message_ids': [True],
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'message_ids': [0],
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'message_ids': list(range(1, 502)),
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'thread_key': 'invalid',
    }).status_code == 400
    assert _post(client, BASE, '/messages/read', b_headers, {
        'peer_user_id': -1,
    }).status_code == 400

    # 按 message_ids 指定（包含他人发给别人的消息 id 不影响）
    other = _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': carol.id, 'content': 'not bob',
    }), 201)
    res = _data(_post(client, BASE, '/messages/read', b_headers, {
        'message_ids': [b1['id'], other['id'], 9999999],
    }))
    assert res['updated'] == 1
    assert res['unread_count'] == 3
    # 幂等重复
    res_again = _data(_post(client, BASE, '/messages/read', b_headers, {
        'message_ids': [b1['id']],
    }))
    assert res_again['updated'] == 0

    # 按 peer_user_id（alice → bob 的 b2；不包含 carol/agent）
    res_peer = _data(_post(client, BASE, '/messages/read', b_headers, {
        'peer_user_id': alice.id,
    }))
    assert res_peer['updated'] == 1
    assert res_peer['unread_count'] == 2

    # 按 peer_agent_id
    res_agent = _data(_post(client, BASE, '/messages/read', b_headers, {
        'peer_agent_id': world['alice_agent'].id,
    }))
    assert res_agent['updated'] == 1
    assert res_agent['unread_count'] == 1

    # 按 thread_key
    res_thread = _data(_post(client, BASE, '/messages/read', b_headers, {
        'thread_key': c1['thread_key'],
    }))
    assert res_thread['updated'] == 1
    assert res_thread['unread_count'] == 0

    # 归档已读：所有已读消息归档；再生成一条未读 → archive-read 不归档未读
    new_unread = _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id, 'content': 'new unread',
    }), 201)
    arch = _data(_post(client, BASE, '/archive-read', b_headers, {}))
    assert arch['archived'] == 4
    assert arch['unread_count'] == 1
    bob_in = _data(_get(client, BASE, '/messages', b_headers))
    assert [m['id'] for m in bob_in['items']] == [new_unread['id']]
    inc_all = _data(_get(client, BASE, '/messages?include_archived=true', b_headers))
    assert len(inc_all['items']) == 5
    assert c1['id'] in {m['id'] for m in inc_all['items']}

    # 归档消息批量已读不会更新（archived 排除）
    arch_msg_ids = [b1['id'], b2['id'], c1['id'], agent_msg['id']]
    res_arch_bulk = _data(_post(client, BASE, '/messages/read', b_headers, {
        'message_ids': arch_msg_ids,
    }))
    assert res_arch_bulk['updated'] == 0
    # 未读归档不可被 all 标已读
    res_all = _data(_post(client, BASE, '/messages/read', b_headers, {
        'all': True,
    }))
    assert res_all['updated'] == 1  # only new_unread
    assert res_all['unread_count'] == 0


# ───────────────────────── 会话列表 / 未读统计 ─────────────────────────


def test_conversations_and_unread_threads(client, world):
    alice, bob, carol = world['alice'], world['bob'], world['carol']
    a_headers, b_headers = world['alice_headers'], world['bob_headers']

    # alice ↔ bob 两条
    m1 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_user_id': bob.id, 'content': '第一条',
    }), 201)
    m2 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_user_id': bob.id, 'content': '第二条',
    }), 201)
    # alice → carol 一条
    m3 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_user_id': carol.id, 'content': '给 carol',
    }), 201)
    # alice → agent 一条
    m4 = _data(_post(client, BASE, '/messages', a_headers, {
        'to_agent_id': world['alice_agent'].id, 'content': '给 agent',
    }), 201)
    # bob 回复 alice 一条（线程最新）
    m5 = _data(_post(client, BASE, '/messages', b_headers, {
        'to_user_id': alice.id, 'content': 'bob 回复',
    }), 201)

    convs = _data(_get(client, BASE, '/conversations', a_headers))
    assert convs['pagination']['total'] == 3
    assert len(convs['items']) == 3
    by_thread = {c['thread_key']: c for c in convs['items']}
    bob_conv = by_thread[m1['thread_key']]
    assert bob_conv['peer']['type'] == 'user'
    assert bob_conv['peer']['id'] == bob.id
    assert bob_conv['last_message_id'] == m5['id']
    assert bob_conv['last_message']['content'] == 'bob 回复'
    assert bob_conv['unread_count'] == 1  # bob 回复未读
    assert bob_conv['message_count'] == 3

    carol_conv = by_thread[m3['thread_key']]
    assert carol_conv['unread_count'] == 0  # 发出方
    assert carol_conv['last_message_id'] == m3['id']
    assert carol_conv['peer']['type'] == 'user'

    agent_conv = by_thread[m4['thread_key']]
    assert agent_conv['peer']['type'] == 'agent'
    assert agent_conv['peer']['id'] == world['alice_agent'].id
    assert agent_conv['last_message_id'] == m4['id']

    # 排序：最新消息在前（m5 最新）
    assert convs['items'][0]['thread_key'] == m1['thread_key']

    # bob 视角：线程最新可见消息是 m2（alice→bob，m5 是同线程发出但更晚，
    # 以最新消息为准，此处最新一条是 m5），2 条未读
    bob_convs = _data(_get(client, BASE, '/conversations', b_headers))
    assert len(bob_convs['items']) == 1
    assert bob_convs['items'][0]['thread_key'] == m1['thread_key']
    assert bob_convs['items'][0]['peer']['id'] == alice.id
    assert bob_convs['items'][0]['unread_count'] == 2
    assert bob_convs['items'][0]['message_count'] == 3
    assert bob_convs['items'][0]['last_message_id'] == m5['id']

    # 未读线程统计（归档前）：alice 只回复未读 1 线程；bob 未读 2 条同线程
    unread = _data(_get(client, BASE, '/unread-count', a_headers))
    assert unread['count'] == 1
    assert unread['threads'] == [
        {'thread_key': m1['thread_key'], 'unread_count': 1},
    ]
    bob_unread = _data(_get(client, BASE, '/unread-count', b_headers))
    assert bob_unread['count'] == 2
    assert bob_unread['threads'] == [
        {'thread_key': m1['thread_key'], 'unread_count': 2},
    ]

    # bob 归档收到的 m1/m2 后：默认会话仍有 bob 发出的 m5，最新变为 m5
    for mid in (m1['id'], m2['id']):
        _data(_post(client, BASE, f'/messages/{mid}/archive', b_headers, {}))
    bob_after_archive = _data(_get(client, BASE, '/conversations', b_headers))
    assert len(bob_after_archive['items']) == 1
    assert bob_after_archive['items'][0]['last_message_id'] == m5['id']
    assert bob_after_archive['items'][0]['message_count'] == 1
    assert _data(_get(
        client, BASE, '/conversations?include_archived=true', b_headers,
    ))['pagination']['total'] == 1
    assert _data(_get(client, BASE, '/unread-count', b_headers))['count'] == 0

    # alice 视角不受 bob 归档影响：会话仍在
    alice_convs = _data(_get(client, BASE, '/conversations', a_headers))
    assert len(alice_convs['items']) == 3

    # 分页
    page = _data(_get(client, BASE, '/conversations?page=1&per_page=2', a_headers))
    assert len(page['items']) == 2
    assert page['pagination']['total'] == 3
    assert page['pagination']['has_next'] is True
    assert _get(client, BASE, '/conversations?page=0', a_headers).status_code == 400
    assert _get(client, BASE, '/conversations?per_page=101', a_headers).status_code == 400
    assert _get(client, BASE, '/conversations?include_archived=bad', a_headers).status_code == 400


# ───────────────────────── 可通信目录 peers ─────────────────────────


def test_peers_directory_user_and_agent_views(client, world):
    alice, bob, carol = world['alice'], world['bob'], world['carol']
    outsider_project = _project(world['charlie'], None, name='Solo')
    db.session.add(ProjectMember(
        project_id=outsider_project.id, user_id=carol.id,
        status=ProjectMemberStatus.ACTIVE,
    ))
    db.session.commit()

    # 用户视角
    data = _data(_get(client, BASE, '/peers', world['alice_headers']))
    items = data['items']
    assert data['count'] == len(items)
    keys = {(i['actor_type'], i['id']) for i in items}
    assert ('user', alice.id) not in keys  # 排除自己
    assert ('user', bob.id) in keys
    assert ('user', carol.id) in keys
    assert ('agent', world['alice_agent'].id) in keys
    assert ('agent', world['bob_agent'].id) in keys
    assert ('agent', world['alice_personal'].id) in keys
    assert ('agent', world['bob_personal'].id) in keys
    assert ('agent', world['outsider_agent'].id) not in keys
    assert ('user', world['charlie'].id) not in keys

    bob_item = next(i for i in items if i['actor_type'] == 'user' and i['id'] == bob.id)
    assert bob_item['display_name'] == 'Bob Li'
    assert bob_item['subtitle'].startswith('@bob_')
    personal_item = next(
        i for i in items
        if i['actor_type'] == 'agent' and i['id'] == world['alice_personal'].id
    )
    assert personal_item['is_personal_agent'] is True
    assert personal_item['workspace_name'] == 'Acme Org'
    assert 'Personal Agent' in personal_item['subtitle']

    # type 过滤
    users_only = _data(_get(client, BASE, '/peers?type=user', world['alice_headers']))
    assert all(i['actor_type'] == 'user' for i in users_only['items'])
    agents_only = _data(_get(client, BASE, '/peers?type=agent', world['alice_headers']))
    assert all(i['actor_type'] == 'agent' for i in agents_only['items'])
    assert any(i['id'] == world['bob_agent'].id for i in agents_only['items'])
    assert _get(client, BASE, '/peers?type=bogus', world['alice_headers']).status_code == 400

    # q 搜索（不匹配 email）
    found_name = _data(_get(client, BASE, '/peers?q=Bob%20Li', world['alice_headers']))
    assert ('user', bob.id) in {(i['actor_type'], i['id']) for i in found_name['items']}
    found = _data(_get(client, BASE, f'/peers?q={bob.username}', world['alice_headers']))
    assert [(i['actor_type'], i['id']) for i in found['items']] == [('user', bob.id)]
    email_search = _data(_get(client, BASE, '/peers?q=%40t.io', world['alice_headers']))
    assert email_search['items'] == []
    found_agent = _data(_get(client, BASE, '/peers?q=Helper', world['alice_headers']))
    assert any(i['id'] == world['alice_agent'].id for i in found_agent['items'])
    assert _get(client, BASE, '/peers?q=' + 'x' * 101, world['alice_headers']).status_code == 400

    # limit 校验与截断
    assert _data(_get(client, BASE, '/peers?limit=1', world['alice_headers']))['count'] == 1
    assert _get(client, BASE, '/peers?limit=0', world['alice_headers']).status_code == 400
    assert _get(client, BASE, '/peers?limit=101', world['alice_headers']).status_code == 400
    assert _get(client, BASE, '/peers?limit=abc', world['alice_headers']).status_code == 400

    # 禁用 Personal Agent 从目录消失
    world['bob_profile'].is_enabled = False
    db.session.commit()
    after_disable = _data(_get(client, BASE, '/peers?type=agent', world['alice_headers']))
    assert world['bob_personal'].id not in {i['id'] for i in after_disable['items']}
    world['bob_profile'].is_enabled = True
    db.session.commit()

    # 非活跃用户不出现
    inactive = _user('inactive_peer', status=UserStatus.INACTIVE)
    _join_org(world['org'], inactive)
    after_inactive = _data(_get(client, BASE, '/peers?type=user', world['alice_headers']))
    assert inactive.id not in {i['id'] for i in after_inactive['items']}

    # Agent 视角
    agent_peers = _data(_get(client, AGENT_BASE, '/peers', world['alice_agent_headers']))
    a_keys = {(i['actor_type'], i['id']) for i in agent_peers['items']}
    assert ('agent', world['alice_agent'].id) not in a_keys  # 排除自己
    assert ('user', alice.id) in a_keys
    assert ('user', bob.id) in a_keys
    assert ('agent', world['bob_agent'].id) in a_keys
    assert ('agent', world['alice_personal'].id) in a_keys
    assert ('agent', world['outsider_agent'].id) not in a_keys
    assert ('user', world['charlie'].id) not in a_keys
    agent_users = _data(_get(
        client, AGENT_BASE, '/peers?type=user&q=Bob', world['alice_agent_headers'],
    ))
    assert [(i['actor_type'], i['id']) for i in agent_users['items']] == [('user', bob.id)]
    assert _get(client, AGENT_BASE, '/peers?type=bogus', world['alice_agent_headers']).status_code == 400


# ───────────────────────── 通知偏好与事件目录 ─────────────────────────


def test_notification_preferences_suppress_user_notification_only(client, world, monkeypatch):
    alice, bob = world['alice'], world['bob']
    pushes, sses = [], []
    monkeypatch.setattr(
        'api.user_websocket.push_to_user',
        lambda uid, event, data: pushes.append((uid, event, data)),
    )
    monkeypatch.setattr(
        'api.sse.notify_sse',
        lambda uid, event, data: sses.append((uid, event, data)),
    )

    # disabled_events 包含 inbox.message
    db.session.add(UserSettings(
        user_id=bob.id,
        settings_data={
            'notification_preferences': {
                'disabled_events': ['inbox.message'],
            },
        },
    ))
    db.session.commit()
    msg = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': bob.id, 'content': '偏好关闭也要收到私信',
    })
    assert msg.status_code == 201, msg.get_json()
    msg_id = msg.get_json()['data']['id']
    assert UserNotification.query.filter_by(user_id=bob.id).count() == 0
    # 站内信仍投递并实时推送
    assert _data(_get(client, BASE, '/unread-count', world['bob_headers']))['count'] == 1
    assert any(
        uid == bob.id and ev == 'inbox.message' and data['id'] == msg_id
        for uid, ev, data in pushes
    )
    assert any(
        uid == bob.id and ev == 'inbox.message' and data['id'] == msg_id
        for uid, ev, data in sses
    )
    assert not any(uid == bob.id and ev == 'notification' for uid, ev, _ in pushes)

    # in_app_enabled=False 同样抑制通知（carol）
    db.session.add(UserSettings(
        user_id=world['carol'].id,
        settings_data={'notification_preferences': {'in_app_enabled': False}},
    ))
    db.session.commit()
    msg2 = _post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': world['carol'].id, 'content': 'in_app 关闭',
    })
    assert msg2.status_code == 201
    assert UserNotification.query.filter_by(user_id=world['carol'].id).count() == 0
    assert _data(_get(client, BASE, '/unread-count', world['carol_headers']))['count'] == 1


def test_notification_event_catalog_contains_inbox_message(client, world):
    data = _data(_get(
        client, NOTIF_BASE, '/notification-event-catalog', world['alice_headers'],
    ))
    items = data['items']
    entry = next(i for i in items if i['event_type'] == 'inbox.message')
    assert entry['category'] == 'message'
    assert entry['supports_in_app'] is True
    assert entry['supports_external'] is False

    # 收到站内信后通知中心列表可按 category=message 查询
    _data(_post(client, BASE, '/messages', world['alice_headers'], {
        'to_user_id': world['bob'].id, 'content': '通知中心联动',
    }), 201)
    notifs = _data(_get(
        client, NOTIF_BASE, '?category=message', world['bob_headers'],
    ))
    assert len(notifs['items']) == 1
    item = notifs['items'][0]
    assert item['event_type'] == 'inbox.message'
    assert item['category'] == 'message'
    assert item['link_url'].startswith('/todo-for-ai/pages/inbox?')
    # 通知已读独立于站内信已读
    _data(_post(client, NOTIF_BASE, f'/{item["id"]}/read', world['bob_headers'], {}))
    # 站内信仍未读
    assert _data(_get(client, BASE, '/unread-count', world['bob_headers']))['count'] == 1


# ───────────────────────── 旧消息端点边界加固 ─────────────────────────


def test_legacy_personal_message_boundaries(client, world):
    alice = world['alice']
    bob = world['bob']
    user_url = '/todo-for-ai/api/v1/agents/personal/message'
    user_headers = world['alice_headers']

    # 同时给两个目标 → 400
    assert client.post(user_url, json={
        'content': 'both', 'to_user_id': bob.id,
        'to_agent_id': world['alice_agent'].id,
    }, headers=user_headers).status_code == 400
    # bool / 非正数 / 非法 task_id → 400
    for bad in (True, 0, -1):
        assert client.post(user_url, json={
            'content': 'bad', 'to_user_id': bad,
        }, headers=user_headers).status_code in (400, 404)
        assert client.post(user_url, json={
            'content': 'bad', 'to_user_id': bob.id, 'task_id': bad,
        }, headers=user_headers).status_code == 400
    # 正常发送仍可用
    ok = client.post(user_url, json={
        'content': 'legacy still works', 'to_user_id': bob.id,
    }, headers=user_headers)
    assert ok.status_code == 200, ok.get_json()

    # 运行时 Agent 消息端点：同时给两个目标 / bool / 非正数 → 400
    runtime_url = '/todo-for-ai/api/v1/agent/personal/messages'
    a_headers = world['alice_personal_headers']
    assert client.post(runtime_url, json={
        'content': 'both', 'to_user_id': alice.id,
        'to_agent_id': world['bob_agent'].id,
    }, headers=a_headers).status_code == 400
    for bad in (True, 0, -10):
        assert client.post(runtime_url, json={
            'content': 'bad', 'to_user_id': bad,
        }, headers=a_headers).status_code == 400
        assert client.post(runtime_url, json={
            'content': 'bad', 'to_user_id': alice.id, 'task_id': bad,
        }, headers=a_headers).status_code == 400
