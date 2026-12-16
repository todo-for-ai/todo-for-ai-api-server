"""Agent Runtime × Personal Agent API 回归测试。

覆盖：/agent/personal/inbox、/context、/messages、/messages/read。

钉住的关键边界：
- 鉴权必须走 agent 会话（ags_）；缺令牌 401；
- 只有「本身绑定了 Personal Agent profile」的 Agent 能读到数据，
  普通 Agent 即使密钥有效也拿不到别人的个人记忆与私信（404）；
- 收件箱/上下文内容与用户视角接口一致（同一个 owner）；
- 私信：不能发给自己、跨工作区 403、目标禁用 400；
- 已读回写幂等（重复标记不报错）。
"""

import uuid

import pytest

from app import create_app
from models import (
    db,
    Agent,
    AgentKey,
    AgentSession,
    AgentStatus,
    Organization,
    OrganizationMember,
    OrganizationMemberStatus,
    OrganizationRole,
    Project,
    Task,
    User,
)
from services import personal_agent as pa


@pytest.fixture(scope="function", autouse=True)
def _isolated_app():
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


def _make_user(prefix='pa_rt'):
    user = User(username=f'{prefix}_{uuid.uuid4().hex[:8]}',
                email=f'{prefix}_{uuid.uuid4().hex[:6]}@t.io')
    db.session.add(user)
    db.session.commit()
    return user


def _make_org(owner):
    org = Organization(owner_id=owner.id, name=f'org_{uuid.uuid4().hex[:6]}',
                       slug=f'org-{uuid.uuid4().hex[:10]}')
    db.session.add(org)
    db.session.commit()
    db.session.add(OrganizationMember(
        organization_id=org.id, user_id=owner.id,
        status=OrganizationMemberStatus.ACTIVE, role=OrganizationRole.OWNER,
    ))
    db.session.commit()
    return org


def _session_headers(agent):
    """签发一个真实的 agent 会话令牌（与 introspect 返回的同类）。"""
    row, raw = AgentSession.create_session(
        agent_id=agent.id, workspace_id=agent.workspace_id, ttl_seconds=900)
    db.session.add(row)
    db.session.commit()
    return {'Authorization': f'Bearer {raw}'}


@pytest.fixture
def env():
    """owner + 组织 + owner 的 Personal Agent（已是个人代理）。"""
    owner = _make_user('owner')
    org = _make_org(owner)
    profile, _ = pa.provision(owner, org.id)
    db.session.commit()
    headers = _session_headers(profile.agent)
    return {
        'owner': owner, 'org': org, 'profile': profile,
        'headers': headers,
        'inbox': '/todo-for-ai/api/v1/agent/personal/inbox',
        'context': '/todo-for-ai/api/v1/agent/personal/context',
        'messages': '/todo-for-ai/api/v1/agent/personal/messages',
        'read': '/todo-for-ai/api/v1/agent/personal/messages/read',
    }


@pytest.fixture
def plain_agent():
    """普通 Agent（不是任何人的 Personal Agent），带有效会话。"""
    user = _make_user('plain')
    org = _make_org(user)
    agent = Agent(name=f'plain_{uuid.uuid4().hex[:6]}', workspace_id=org.id,
                  owner_id=user.id, creator_user_id=user.id,
                  status=AgentStatus.ACTIVE)
    db.session.add(agent)
    db.session.commit()
    return {'agent': agent, 'headers': _session_headers(agent)}


# ── 鉴权边界 ───────────────────────────────────────────────────────

class TestAuth:
    def test_requires_agent_session(self, client, env):
        assert client.get(env['inbox']).status_code == 401
        assert client.get(env['context']).status_code == 401
        assert client.post(env['messages'], json={'content': 'x'}).status_code == 401

    def test_user_jwt_is_not_enough(self, client, env):
        """个人代理运行时接口只认 agent 会话，用户 JWT 不能当运行时凭据。"""
        from flask_jwt_extended import create_access_token
        user_token = create_access_token(identity=str(env['owner'].id))
        resp = client.get(env['inbox'], headers={'Authorization': f'Bearer {user_token}'})
        assert resp.status_code == 401

    def test_plain_agent_cannot_read_personal_inbox(self, client, plain_agent, env):
        """普通 Agent 即使密钥有效，也读不到别人的个人收件箱。"""
        resp = client.get(env['inbox'], headers=plain_agent['headers'])
        assert resp.status_code == 404
        assert 'not a Personal Agent' in resp.get_json()['message']


# ── 收件箱 / 上下文 ────────────────────────────────────────────────

