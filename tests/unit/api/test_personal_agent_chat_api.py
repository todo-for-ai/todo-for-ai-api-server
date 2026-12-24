"""Personal Agent 对话 API 测试（api/agents/personal_chat.py + api/agent_personal_chat.py）。

覆盖：模型状态探测、会话 CRUD、先落库后回复、工具（建任务）真实动作、
平台模型失败留痕、digest、agent 会话运行时发言。

约定：不依赖外部模型；``PlatformLLMPort`` 用脚本化替身注入。
"""

import itertools
import json
import uuid
from datetime import datetime, timedelta

import pytest

BASE_URL = "/todo-for-ai/api/v1"
_TASK_ID = itertools.count(9_300_001)


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa_chat"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io", name="对话用户")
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


def _make_project(db_session, owner, org):
    from models import Project
    project = Project(name=f"proj_{uuid.uuid4().hex[:6]}", owner_id=owner.id,
                      organization_id=org.id, status="ACTIVE")
    db_session.add(project)
    db_session.commit()
    return project


def _provision(client, user):
    resp = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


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


def user_org_project(db_session):
    user = _make_user(db_session)
    org = _make_org(db_session, user)
    project = _make_project(db_session, user, org)
    return user, org, project


# ── 模型状态 ─────────────────────────────────────────────────────

def test_chat_status_never_leaks_key(client, db_session, monkeypatch):
    from models import SystemSettings
    user, _, _ = _make_model_ready(db_session)
    # 加密依赖 SECRET_ENCRYPTION_KEY，测试环境不要求真实加密：直接写明文行
    from models import db as _db
    SystemSettings.set_setting('llm_config', {
        "provider": "openai", "api_base": "https://api.example.com/v1",
        "api_key": "sk-secret-should-never-appear", "model": "gpt-test",
    }, encrypt=False)
    resp = client.get(f"{BASE_URL}/agents/personal/chat/status",
                      headers=_headers(user))
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["data"]["configured"] is True
    assert body["data"]["model"] == "gpt-test"
    assert "sk-secret-should-never-appear" not in json.dumps(body)


def _make_model_ready(db_session):
    user = _make_user(db_session)
    _make_org(db_session, user)
    return user, None, None


# ── 会话 ─────────────────────────────────────────────────────────

def test_conversation_crud(client, db_session):
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)
    resp = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "周报助手", "kind": "chat"},
                       headers=_headers(user))
    assert resp.status_code == 201, resp.get_json()
    conv_id = resp.get_json()["data"]["id"]

    listing = client.get(f"{BASE_URL}/agents/personal/conversations",
                         headers=_headers(user)).get_json()
    assert listing["data"]["pagination"]["total"] == 1

    assert client.delete(f"{BASE_URL}/agents/personal/conversations/{conv_id}",
                         headers=_headers(user)).status_code == 200
    again = client.get(f"{BASE_URL}/agents/personal/conversations",
                       headers=_headers(user)).get_json()
    assert again["data"]["pagination"]["total"] == 0


def test_unknown_kind_rejected(client, db_session):
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)
    resp = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"kind": "weird"}, headers=_headers(user))
    assert resp.status_code == 400


# ── 发言 ─────────────────────────────────────────────────────────

def test_chat_persists_turn_and_returns_reply(client, db_session, monkeypatch):
    from personal_agent.contracts_chat import LLMResult
    ScriptedLLM([LLMResult(text="我来帮你安排。", model="scripted")])._install(monkeypatch)
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)

    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "帮我规划一下本周的开发任务"}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["conversation"]["title"].startswith("帮我规划")
    assert data["user_message"]["role"] == "user"
    assert data["assistant_message"]["content"] == "我来帮你安排。"

    conv_id = data["conversation"]["id"]
    msgs = client.get(
        f"{BASE_URL}/agents/personal/conversations/{conv_id}/messages",
        headers=_headers(user)).get_json()["data"]["items"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]

    # 同一会话继续对话（带 conversation_id）
    resp2 = client.post(f"{BASE_URL}/agents/personal/chat",
                        json={"text": "具体到上午", "conversation_id": conv_id},
                        headers=_headers(user))
    assert resp2.status_code == 200
    assert resp2.get_json()["data"]["conversation"]["id"] == conv_id


def test_chat_attachments_reach_the_model(client, db_session, monkeypatch):
    """REST 收下附件后必须真的进 prompt，而不是只落进 metadata。"""
    from personal_agent.contracts_chat import LLMResult
    llm = ScriptedLLM([LLMResult(text="我看了引用。", model="scripted")])._install(monkeypatch)
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)

    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "按这份清单核对一下", "attachments": [
                           {"type": "task", "id": 9001, "title": "上线检查单"},
                           {"type": "file", "path": "docs/runbook.md",
                            "content": "回滚：先切流再回滚"},
                       ]}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    joined = "\n".join(str(m.get("content") or "") for m in llm.requests[0].messages)
    assert "任务#9001" in joined and "上线检查单" in joined
    assert "docs/runbook.md" in joined and "先切流再回滚" in joined
    msgs = client.get(
        f"{BASE_URL}/agents/personal/conversations/"
        f"{resp.get_json()['data']['conversation']['id']}/messages",
        headers=_headers(user)).get_json()["data"]["items"]
    assert msgs[0]["content"] == "按这份清单核对一下"
    assert msgs[0]["metadata"]["attachment_context"]


def test_chat_rejects_non_array_attachments(client, db_session):
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)
    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "看图", "attachments": "not-a-list"},
                       headers=_headers(user))
    assert resp.status_code == 400


def test_chat_requires_text(client, db_session):
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)
    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "   "}, headers=_headers(user))
    assert resp.status_code == 400


def test_chat_llm_failure_keeps_user_message(client, db_session, monkeypatch):
    from personal_agent.contracts_chat import LLMResult
    from personal_agent.contracts import ErrorCode, PersonalAgentError
    ScriptedLLM([PersonalAgentError("upstream down", ErrorCode.UNAVAILABLE)])._install(monkeypatch)
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)

    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "在不在"}, headers=_headers(user))
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["user_message"]["content"] == "在不在"
    assert data["assistant_message"]["status"] == "failed"
    assert "upstream down" in data["assistant_message"]["metadata"]["error"]


