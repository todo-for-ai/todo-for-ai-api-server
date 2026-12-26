"""个人代理多模态（图片 → image_url 段）测试。

覆盖验收标准：
1. 首轮请求把图片附件以 ``image_url``（data URI）段发送（断言 payload 形状）；
2. 上游 4xx 拒绝看图时自动降级为纯文本，并在消息 metadata 标记
   ``multimodal_fallback``（含原因），用户仍拿到回复；
3. 历史里的图片只在最近 1 轮重新发送，更早的折叠成 ``[图片] name`` 占位文字；
4. 覆盖正常发送 / 降级 / 历史折叠 / 单条 2MB 与最多 4 张的边界。

约定：不联网。图片走真实上传端点（落盘到 tmp），模型用脚本替身截获
``spec['payload']['messages']``；4xx 用真实 ``llm_service`` 行为模拟（HTTPResponse
替身喂给 ``_handle_success`` 之前的错误分支），或直接让替身返回 ``success=False``。
"""

import base64
import io
import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"

# 1×1 PNG（有效魔数 + 有效结构）
PNG_1PX = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
           b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
           b"\x1f\x15\xc4\x89" + b"\x00\x00\x00\nIDATx\x9cc\x00"
           b"\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82")


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa_mm"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io", name="多模态用户")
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


@pytest.fixture
def upload_root(monkeypatch, tmp_path):
    monkeypatch.setenv("PERSONAL_AGENT_UPLOAD_ROOT", str(tmp_path))
    return tmp_path


def _upload(client, user, filename, content):
    return client.post(
        f"{BASE_URL}/agents/personal/attachments",
        data={"file": (io.BytesIO(content), filename)},
        content_type="multipart/form-data",
        headers=_headers(user),
    )


class CapturingPort:
    """截获 ``PlatformLLMPort.complete`` 的请求形状，不联网。

    断言的是「真正会发给上游的 payload.messages」：与生产的构造路径一致
    （system 消息 + ``_tool_aware_messages`` 透传 role/content/tool_calls）。
    """

    def __init__(self, text="我看到了图片。"):
        self.specs = []
        self.requests = []
        self.text = text

    def _install(self, monkeypatch):
        from api import personal_agent_chat_host as host
        from personal_agent.contracts_chat import LLMResult

        def _fake_complete(_self, request):
            messages = []
            if request.system:
                messages.append({'role': 'system', 'content': request.system})
            messages.extend(host.PlatformLLMPort._tool_aware_messages(request.messages))
            self.requests.append(request)
            self.specs.append({'payload': {'model': 'fake-vision',
                                           'messages': messages}})
            return LLMResult(text=self.text, model='fake-vision')

        monkeypatch.setattr(host.PlatformLLMPort, 'complete', _fake_complete)
        return self


def _provision(client, user):
    resp = client.get(f"{BASE_URL}/agents/personal", headers=_headers(user))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["data"]


def _send(client, user, text, attachments=None, conversation_id=None):
    payload = {'text': text}
    if attachments is not None:
        payload['attachments'] = attachments
    if conversation_id is not None:
        payload['conversation_id'] = conversation_id
    return client.post(f"{BASE_URL}/agents/personal/chat", json=payload,
                       headers=_headers(user))


# ── #1 首轮图片以 image_url 段发送 ─────────────────────────────────

def test_image_sent_as_image_url_data_uri(client, db_session, monkeypatch, upload_root):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    up = _upload(client, user, "截图.png", PNG_1PX)
    assert up.status_code == 201, up.get_json()

    port = CapturingPort()._install(monkeypatch)

    resp = _send(client, user, "这张图里有什么？",
                 attachments=[{'type': 'image', 'id': up.get_json()['data']['id']}])
    assert resp.status_code == 200, resp.get_json()

    messages = port.specs[0]['payload']['messages']
    user_msg = [m for m in messages if m['role'] == 'user'][-1]
    content = user_msg['content']
    assert isinstance(content, list), content
    text_parts = [p['text'] for p in content if p.get('type') == 'text']
    image_parts = [p for p in content if p.get('type') == 'image_url']
    assert image_parts, content
    url = image_parts[0]['image_url']['url']
    assert url.startswith('data:image/png;base64,'), url
    raw = base64.b64decode(url.split(',', 1)[1])
    assert raw == PNG_1PX
    assert any('这张图里有什么' in t for t in text_parts)