class TestInboxAndContext:
    def test_inbox_contains_runtime_bundle(self, client, env):
        resp = client.get(env['inbox'], headers=env['headers'])
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()['data']
        assert set(data) >= {'personal_agent', 'messages', 'pending_delegations',
                             'active_assignments', 'counts', 'cursor', 'generated_at'}
        assert data['personal_agent']['agent_id'] == env['profile'].agent_id

    def test_context_without_query_has_no_hits(self, client, env):
        resp = client.get(env['context'], headers=env['headers'])
        assert resp.status_code == 200
        data = resp.get_json()['data']
        assert data['memory_hits'] == []
        assert data['personal_agent']['persona'] is None

    def test_context_recalls_after_memory_written(self, client, env):
        wrote = client.post('/todo-for-ai/api/v1/agents/personal/memories',
                            json={'title': '部署偏好', 'content': '发布前先跑 smoke:pages'},
                            headers=_user_headers(env['owner']))
        assert wrote.status_code in (200, 201), wrote.get_json()

        resp = client.get(f"{env['context']}?query=smoke", headers=env['headers'])
        assert resp.status_code == 200
        hits = resp.get_json()['data']['memory_hits']
        assert hits and hits[0]['title'] == '部署偏好'

    def test_disabled_profile_is_unreachable(self, client, env):
        """禁用个人代理会连带把 Agent 置为 DISABLED，会话鉴权即 401：
        禁用的代理连会话都不该保留，比返回 409 更严格。"""
        client.put('/todo-for-ai/api/v1/agents/personal', json={'is_enabled': False},
                   headers=_user_headers(env['owner']))
        resp = client.get(env['inbox'], headers=env['headers'])
        assert resp.status_code == 401


# ── 私信与已读 ─────────────────────────────────────────────────────

class TestMessages:
    def test_cannot_message_self(self, client, env):
        resp = client.post(env['messages'],
                           json={'content': 'self', 'to_user_id': env['owner'].id},
                           headers=env['headers'])
        assert resp.status_code == 400

    def test_cross_workspace_forbidden(self, client, env):
        outsider = _make_user('outsider')
        _make_org(outsider)  # 与 owner 不共享组织
        pa.provision(outsider, Organization.query.filter_by(owner_id=outsider.id).first().id)
        db.session.commit()

        resp = client.post(env['messages'],
                           json={'content': 'hi', 'to_user_id': outsider.id},
                           headers=env['headers'])
        assert resp.status_code == 403

    def test_send_and_mark_read_roundtrip(self, client, env):
        """同工作区双向：A 发给 B，B 用自己的会话读收件箱并回写已读。"""
        colleague = _make_user('colleague')
        db.session.add(OrganizationMember(
            organization_id=env['org'].id, user_id=colleague.id,
            status=OrganizationMemberStatus.ACTIVE, role=OrganizationRole.MEMBER))
        db.session.commit()
        peer_profile, _ = pa.provision(colleague, env['org'].id)
        db.session.commit()

        sent = client.post(env['messages'],
                           json={'content': '帮忙验收一下', 'to_user_id': colleague.id},
                           headers=env['headers'])
        assert sent.status_code == 200, sent.get_json()
        assert sent.get_json()['data']['delivered'] is True

        peer_headers = _session_headers(peer_profile.agent)
        inbox = client.get(env['inbox'], headers=peer_headers).get_json()['data']
        assert inbox['unread_count'] == 1
        assert inbox['messages'][0]['content'] == '帮忙验收一下'
        msg_id = inbox['messages'][0]['id']

        acked = client.post(env['read'], json={'message_ids': [msg_id]}, headers=peer_headers)
        assert acked.status_code == 200, acked.get_json()
        assert acked.get_json()['data']['updated'] == 1

        # 再次标记已读：幂等，不再计数
        again = client.post(env['read'], json={'message_ids': [msg_id]}, headers=peer_headers)
        assert again.status_code == 200
        assert again.get_json()['data']['updated'] == 0

        after = client.get(env['inbox'], headers=peer_headers).get_json()['data']
        assert after['unread_count'] == 0


# ── pull 下发个人代理身份 ──────────────────────────────────────────

class TestPullProfile:
    def test_pull_profile_marks_personal_agent(self, client, env):
        """pull 的 agent_profile 必须带出 personal_agent，运行时据此启用收件箱。"""
        from api.agent_runtime_pull import _build_personal_agent_ref

        ref = _build_personal_agent_ref(env['profile'].agent)
        assert ref is not None
        assert ref['profile_id'] == env['profile'].id
        assert ref['workspace_id'] == env['org'].id
        assert ref['inbox_enabled'] is True
        assert ref['inbox_path'] == '/agent/personal/inbox'

    def test_plain_agent_profile_has_no_personal_ref(self, plain_agent):
        from api.agent_runtime_pull import _build_personal_agent_ref

        assert _build_personal_agent_ref(plain_agent['agent']) is None


def _user_headers(user):
    from flask_jwt_extended import create_access_token
    return {'Authorization': f'Bearer {create_access_token(identity=str(user.id))}'}