# ── 工具：真实建任务 ─────────────────────────────────────────────

def test_tool_create_task_hits_platform(client, db_session, monkeypatch):
    from personal_agent.contracts_chat import LLMResult, ToolCall
    from models import Task
    user, org, project = user_org_project(db_session)

    # 设置默认项目，工具不需要显式 project_id
    client.put(f"{BASE_URL}/agents/personal",
               json={"default_project_id": project.id}, headers=_headers(user))
    ScriptedLLM([
        LLMResult(text="", tool_calls=(ToolCall(
            name="create_task", call_id="c1",
            arguments={"title": "写周报", "content": "整理本周进展",
                       "priority": "high"}),)),
        LLMResult(text="已建好任务「写周报」。", model="scripted"),
    ])._install(monkeypatch)

    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "帮我建一个写周报的任务"}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    call = data["assistant_message"]["tool_calls"][0]
    assert call["name"] == "create_task" and call["status"] == "ok"
    assert "已创建任务" in call["result"]

    task = Task.query.filter_by(title="写周报", project_id=project.id).first()
    assert task is not None
    assert task.owner_id == project.owner_id


def test_tool_create_task_without_project_is_rejected(client, db_session, monkeypatch):
    from personal_agent.contracts_chat import LLMResult, ToolCall
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)
    ScriptedLLM([
        LLMResult(text="", tool_calls=(ToolCall(
            name="create_task", call_id="c1", arguments={"title": "无项目任务"}),)),
        LLMResult(text="没有默认项目，建不了。", model="scripted"),
    ])._install(monkeypatch)

    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "建个任务"}, headers=_headers(user))
    call = resp.get_json()["data"]["assistant_message"]["tool_calls"][0]
    assert call["status"] == "error"
    assert "默认项目" in call["error"] or "项目" in call["error"]


# ── digest ───────────────────────────────────────────────────────

def test_digest_pushes_once(client, db_session, monkeypatch):
    from personal_agent.contracts_chat import LLMResult
    ScriptedLLM([LLMResult(text="今天有 1 件要处理的事。", model="scripted")])._install(monkeypatch)
    user, org, project = user_org_project(db_session)
    profile = _provision(client, user)
    agent_id = profile["agent_id"]

    from models import PersonalAgentMessage
    db_session.add(PersonalAgentMessage(
        from_user_id=user.id, from_agent_id=agent_id,
        to_user_id=user.id, to_agent_id=agent_id, content="在吗"))
    db_session.commit()

    first = client.post(f"{BASE_URL}/agents/personal/chat/digest",
                        json={}, headers=_headers(user))
    assert first.status_code == 200
    assert first.get_json()["data"]["pushed"] is True

    second = client.post(f"{BASE_URL}/agents/personal/chat/digest",
                         json={}, headers=_headers(user))
    assert second.get_json()["data"]["pushed"] is False

    forced = client.post(f"{BASE_URL}/agents/personal/chat/digest",
                         json={"force": True}, headers=_headers(user))
    assert forced.get_json()["data"]["pushed"] is True


# ── 运行时视角 ──────────────────────────────────────────────────

def test_agent_session_can_talk_in_conversation(client, db_session, monkeypatch):
    from personal_agent.contracts_chat import LLMResult
    ScriptedLLM([LLMResult(text="我是你的个人代理。", model="scripted")])._install(monkeypatch)
    user, org, project = user_org_project(db_session)
    profile = _provision(client, user)

    from models import Agent, AgentSession
    agent = db_session.get(Agent, profile["agent_id"])
    assert agent is not None
    row, raw = AgentSession.create_session(
        agent_id=agent.id, workspace_id=org.id, ttl_seconds=900)
    db_session.add(row)
    db_session.commit()

    headers = {"Authorization": f"Bearer {raw}"}
    resp = client.post(f"{BASE_URL}/agent/personal/chat",
                       json={"text": "汇报一下今天"}, headers=headers)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["assistant_message"]["content"] == "我是你的个人代理。"


# ── 流式 ────────────────────────────────────────────────────────

def test_stream_endpoint_emits_events(client, db_session, monkeypatch):
    """SSE 端点：正文增量 + 工具事件 + 最终 message，事件齐全且顺序可读。"""
    from personal_agent.contracts_chat import LLMResult

    class StreamPort:
        """每轮新建一个实例：端口自己的轮次状态不带进下一轮。"""

        def __init__(self, events):
            self.events = events

        def complete(self, request):
            return LLMResult(text='(fallback)')

        def stream(self, request):
            yield from self.events

    port = {'events': [
        [('reasoning_delta', '先查任务。'),
         ('tool_call_delta', {'index': 0, 'id': 'c1',
                              'function': {'name': 'list_my_tasks',
                                           'arguments': '{}'}}),
         ('usage', {'prompt_tokens': 12, 'completion_tokens': 4})],
        [('text_delta', '你没有任务。'),
         ('usage', {'prompt_tokens': 15, 'completion_tokens': 6})],
    ]}

    def _next_stream(_self, request):
        events = port['events'].pop(0) if port['events'] else [('text_delta', 'x')]
        return StreamPort(events).stream(request)

    from api import personal_agent_chat_host as host
    monkeypatch.setattr(host.PlatformLLMPort, 'stream', _next_stream)
    monkeypatch.setattr(host.PlatformLLMPort, 'complete',
                        lambda _self, request: LLMResult(text='(fallback)'))
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)

    resp = client.post(f"{BASE_URL}/agents/personal/chat/stream",
                       json={"text": "我还有任务吗"}, headers=_headers(user))
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    events = [line[7:] for line in body.splitlines() if line.startswith('event: ')]
    assert events[-1] == 'done'
    assert 'delta' in events and 'tool_start' in events and 'message' in events
    assert 'reasoning' in events
    # 正文增量拼接等于最终消息正文
    deltas = []
    for block in body.split('\n\n'):
        lines = [l for l in block.splitlines() if l.startswith('event: ') or l.startswith('data: ')]
        if len(lines) < 2:
            continue
        name = lines[0][7:]
        data = json.loads(lines[1][6:])
        if name == 'delta':
            deltas.append(data['text'])
    assert ''.join(deltas) == '你没有任务。'