# ── #2 上游 4xx → 自动降级为纯文本 + metadata 标记 ────────────────

def test_4xx_degrades_to_text_and_marks_fallback(client, db_session, monkeypatch,
                                                 upload_root):
    """模型拒绝看图（400）时：不把对话打挂，退回纯文本，并留下降级标记。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    up = _upload(client, user, "截图.png", PNG_1PX)
    image_id = up.get_json()['data']['id']

    from api import personal_agent_chat_host as host

    calls = []

    class _RejectImages:
        """第一次带图 → 4xx；去掉图后 → 正常。"""

        def __init__(self):
            self.service = self

        def call(self, **kwargs):
            calls.append(kwargs['messages'])
            has_image = any(isinstance(m.get('content'), list) for m in kwargs['messages'])
            if has_image:
                return {'success': False, 'error': 'image_url not supported',
                        'error_code': 9999}
            return {'success': True, 'data': '图片我看不了，但我知道你说的是截图.png。',
                    'model': 'text-only', 'usage': {'prompt_tokens': 10,
                                                    'completion_tokens': 5}}

    # 走完整的 chat 端点：用真实 PlatformLLMPort，只把 service 换成 _RejectImages
    monkeypatch.setattr(host, 'ConfigAwareLLMService',
                        lambda: _RejectImages())
    resp = _send(client, user, "这张图里有什么？",
                 attachments=[{'type': 'image', 'id': image_id}])
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()['data']
    assistant_meta = data['assistant_message']['metadata']
    assert assistant_meta.get('multimodal_fallback') is True, assistant_meta
    assert assistant_meta.get('multimodal_fallback_reason')
    assert '截图.png' in data['assistant_message']['content']
    # 一次带图被拒 + 一次纯文本成功
    assert len(calls) == 2, calls


# ── #3 历史图片只在最近 1 轮重发 ───────────────────────────────────

def test_history_images_fold_after_one_round(client, db_session, monkeypatch,
                                            upload_root):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    img1 = _upload(client, user, "第一张.png", PNG_1PX).get_json()['data']['id']
    img2 = _upload(client, user, "第二张.png", PNG_1PX).get_json()['data']['id']

    port = CapturingPort("我看到它了。")._install(monkeypatch)

    first = _send(client, user, "第一张图是什么？",
                  attachments=[{'type': 'image', 'id': img1}])
    assert first.status_code == 200
    conv_id = first.get_json()['data']['conversation']['id']

    second = _send(client, user, "第二张图呢？",
                   attachments=[{'type': 'image', 'id': img2}],
                   conversation_id=conv_id)
    assert second.status_code == 200
    # 第二次请求：只有「最近一轮」的图（第二张）是 image_url 段
    messages = port.specs[-1]['payload']['messages']
    flap_users = [m for m in messages if m['role'] == 'user'
                  and isinstance(m.get('content'), list)]
    assert len(flap_users) == 1, messages[-4:]
    urls = [p['image_url']['url'] for m in flap_users for p in m['content']
            if p.get('type') == 'image_url']
    assert len(urls) == 1, urls
    # 更早那一轮的用户消息折叠成占位文字（含图片名）
    earlier_users = [m for m in messages
                     if m['role'] == 'user' and isinstance(m.get('content'), str)]
    flat = '\n'.join(m['content'] for m in earlier_users)

    assert '[图片]' in flat and '第一张.png' in flat, flat

    listing = client.get(
        f"{BASE_URL}/agents/personal/conversations/{conv_id}/messages",
        headers=_headers(user)).get_json()
    assert listing['data']['total'] == 4


# ── 流式：首帧前被拒也降级，meta 帧带 fallback 给工具循环 ─────────

def test_stream_degrades_before_first_frame(client, db_session, monkeypatch,
                                           upload_root):
    """流式端点同样要在「上游不吃图」时降级，且降级事实经 meta 帧到达消息 metadata。

    这里走真实的 ``PlatformLLMPort.stream``（只把底层帧源换成脚本：第一次带图
    抛 400 STREAM_HTTP + image_url 文案，第二次纯文本正常）。
    """
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    image_id = _upload(client, user, "截图.png", PNG_1PX).get_json()['data']['id']

    from api import personal_agent_chat_host as host
    from personal_agent.contracts import ErrorCode, PersonalAgentError

    monkeypatch.setenv('PERSONAL_AGENT_LLM_BASE_URL', 'http://llm.invalid/v1')
    monkeypatch.setenv('PERSONAL_AGENT_LLM_API_KEY', 'k')
    monkeypatch.setenv('PERSONAL_AGENT_LLM_MODEL', 'text-only')

    seen = []

    def _fake_frames(_self, spec):
        messages = spec['payload']['messages']
        seen.append(messages)
        has_image = any(isinstance(m.get('content'), list) for m in messages)
        if has_image:
            raise PersonalAgentError(
                '模型返回 400: image_url is not supported by this model',
                ErrorCode.UNAVAILABLE,
                details={'error_code': 'STREAM_HTTP', 'status': 400})
        yield ('text_delta', '图片我看不了，但文件名是 截图.png。')

    monkeypatch.setattr(host.PlatformLLMPort, '_stream_frames', _fake_frames)
    monkeypatch.setattr(host.PlatformLLMPort, 'complete',
                        lambda _self, request: (_raise_no_complete()))

    resp = client.post(f"{BASE_URL}/agents/personal/chat/stream",
                       json={'text': '这张图里有什么？',
                             'attachments': [{'type': 'image', 'id': image_id}],
                             'with_tools': False},
                       headers=_headers(user))
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_data(as_text=True)
    assert '截图.png' in body
    # 第一次带图被拒，第二次剥图成功
    assert len(seen) == 2, seen
    assert any(isinstance(m.get('content'), list) for m in seen[0])
    assert not any(isinstance(m.get('content'), list) for m in seen[1])

    from models.personal_agent import PersonalAgentChatMessage
    row = (PersonalAgentChatMessage.query
           .filter(PersonalAgentChatMessage.role == 'assistant')
           .order_by(PersonalAgentChatMessage.id.desc()).first())
    assert row and (row.payload or {}).get('multimodal_fallback') is True, row.payload


def _raise_no_complete():
    raise AssertionError('流式端点不该回落到 complete()')


def test_oversize_and_count_limits_fall_back_to_text(client, db_session,
                                                    monkeypatch, upload_root):
    user = _make_user(db_session)
    _make_org(db_session, user)
    _provision(client, user)
    big = (PNG_1PX + b'\x00' * (2 * 1024 * 1024))  # >2MB 仍 ≤10MB
    big_id = _upload(client, user, "大图.png", big).get_json()['data']['id']
    small_ids = [_upload(client, user, f"图{i}.png", PNG_1PX).get_json()['data']['id']
                 for i in range(5)]

    port = CapturingPort()._install(monkeypatch)

    resp = _send(client, user, "看看这些图",
                 attachments=([{'type': 'image', 'id': big_id}]
                              + [{'type': 'image', 'id': i} for i in small_ids]))
    assert resp.status_code == 200, resp.get_json()
    messages = port.specs[-1]['payload']['messages']
    last_user = [m for m in messages if m['role'] == 'user'][-1]
    # 超大图不进多模态段，但要在文本里以占位出现（模型仍知道有这么一张图）
    assert isinstance(last_user['content'], list), last_user['content']
    text_part = ''.join(p.get('text', '') for p in last_user['content']
                        if p.get('type') == 'text')
    assert '[图片] 大图.png' in text_part, text_part
    image_parts = [p for p in last_user['content'] if p.get('type') == 'image_url']
    # 5 张小图里只送 4 张，大图不送
    assert len(image_parts) == 4, image_parts

    # 只发 4 张小图时恰好 4 张 image_url
    resp2 = _send(client, user, "再发四张",
                  attachments=[{'type': 'image', 'id': i} for i in small_ids[:4]])
    assert resp2.status_code == 200
    last = [m for m in port.specs[-1]['payload']['messages']
            if m['role'] == 'user'][-1]
    assert isinstance(last['content'], list)
    assert sum(1 for p in last['content'] if p.get('type') == 'image_url') == 4