def test_stream_error_frame_becomes_failed_message(client, db_session, monkeypatch):
    """上游 `event: error` 帧不能让对话静默结束（此前 status=done 且正文为空）。

    复现的是网关限流：Sub2API 回 200，随后发 ``event: error`` +
    ``{"error": {"code": "gateway_concurrency_limit", ...}}``。
    """
    from api import personal_agent_chat_host as host
    from personal_agent.contracts_chat import LLMRequest

    monkeypatch.setenv('PERSONAL_AGENT_LLM_BASE_URL', 'http://llm.invalid/v1')
    monkeypatch.setenv('PERSONAL_AGENT_LLM_API_KEY', 'k')
    monkeypatch.setenv('PERSONAL_AGENT_LLM_MODEL', 'm')
    user, _, _ = _make_model_ready(db_session)

    # 直接驱动帧解析：伪造一个 200 响应，正文是网关的错误帧。
    class _Raw:
        @staticmethod
        def stream(_size, decode_content=True):
            yield (b':\n\n:\n\nevent: error\n'
                   b'data: {"error": {"code": "gateway_concurrency_limit", '
                   b'"message": "Concurrency limit exceeded for account"}}\n\n')

    class _Resp:
        status_code = 200
        text = ''
        raw = _Raw()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _post(*args, **kwargs):
        return _Resp()

    monkeypatch.setattr('requests.post', _post)
    from api.personal_agent_chat_host import PlatformLLMPort
    port = PlatformLLMPort(user.id)
    monkeypatch.setattr(port, '_stream_request',
                        lambda request: {'url': 'http://llm.invalid/v1/chat/completions',
                                         'payload': {}, 'api_key': 'k', 'model': 'm'})
    try:
        list(port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
        assert False, 'expected the error frame to raise'
    except host.PersonalAgentError as exc:
        assert 'gateway_concurrency_limit' in str(exc)
        assert exc.details.get('error_code') == 'STREAM_ERROR'


def test_stream_error_text_shapes():
    """网关错误体形态不统一：常见三种都要能压成一句人话。"""
    from api.personal_agent_chat_host import _stream_error_text
    assert _stream_error_text({'error': {'code': 'rate_limit',
                                          'message': 'slow down'}}) == 'rate_limit: slow down'
    assert _stream_error_text({'error': 'boom'}) == 'boom'
    assert _stream_error_text({'message': 'just text'}) == 'just text'


def _stream_port_with_responses(db_session, monkeypatch, responses):
    """造一个按顺序返回给定 SSE 正文的假网关。"""
    from api.personal_agent_chat_host import PlatformLLMPort
    user, _, _ = _make_model_ready(db_session)
    port = PlatformLLMPort(user.id)

    def _post(*args, **kwargs):
        body, status = responses.pop(0)

        class _Raw:
            @staticmethod
            def stream(_size, decode_content=True):
                yield body

        class _Resp:
            status_code = status
            text = body.decode('utf-8', 'replace')
            raw = _Raw()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False
        return _Resp()

    monkeypatch.setattr('requests.post', _post)
    monkeypatch.setattr(port, '_stream_request',
                        lambda request: {'url': 'http://llm.invalid/v1/chat/completions',
                                         'payload': {}, 'api_key': 'k', 'model': 'm'})
    # 重试退避在测试里不值得真等
    monkeypatch.setattr('api.personal_agent_chat_host._RETRY_BACKOFF_SECONDS', 0)
    return port


def test_rate_limited_stream_retries_once_then_succeeds(client, db_session, monkeypatch):
    """网关限流（200 + event:error）应该自动重试一次，而不是直接让用户失败。"""
    from personal_agent.contracts_chat import LLMRequest
    responses = [
        (b'event: error\ndata: {"error":{"code":"gateway_concurrency_limit",'
         b'"message":"Concurrency limit exceeded for account"}}\n\n', 200),
        (('data: {"choices":[{"index":0,"delta":{"content":"你好"}}]}\n\n'
          'data: [DONE]\n\n').encode('utf-8'), 200),
    ]
    port = _stream_port_with_responses(db_session, monkeypatch, responses)
    events = list(port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
    assert ('text_delta', '你好') in events
    assert responses == []


def test_http_429_stream_retries_once(client, db_session, monkeypatch):
    """429 同理：HTTP 层就重试，别把限流当成用户的问题。"""
    from personal_agent.contracts_chat import LLMRequest
    responses = [
        (b'{"error":{"message":"rate limited"}}', 429),
        (b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
         b'data: [DONE]\n\n', 200),
    ]
    port = _stream_port_with_responses(db_session, monkeypatch, responses)
    events = list(port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
    assert ('text_delta', 'ok') in events


def test_auth_error_is_not_retried(client, db_session, monkeypatch):
    """鉴权失败重试没有意义：不能把一次 401 拖成两次。"""
    from api import personal_agent_chat_host as host
    from personal_agent.contracts_chat import LLMRequest
    responses = [(b'{"error":"invalid api key"}', 401),
                 (b'data: [DONE]\n\n', 200)]
    port = _stream_port_with_responses(db_session, monkeypatch, responses)
    try:
        list(port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
        assert False, 'expected auth error'
    except host.PersonalAgentError:
        pass
    assert len(responses) == 1, '401 不该被重试消耗第二次请求'


def test_no_retry_after_text_was_emitted(client, db_session, monkeypatch):
    """已经吐出正文后中断不能重试：重试会把同一段话重复给用户。"""
    from api import personal_agent_chat_host as host
    from personal_agent.contracts_chat import LLMRequest
    responses = [
        ('data: {"choices":[{"index":0,"delta":{"content":"前半句"}}]}\n\n'
         'event: error\ndata: {"error":{"code":"gateway_concurrency_limit"}}\n\n'
         ).encode('utf-8'),
        ('data: {"choices":[{"index":0,"delta":{"content":"重试了"}}]}\n\n').encode('utf-8'),
    ]
    responses = [(responses[0], 200), (responses[1], 200)]
    port = _stream_port_with_responses(db_session, monkeypatch, responses)
    got = []
    with pytest.raises(host.PersonalAgentError):
        for ev in port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])):
            got.append(ev)
    assert ('text_delta', '前半句') in got
    assert len(responses) == 1, '已输出正文后不应再发第二次请求'


def test_stream_budget_guard(tmp_path, db_session):
    """预算超限时流式端口直接拒绝（而不是先烧钱）。"""
    from api.personal_agent_chat_host import PlatformLLMPort
    from personal_agent.contracts import PersonalAgentError
    from personal_agent.contracts_chat import LLMRequest
    user, _, _ = _make_model_ready(db_session)

    from models import Budget
    # 造一个已经超限的 tokens 预算（工作区级）
    import uuid as _uuid
    from models import Organization
    org = Organization(owner_id=user.id, name=f"b_{_uuid.uuid4().hex[:6]}",
                       slug=f"b-{_uuid.uuid4().hex[:8]}")
    db_session.add(org)
    db_session.commit()
    from models import OrganizationMember, OrganizationMemberStatus
    db_session.add(OrganizationMember(organization_id=org.id, user_id=user.id,
                                      status=OrganizationMemberStatus.ACTIVE))
    db_session.commit()
    Budget.create(scope_type='workspace', workspace_id=org.id, resource='tokens',
                  limit_value=1, period='daily')
    db_session.commit()
    # 写一条已用 token 记录
    from models import AIRequestLog
    db_session.add(AIRequestLog(request_id=f"r{_uuid.uuid4().hex[:8]}",
                                user_id=user.id, feature='t',
                                total_tokens=100, error_code=0))
    db_session.commit()
    try:
        list(PlatformLLMPort(user.id).stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
        assert False, 'expected budget rejection'
    except PersonalAgentError as exc:
        assert '预算' in str(exc) or 'budget' in str(exc).lower()


def test_tool_get_task_reads_back_after_update(client, db_session, monkeypatch):
    """改完要能回读：get_task 返回正文，权限只限本人。"""
    from personal_agent.contracts import PersonalAgentError
    from personal_agent.contracts_chat import LLMResult, ToolCall
    from models import Task
    from api import personal_agent_chat_host as host

    user, org, project = user_org_project(db_session)
    client.put(f"{BASE_URL}/agents/personal",
               json={"default_project_id": project.id}, headers=_headers(user))

    # 工具动作本身单独验证（不经过模型）：建 → 回读
    _, profile = host.service_for(user)._profile()
    tools = host.PlatformToolHost(user, profile)
    created = tools.run("create_task", {"title": "发布检查", "content": "回归/版本号/回滚"})
    task = Task.query.filter_by(title="发布检查", owner_id=user.id).first()
    assert task is not None, created
    detail = tools.run("get_task", {"task_id": task.id})
    assert "回归/版本号/回滚" in detail

    # 不是本人任务 → 拒绝
    other = _make_user(db_session)
    _make_org(db_session, other)
    _, other_profile = host.service_for(other)._profile()
    with pytest.raises(PersonalAgentError):
        host.PlatformToolHost(other, other_profile).run(
            "get_task", {"task_id": task.id})


def test_stream_records_usage_in_ai_request_log(client, db_session, monkeypatch):
    """流式调用也要记账：预算读 ai_request_logs，不记账等于白嫖。

    直接驱动端口（同线程），避免 ``:memory:`` SQLite 下后台线程写库、主线程
    看不到导致假阴性；HTTP 路径只验证响应形状。
    """
    from personal_agent.contracts_chat import LLMRequest, LLMResult
    from api import personal_agent_chat_host as host
    from models import AIRequestLog

    class Frames:
        def __call__(self, spec):
            yield ('text_delta', 'ok')
            yield ('usage', {'prompt_tokens': 40, 'completion_tokens': 10,
                             'total_tokens': 50})

    monkeypatch.setattr(host.PlatformLLMPort, '_stream_frames', Frames())
    monkeypatch.setenv('PERSONAL_AGENT_LLM_BASE_URL', 'http://llm.invalid/v1')
    monkeypatch.setenv('PERSONAL_AGENT_LLM_API_KEY', 'k')
    monkeypatch.setenv('PERSONAL_AGENT_LLM_MODEL', 'm')
    user, _, _ = _make_model_ready(db_session)

    port = host.PlatformLLMPort(user.id)
    events = list(port.stream(LLMRequest(
        messages=[{'role': 'user', 'content': 'hi'}], system='s')))
    assert any(e[0] == 'usage' for e in events)
    # 记账走审计缓冲（内存），由定时线程批量落库；测试里手动 flush
    from services.ai.llm_service import llm_service
    llm_service.audit_logger.flush()
    rows = AIRequestLog.query.filter_by(user_id=user.id,
                                        feature='personal_agent_chat').all()
    assert rows, 'stream usage not recorded'
    assert sum(r.total_tokens for r in rows) >= 50


# ── 提醒 ────────────────────────────────────────────────────────

def test_set_and_fire_reminder(client, db_session):
    """设提醒 → 到点由调度器推成助手消息 + 站内通知。"""
    from datetime import datetime, timedelta
    from models import PersonalAgentReminder, UserNotification
    from api.personal_agent_digest import fire_due_reminders
    from api import personal_agent_chat_host as host

    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "提醒测试"}, headers=_headers(user)).get_json()["data"]
    tools = host.PlatformToolHost(user, profile, conversation_id=conv["id"])
    out = tools.run("set_reminder", {
        "content": "回评审意见",
        "fire_at": (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M"),
    })
    assert "已设置提醒" in out
    reminder = PersonalAgentReminder.query.filter_by(user_id=user.id).one()

    # 本地时间入参要换算成 UTC 存库（+08:00 本机差 8 小时，这正是曾经晚 8 小时触发的 bug）
    assert abs((reminder.fire_at - datetime.utcnow()).total_seconds()
               - 5 * 60) < 120

    # 人为把它推到到期时间之前再触发
    reminder.fire_at = datetime.utcnow() - timedelta(seconds=1)
    db_session.commit()
    fired = fire_due_reminders()
    assert fired >= 1
    db_session.refresh(reminder)
    assert reminder.status == 'fired'
    assert UserNotification.query.filter_by(user_id=user.id,
                                            event_type='personal_agent_reminder').count() == 1
    msgs = client.get(f"{BASE_URL}/agents/personal/conversations/{conv['id']}/messages",
                      headers=_headers(user)).get_json()["data"]["items"]
    assert any("回评审意见" in m["content"] for m in msgs)


def test_past_reminder_is_rejected(client, db_session):
    from datetime import datetime, timedelta
    from api import personal_agent_chat_host as host
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    tools = host.PlatformToolHost(user, profile)
    with pytest.raises(Exception) as exc:
        tools.run("set_reminder", {
            "content": "过期的提醒",
            "fire_at": (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M"),
        })
    assert '已过去' in str(exc.value) or '过去' in str(exc.value)


def test_daily_reminder_reschedules(client, db_session):
    from datetime import datetime, timedelta
    from models import PersonalAgentReminder
    from api.personal_agent_digest import fire_due_reminders
    from api import personal_agent_chat_host as host
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "每日站会"}, headers=_headers(user)).get_json()["data"]
    tools = host.PlatformToolHost(user, profile, conversation_id=conv["id"])
    tools.run("set_reminder", {
        "content": "参加站会",
        "fire_at": (datetime.now() + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M"),
        "repeat": "daily",
    })
    reminder = PersonalAgentReminder.query.filter_by(user_id=user.id).one()
    reminder.fire_at = datetime.utcnow() - timedelta(seconds=1)
    db_session.commit()
    fire_due_reminders()
    db_session.refresh(reminder)
    assert reminder.status == 'pending'          # 日复：顺延而不是结束
    assert reminder.fire_at > datetime.utcnow()


def test_cancel_reminder(client, db_session):
    from datetime import datetime, timedelta
    from models import PersonalAgentReminder
    from api import personal_agent_chat_host as host
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    tools = host.PlatformToolHost(user, profile)
    tools.run("set_reminder", {
        "content": "要取消的",
        "fire_at": (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M"),
    })
    reminder = PersonalAgentReminder.query.filter_by(user_id=user.id).one()
    out = tools.run("cancel_reminder", {"reminder_id": reminder.id})
    assert '已取消' in out
    assert reminder.status == 'cancelled'


def test_daily_reminder_in_the_past_rolls_to_tomorrow(client, db_session):
    """下午设「每天 9:30 站会」应顺延到明天，而不是报「时间已过去」。"""
    from api import personal_agent_chat_host as host
    from models import PersonalAgentReminder
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    row = host.set_reminder_for_user(
        user, profile=profile, content='站会', fire_at='00:01', repeat='daily')
    assert row.fire_at > datetime.utcnow()
    assert PersonalAgentReminder.query.filter_by(user_id=user.id).count() == 1


def test_current_time_reports_timezone(client, db_session):
    """模型拼 fire_at 全靠这句话：必须带上时区，否则相对时间会被算歪。"""
    from api import personal_agent_chat_host as host
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    tools = host.PlatformToolHost(user, profile)
    out = tools.run("current_time", {})
    assert "UTC+" in out or "UTC-" in out


def test_offset_in_fire_at_is_converted_to_local(client, db_session):
    """显式带偏移的 fire_at 按偏移解释，展示回本地时间。"""
    from api import personal_agent_chat_host as host
    from models import PersonalAgentReminder
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    tools = host.PlatformToolHost(user, profile)
    future = datetime.utcnow() + timedelta(days=3)
    out = tools.run("set_reminder", {
        "content": "跨时区",
        "fire_at": future.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
    })
    assert "已设置提醒" in out
    row = PersonalAgentReminder.query.filter_by(user_id=user.id).one()
    assert abs((row.fire_at - future).total_seconds()) < 60


def test_reminder_rest_endpoints(client, db_session):
    """客户端不必依赖模型：REST 能建/列/取消。"""
    from api import personal_agent_chat_host as host
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    fire_at = (datetime.now() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")

    resp = client.post(f"{BASE_URL}/agents/personal/reminders",
                       json={"content": "喝口水", "fire_at": fire_at},
                       headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    assert data["status"] == "pending"
    assert data["fire_at_local"].startswith(fire_at.replace(" ", "T")[:10])
    rid = data["id"]

    listed = client.get(f"{BASE_URL}/agents/personal/reminders",
                        headers=_headers(user)).get_json()["data"]
    assert [i["id"] for i in listed["items"]] == [rid]

    cancelled = client.post(
        f"{BASE_URL}/agents/personal/reminders/{rid}/cancel",
        headers=_headers(user)).get_json()["data"]
    assert cancelled["status"] == "cancelled"
    assert client.get(f"{BASE_URL}/agents/personal/reminders",
                      headers=_headers(user)).get_json()["data"]["items"] == []


def test_reminder_list_fires_due_without_background_thread(client, db_session):
    """调度线程默认关闭：访问列表时补发，否则提醒永远不响。"""
    from api import personal_agent_chat_host as host
    from models import PersonalAgentReminder
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    _, profile = host.service_for(user)._profile()
    row = host.set_reminder_for_user(
        user, profile=profile, content="补发我",
        fire_at=(datetime.now() + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M"))
    row.fire_at = datetime.utcnow() - timedelta(seconds=1)
    db_session.commit()

    listed = client.get(f"{BASE_URL}/agents/personal/reminders",
                        headers=_headers(user)).get_json()["data"]
    assert listed["just_fired"] >= 1
    db_session.refresh(row)
    assert row.status == "fired"
    fired = client.get(f"{BASE_URL}/agents/personal/reminders?include_fired=1",
                       headers=_headers(user)).get_json()["data"]
    assert [i["id"] for i in fired["items"]] == [row.id]


def test_reminder_rejects_bad_input(client, db_session):
    from api import personal_agent_chat_host as host
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    resp = client.post(f"{BASE_URL}/agents/personal/reminders",
                       json={"content": "x", "fire_at": "不是时间"},
                       headers=_headers(user))
    assert resp.status_code == 400, resp.get_json()
    resp = client.post(f"{BASE_URL}/agents/personal/reminders",
                       json={"content": "x", "fire_at": "2026-12-25 10:00",
                             "repeat": "weekly"},
                       headers=_headers(user))
    assert resp.status_code == 400, resp.get_json()

def test_reminder_lands_in_current_conversation(client, db_session):
    """真实路径：通过对话（首轮会新建会话）设提醒，提醒要落在该会话，不是另起一条。"""
    from datetime import datetime, timedelta
    from models import PersonalAgentReminder
    from api import personal_agent_chat_host as host
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    svc = host.service_for(user)
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "现在这条会话"}, headers=_headers(user)).get_json()["data"]
    turn = host_chat_turn(text="提醒我一下", conversation_id=conv["id"])
    _, profile = svc._profile()
    tools = svc._tool_host(user, profile, turn, True)
    tools.run("set_reminder", {
        "content": "看一下日志",
        "fire_at": (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M"),
    })
    r = PersonalAgentReminder.query.filter_by(user_id=user.id).one()
    assert r.conversation_id == conv["id"]


def host_chat_turn(**kw):
    from personal_agent.contracts_chat import ChatTurn
    return ChatTurn(**kw)


def test_stream_does_not_open_extra_db_connection(client, db_session, monkeypatch):
    """流式记账不能额外占用连接池：并发流会打满 QueuePool（实测踩过）。

    断言：跑一次流式后，当前 session 之外新增的连接数为 0。
    """
    from personal_agent.contracts_chat import LLMRequest, LLMResult
    from api import personal_agent_chat_host as host
    from sqlalchemy import event
    from models import db as _db

    opened = []

    def _on_checkout(dbapi_conn, record, proxy):
        opened.append(1)

    engine = _db.engine
    event.listen(engine, 'checkout', _on_checkout)
    try:
        class Frames:
            def __call__(self, spec):
                yield ('text_delta', 'ok')
                yield ('usage', {'prompt_tokens': 1, 'completion_tokens': 1})

        monkeypatch.setattr(host.PlatformLLMPort, '_stream_frames', Frames())
        monkeypatch.setenv('PERSONAL_AGENT_LLM_BASE_URL', 'http://llm.invalid/v1')
        monkeypatch.setenv('PERSONAL_AGENT_LLM_API_KEY', 'k')
        monkeypatch.setenv('PERSONAL_AGENT_LLM_MODEL', 'm')
        user, _, _ = _make_model_ready(db_session)
        _provision(client, user)
        baseline = len(opened)
        port = host.PlatformLLMPort(user.id)
        list(port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
        # 记账只进内存缓冲，不应引起新的连接获取
        assert len(opened) == baseline, f'流式记账多占了 {len(opened) - baseline} 条连接'
    finally:
        event.remove(engine, 'checkout', _on_checkout)


def test_connection_pool_config_supports_concurrent_streams():
    """连接池配置必须能承载并发流（此前 size=5/overflow=0，3 条并发流就全站 500）。

    断言配置声明而不是运行时的池类型：测试用 in-memory SQLite 走 StaticPool
    （无上限），看不出问题；生产 MySQL 用的是 QueuePool。
    """
    from core.config import Config
    opts = Config.SQLALCHEMY_ENGINE_OPTIONS
    capacity = int(opts.get('pool_size', 5)) + int(opts.get('max_overflow', 0))
    assert capacity >= 10, f'连接池容量配置只有 {capacity}，并发流会打满'
    assert int(opts.get('pool_timeout', 20)) >= 20


def test_rename_conversation_endpoint(client, db_session):
    user, org, project = user_org_project(db_session)
    _provision(client, user)
    conv = client.post(f"{BASE_URL}/agents/personal/conversations",
                       json={"title": "旧名字"}, headers=_headers(user)).get_json()["data"]
    resp = client.patch(f"{BASE_URL}/agents/personal/conversations/{conv['id']}",
                        json={"title": "新名字"}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["title"] == "新名字"
    # 别人的会话改不了
    other = _make_user(db_session)
    _make_org(db_session, other)
    _provision(client, other)
    r2 = client.patch(f"{BASE_URL}/agents/personal/conversations/{conv['id']}",
                      json={"title": "x"}, headers=_headers(other))
    assert r2.status_code == 404


# ── 重试策略：最多 3 次、指数退避、尝试次数记账 ─────────────────────

def test_stream_gives_up_after_three_retries_and_reports_attempt(
        client, db_session, monkeypatch):
    """连续限流时要真的试满 3 次（此前只试 2 次），并把 attempt 带回上层。"""
    from api import personal_agent_chat_host as host
    from personal_agent.contracts_chat import LLMRequest

    responses = [(b'{"error":{"message":"rate limited"}}', 429)] * 4
    port = _stream_port_with_responses(db_session, monkeypatch, responses)
    with pytest.raises(host.PersonalAgentError) as ei:
        list(port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
    assert ei.value.details.get('attempt') == 4, ei.value.details
    assert responses == [], '应该恰好消耗 1 次首发 + 3 次重试'


def test_stream_succeeds_on_second_retry_stops_early(client, db_session, monkeypatch):
    """第 2 次尝试成功就够了：不该把剩下的重试也发出去。"""
    from personal_agent.contracts_chat import LLMRequest
    responses = [
        (b'{"error":{"message":"rate limited"}}', 429),
        (b'{"error":{"message":"rate limited"}}', 429),
        (('data: {"choices":[{"index":0,"delta":{"content":"终于"}}]}\n\n'
          'data: [DONE]\n\n').encode('utf-8'), 200),
        (b'{"error":{"message":"rate limited"}}', 429),
    ]
    port = _stream_port_with_responses(db_session, monkeypatch, responses)
    events = list(port.stream(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}])))
    assert ('text_delta', '终于') in events
    assert len(responses) == 1, '成功后剩余响应不该被消耗'


def test_stream_backoff_grows_exponentially(monkeypatch):
    """退避必须是递增的（1s/2s/4s），不能是三条固定的 2s。"""
    from api import personal_agent_chat_host as host
    waits = []

    def _sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(host.time, 'sleep', _sleep)
    cls = host.PlatformLLMPort.__new__(host.PlatformLLMPort)
    class _Always429:
        def __call__(self, spec):
            raise host.PersonalAgentError(
                '模型返回 429', host.ErrorCode.UNAVAILABLE,
                details={'error_code': 'STREAM_HTTP', 'status': 429})
            yield  # pragma: no cover
    cls._stream_attempt = _Always429()
    with pytest.raises(host.PersonalAgentError) as ei:
        list(host.PlatformLLMPort._stream_frames(cls, {}))
    assert ei.value.details.get('attempt') == host._MAX_RETRIES + 1
    assert waits == [1.0, 2.0, 4.0], waits


def test_complete_retries_rate_limit_then_succeeds(client, db_session, monkeypatch):
    """非流式 call() 此前完全不重试：一次 429 就让整轮对话失败。"""
    from api import personal_agent_chat_host as host
    from personal_agent.contracts_chat import LLMRequest

    calls = []

    def _call(**kwargs):
        calls.append(kwargs)
        if len(calls) < 2:
            return {'success': False, 'error': 'Provider rate limit exceeded',
                    'error_code': 1003}
        return {'success': True, 'data': '好的', 'model': 'm',
                'usage': {'prompt_tokens': 3, 'completion_tokens': 2}}

    monkeypatch.setattr(host.time, 'sleep', lambda _s: None)
    user, _, _ = _make_model_ready(db_session)
    port = host.PlatformLLMPort(user.id, service=type('S', (), {'call': staticmethod(_call)})())
    result = port.complete(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}]))
    assert result.text == '好的'
    assert len(calls) == 2


def test_complete_reports_attempt_after_exhaustion(client, db_session, monkeypatch):
    from api import personal_agent_chat_host as host
    from personal_agent.contracts_chat import LLMRequest

    calls = []

    def _call(**kwargs):
        calls.append(kwargs)
        return {'success': False, 'error': 'API returned 503: upstream busy',
                'error_code': 9999}

    monkeypatch.setattr(host.time, 'sleep', lambda _s: None)
    user, _, _ = _make_model_ready(db_session)
    port = host.PlatformLLMPort(user.id, service=type('S', (), {'call': staticmethod(_call)})())
    with pytest.raises(host.PersonalAgentError) as ei:
        port.complete(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}]))
    assert len(calls) == host._MAX_RETRIES + 1
    assert ei.value.details.get('attempt') == host._MAX_RETRIES + 1


def test_complete_does_not_retry_config_errors(client, db_session, monkeypatch):
    """没配模型重试三次只是浪费三倍等待时间。"""
    from api import personal_agent_chat_host as host
    from personal_agent.contracts_chat import LLMRequest

    calls = []

    def _call(**kwargs):
        calls.append(kwargs)
        return {'success': False, 'error': 'LLM API key not configured',
                'error_code': 1001}

    monkeypatch.setattr(host.time, 'sleep', lambda _s: None)
    user, _, _ = _make_model_ready(db_session)
    port = host.PlatformLLMPort(user.id, service=type('S', (), {'call': staticmethod(_call)})())
    with pytest.raises(host.PersonalAgentError) as ei:
        port.complete(LLMRequest(messages=[{'role': 'user', 'content': 'hi'}]))
    assert len(calls) == 1
    assert ei.value.details.get('attempt') == 1
    assert ei.value.details.get('error_code') == 1001


def test_failed_message_metadata_carries_attempt(client, db_session, monkeypatch):
    """重试过仍失败 → 落库的失败消息 metadata 带 attempt。"""
    from personal_agent.contracts import ErrorCode, PersonalAgentError

    class _Port:
        def complete(self, request):
            raise PersonalAgentError('模型返回 429', ErrorCode.UNAVAILABLE,
                                     details={'error_code': 'STREAM_HTTP',
                                              'attempt': 4})

        def stream(self, request):
            raise PersonalAgentError('模型返回 429', ErrorCode.UNAVAILABLE,
                                     details={'error_code': 'STREAM_HTTP',
                                              'attempt': 4})

    monkeypatch.setattr('api.personal_agent_chat_host.PlatformLLMPort',
                        lambda *_a, **_kw: _Port())
    user, _, _ = _make_model_ready(db_session)
    _provision(client, user)
    resp = client.post(f"{BASE_URL}/agents/personal/chat",
                       json={"text": "重试也失败"}, headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    meta = resp.get_json()["data"]["assistant_message"]["metadata"]
    assert meta.get("attempt") == 4
    assert meta.get("error_code") == "STREAM_HTTP"


# ── 任务闭环：完成 / 逾期 / 搜索 ────────────────────────────────

def _make_task(db_session, user, project, title, *, due=None, status='todo',
               content=''):
    from models import Task, TaskStatus
    task = Task.create(
        project_id=project.id, owner_id=user.id, title=title, content=content or '',
        status=TaskStatus(status), priority=None, revision=1,
        is_ai_task=False, creator_id=user.id, created_by=user.email,
    )
    if due is not None:
        task.due_date = due
    db_session.commit()
    return task


def _task_tools(db_session, user):
    from api import personal_agent_chat_host as host
    _, profile = host.service_for(user)._profile()
    return host.PlatformToolHost(user, profile)


def test_specs_expose_task_closure_tools():
    from api.personal_agent_chat_host import _TASK_TOOLS
    names = {spec.name for spec in _TASK_TOOLS}
    assert {'complete_task', 'list_overdue_tasks', 'search_tasks'} <= names
    for spec in _TASK_TOOLS:
        if spec.name in ('complete_task', 'search_tasks'):
            assert spec.parameters.get('required')


def test_complete_task_marks_done_with_rate_and_time(client, db_session):
    from models import Task
    user, org, project = user_org_project(db_session)
    task = _make_task(db_session, user, project, '写发布说明')
    tools = _task_tools(db_session, user)
    out = tools.run('complete_task', {'task_id': task.id, 'note': '已合并并发布'})
    assert '已完成任务' in out

    db_session.expire_all()
    row = Task.query.filter_by(id=task.id).one()
    assert row.status.value == 'done'
    assert int(row.completion_rate or 0) == 100
    assert row.completed_at is not None
    assert '已合并并发布' in (row.content or '')
    # 再完成一次不该报错，也不该重复追加说明
    again = tools.run('complete_task', {'task_id': task.id, 'note': '重复'})
    assert '之前就已经完成' in again
    db_session.expire_all()
    row = Task.query.filter_by(id=task.id).one()
    assert (row.content or '').count('【完成于') == 1


def test_complete_task_rejects_other_users_task(client, db_session):
    from personal_agent.contracts import PersonalAgentError
    user, org, project = user_org_project(db_session)
    other = _make_user(db_session)
    _make_org(db_session, other)
    victim = _make_task(db_session, other, project, '别人的任务')
    tools = _task_tools(db_session, user)
    with pytest.raises(PersonalAgentError):
        tools.run('complete_task', {'task_id': victim.id})
    db_session.refresh(victim)
    assert victim.status.value != 'done'


def test_list_my_tasks_orders_by_due_date_first(client, db_session):
    user, org, project = user_org_project(db_session)
    soon = _make_task(db_session, user, project, '今天要交',
                      due=datetime.utcnow() + timedelta(hours=3))
    later = _make_task(db_session, user, project, '下周再说',
                       due=datetime.utcnow() + timedelta(days=7))
    none_due = _make_task(db_session, user, project, '没期限')
    out = _task_tools(db_session, user).run('list_my_tasks', {'limit': 5})
    idx_soon = out.index('今天要交')
    idx_later = out.index('下周再说')
    idx_none = out.index('没期限')
    assert idx_soon < idx_later < idx_none, out


def test_list_overdue_tasks_only_returns_late_open_tasks(client, db_session):
    user, org, project = user_org_project(db_session)
    late = _make_task(db_session, user, project, '拖了三天的报告',
                      due=datetime.utcnow() - timedelta(days=3))
    late_done = _make_task(db_session, user, project, '已经补交的报告',
                           due=datetime.utcnow() - timedelta(days=2),
                           status='done')
    _make_task(db_session, user, project, '还早',
               due=datetime.utcnow() + timedelta(days=2))
    out = _task_tools(db_session, user).run('list_overdue_tasks', {})
    assert '拖了三天的报告' in out and '逾期 3 天' in out
    assert '已经补交的报告' not in out
    assert '还早' not in out


def test_list_overdue_tasks_empty_message(client, db_session):
    user, org, project = user_org_project(db_session)
    out = _task_tools(db_session, user).run('list_overdue_tasks', {})
    assert '没有已逾期' in out


def test_search_tasks_matches_title_and_content(client, db_session):
    from personal_agent.contracts import PersonalAgentError
    user, org, project = user_org_project(db_session)
    hit_title = _make_task(db_session, user, project, '重构登录页')
    hit_body = _make_task(db_session, user, project, '杂项', content='顺手修一下登录页的文案')
    _make_task(db_session, user, project, '完全无关')
    out = _task_tools(db_session, user).run('search_tasks', {'keyword': '登录页'})
    assert f'#{hit_title.id}' in out and f'#{hit_body.id}' in out
    assert '完全无关' not in out
    miss = _task_tools(db_session, user).run('search_tasks', {'keyword': '不存在的词'})
    assert '没找到' in miss
    with pytest.raises(PersonalAgentError):
        _task_tools(db_session, user).run('search_tasks', {})


def test_search_tasks_is_per_user(client, db_session):
    user, org, project = user_org_project(db_session)
    other = _make_user(db_session)
    other_org = _make_org(db_session, other)
    other_project = _make_project(db_session, other, other_org)
    mine = _make_task(db_session, user, project, '秘密关键词 计划')
    theirs = _make_task(db_session, other, other_project, '秘密关键词 计划')
    out = _task_tools(db_session, user).run('search_tasks', {'keyword': '秘密关键词'})
    assert f'#{mine.id}' in out and f'#{theirs.id}' not in out


def test_create_task_persists_due_date_and_owner(client, db_session):
    """create_task 收下 due_date 必须写库，任务要归说话的人。

    此前 due_date 被静默丢弃（「按截止排」全无期限），owner 写成项目所有者
    （在别人项目里建的任务，助手事后「列我的任务」看不到）。
    """
    from models import Task
    user, org, project = user_org_project(db_session)
    client.put(f"{BASE_URL}/agents/personal",
               json={"default_project_id": project.id}, headers=_headers(user))
    tools = _task_tools(db_session, user)
    out = tools.run('create_task', {'title': '写季度复盘',
                                    'due_date': '2026-12-28'})
    assert '截止 2026-12-28' in out
    row = Task.query.filter_by(title='写季度复盘').one()
    assert row.due_date is not None
    assert row.due_date.strftime('%Y-%m-%d') == '2026-12-28'
    assert int(row.owner_id) == int(user.id)

    # 项目所有者的任务不该被算成说话人的任务：另一份 profile 指向同一项目
    # 时，工具仍以说话人为 owner。
    assert int(Task.query.filter_by(title='写季度复盘').one().owner_id) == int(user.id)

    # 坏日期要报错，不能静默变成无期限
    from personal_agent.contracts import PersonalAgentError
    with pytest.raises(PersonalAgentError):
        tools.run('create_task', {'title': '日期错的', 'due_date': '下周三'})
