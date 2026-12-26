"""个人代理附件上传/下载测试（api/personal_agent_attachments.py）。

覆盖：
1. 合法文件上传返回元数据（id/type/name/size/mime/url），下载可回取；
2. 超大 / 不支持类型 / 伪装魔数 → 400 且不落盘、不建行；
3. 越权读取他人附件 → 404（不泄漏存在性）；
4. 上传后的引用进入对话：``{type:file_ref,id}`` 由宿主补正文，能到达模型。

约定：不依赖外部模型（``PlatformLLMPort.complete`` 用脚本替身）；上传目录
用 ``PERSONAL_AGENT_UPLOAD_ROOT`` 指向 tmp_path，测试完随 tmp 一起清理。
"""

import io
import uuid

import pytest

BASE_URL = "/todo-for-ai/api/v1"


def _headers(user):
    from flask_jwt_extended import create_access_token
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _make_user(db_session, prefix="pa_att"):
    from models import User
    user = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
                email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io", name="附件用户")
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


def _upload(client, user, filename, content, mimetype="application/octet-stream"):
    return client.post(
        f"{BASE_URL}/agents/personal/attachments",
        data={"file": (io.BytesIO(content), filename)},
        content_type="multipart/form-data",
        headers=_headers(user),
    )


PNG_1PX = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
           + b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
           + b"\x1f\x15\xc4\x89" + b"\x00\x00\x00\nIDATx\x9cc\x00"
           + b"\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82")


@pytest.fixture
def upload_root(monkeypatch, tmp_path):
    monkeypatch.setenv("PERSONAL_AGENT_UPLOAD_ROOT", str(tmp_path))
    return tmp_path


class ScriptedLLM:
    """替换 ``PlatformLLMPort.complete``：记录请求，回固定文本。"""

    def __init__(self, text="收到。"):
        self.text = text
        self.requests = []

    def complete(self, request):
        from personal_agent.contracts_chat import LLMResult
        self.requests.append(request)
        return LLMResult(text=self.text, model="scripted")

    def _install(self, monkeypatch):
        from api import personal_agent_chat_host as host
        monkeypatch.setattr(host.PlatformLLMPort, "complete",
                            lambda _self, request: self.complete(request))
        return self


# ── #1 合法文件上传 + 元数据形状 ───────────────────────────────────

def test_upload_text_file_returns_metadata(client, db_session, upload_root):
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = _upload(client, user, "周报.md", "本周完成 A/B 两项\n下周做 C。".encode())
    assert resp.status_code == 201, resp.get_json()
    data = resp.get_json()["data"]
    assert set(["id", "kind", "original_name", "size", "mime", "url"]
               ).issubset(data), data
    assert data["kind"] == "text"
    assert data["original_name"] == "周报.md"
    assert data["size"] == len("本周完成 A/B 两项\n下周做 C。".encode())
    assert data["url"].endswith(f"/personal/attachments/{data['id']}")
    # 抽取正文只在预览/引用里出现，不在顶层乱塞
    assert "A/B" in (data['text_excerpt'] or '')
    assert data['attachment_ref']['type'] == 'file_ref'
    assert data['attachment_ref']['id'] == data['id']
    assert data['attachment_ref']['text_excerpt'].startswith('本周完成')
    # 磁盘上真的有文件，并且落在用户分区
    files = list(upload_root.rglob('*'))
    assert any(p.is_file() for p in files)
    assert str(user.id) in str(files[-1])


def test_upload_pdf_extracts_text(client, db_session, upload_root):
    """PDF 正文抽取：用 pypdf 造一份最小单页 PDF（可选依赖缺失时跳过）。"""
    pypdf = pytest.importorskip("pypdf")
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    # blank page 没有文本；这里只验证「能落盘 + 能下载 + kind=pdf」，
    # 正文抽取本身由下面的 _extract_text 单测覆盖（不依赖真实文字排版）。
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = _upload(client, user, "空白.pdf", buf.getvalue())
    assert resp.status_code == 201, resp.get_json()
    data = resp.get_json()["data"]
    assert data["kind"] == "pdf"
    assert data["mime"] == "application/pdf"
    assert data["attachment_ref"]["type"] == 'file_ref'


def test_upload_image_and_download(client, db_session, upload_root):
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = _upload(client, user, "截图.png", PNG_1PX, mimetype="image/png")
    assert resp.status_code == 201, resp.get_json()
    data = resp.get_json()["data"]
    assert data["kind"] == "image"
    assert data["attachment_ref"]["type"] == 'image'
    # 下载（默认 inline）：拿到的是原始字节
    dl = client.get(f"{BASE_URL}/agents/personal/attachments/{data['id']}",
                    headers=_headers(user))
    assert dl.status_code == 200
    assert dl.data[:8] == PNG_1PX[:8]
    assert dl.mimetype == "image/png"
    # 显式 download 时变成附件下载
    dl2 = client.get(
        f"{BASE_URL}/agents/personal/attachments/{data['id']}?download=1",
        headers=_headers(user))
    assert dl2.status_code == 200


# ── #1 边界：超大 / 类型 / 魔数 ─────────────────────────────────────

def test_too_large_is_rejected_and_not_persisted(client, db_session, upload_root):
    from api.personal_agent_attachments import MAX_ATTACHMENT_BYTES
    user = _make_user(db_session)
    _make_org(db_session, user)
    # 体积检查在落盘后也做一次：Content-Length 可以被客户端低报
    blob = b"a" * (MAX_ATTACHMENT_BYTES + 1)
    resp = _upload(client, user, "big.txt", blob)
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json()["error_details"]["code"] == "ATTACHMENT_TOO_LARGE"
    from models import PersonalAgentAttachment
    assert PersonalAgentAttachment.query.filter_by(user_id=user.id).count() == 0
    assert not any(p.is_file() for p in upload_root.rglob('*'))


def test_unsupported_extension_is_rejected(client, db_session, upload_root):
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = _upload(client, user, "malware.exe", b"MZ\x90\x00")
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json()["error_details"]["code"] == "ATTACHMENT_TYPE_UNSUPPORTED"
    assert not any(p.is_file() for p in upload_root.rglob('*'))


def test_fake_png_magic_is_rejected(client, db_session, upload_root):
    """扩展名说 png，内容却是乱码：既不能进多模态通道，也不能留盘。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = _upload(client, user, "fake.png", b"not really a png")
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json()["error_details"]["code"] == "ATTACHMENT_CONTENT_MISMATCH"
    assert not any(p.is_file() for p in upload_root.rglob('*'))


def test_empty_file_is_rejected(client, db_session, upload_root):
    """0 字节的「文件」没有可读内容，落盘只会占位。"""
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = _upload(client, user, "empty.txt", b"")
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json()["error_details"]["code"] == "ATTACHMENT_EMPTY_FILE"
    assert not any(p.is_file() for p in upload_root.rglob('*'))


def test_missing_file_field(client, db_session, upload_root):
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = client.post(f"{BASE_URL}/agents/personal/attachments",
                       data={}, content_type="multipart/form-data",
                       headers=_headers(user))
    assert resp.status_code == 400
    assert resp.get_json()["error_details"]["code"] == "ATTACHMENT_FILE_MISSING"


# ── #2 越权读取 ────────────────────────────────────────────────────

def test_other_users_attachment_is_404(client, db_session, upload_root):
    owner = _make_user(db_session, prefix="owner")
    _make_org(db_session, owner)
    intruder = _make_user(db_session, prefix="intruder")

    resp = _upload(client, owner, "私密.md", "只给 owner 看的".encode())
    attachment_id = resp.get_json()["data"]["id"]

    for path in (f"/personal/attachments/{attachment_id}",
                 f"/personal/attachments/{attachment_id}?download=1"):
        got = client.get(f"{BASE_URL}/agents{path}", headers=_headers(intruder))
        assert got.status_code == 404, got.get_json()

    # 他人也删不掉
    dele = client.delete(f"{BASE_URL}/agents/personal/attachments/{attachment_id}",
                         headers=_headers(intruder))
    assert dele.status_code == 404


def test_cannot_reference_others_attachment_in_chat(client, db_session,
                                                    upload_root, monkeypatch):
    """聊天里拿别人的附件 id 当引用：宿主应忽略该引用，而不是把正文喂给模型。"""
    owner = _make_user(db_session, prefix="ref_owner")
    _make_org(db_session, owner)
    intruder = _make_user(db_session, prefix="ref_intruder")
    _make_org(db_session, intruder)

    resp = _upload(client, owner, "机密.md", "SECRET-CANARY".encode())
    secret_id = resp.get_json()["data"]["id"]

    llm = ScriptedLLM()._install(monkeypatch)
    sent = client.post(f"{BASE_URL}/agents/personal/chat", json={
        "text": "帮我看看这个附件",
        "attachments": [{"type": "file_ref", "id": secret_id}],
    }, headers=_headers(intruder))
    assert sent.status_code == 200, sent.get_json()
    prompt = "\n".join(str(m.get('content') or '') for m in llm.requests[-1].messages)
    assert "SECRET-CANARY" not in prompt


# ── #2 引用进入对话 ────────────────────────────────────────────────

def test_file_ref_reaches_model_as_context(client, db_session, upload_root,
                                           monkeypatch):
    user = _make_user(db_session)
    _make_org(db_session, user)
    resp = _upload(client, user, "需求.md", "验收标准：必须先出结论。".encode())
    ref = resp.get_json()["data"]["attachment_ref"]

    llm = ScriptedLLM()._install(monkeypatch)
    sent = client.post(f"{BASE_URL}/agents/personal/chat", json={
        "text": "这份文件的核心要求是什么？",
        "attachments": [ref],
    }, headers=_headers(user))
    assert sent.status_code == 200, sent.get_json()
    prompt = "\n".join(str(m.get('content') or '') for m in llm.requests[-1].messages)
    assert "需求.md" in prompt
    # 客户端只传 id；正文由宿主从库里读，能到模型
    assert "必须先出结论" in prompt
    # 历史里也能回放（第二轮「刚才那份文件」不该变成猜）
    cid = sent.get_json()["data"]["conversation"]["id"]
    second = client.post(f"{BASE_URL}/agents/personal/chat", json={
        "text": "它要求什么来着？", "conversation_id": cid,
    }, headers=_headers(user))
    assert second.status_code == 200, second.get_json()
    prompt2 = "\n".join(str(m.get('content') or '') for m in llm.requests[-1].messages)
    assert "必须先出结论" in prompt2


# ── 直接单测：抽取与清理（不经 HTTP）──────────────────────────────

def test_extract_text_handles_binary_and_limits(tmp_path):
    from api.personal_agent_attachments import TEXT_LIMIT, _extract_text
    p = tmp_path / "a.txt"
    p.write_bytes(b"\x00hello\x00 \xe4\xb8\xad\xe6\x96\x87\n\n")
    text = _extract_text(str(p), 'text')
    assert text == "hello 中文"
    p2 = tmp_path / "long.txt"
    p2.write_text("y" * (TEXT_LIMIT + 500))
    assert len(_extract_text(str(p2), 'text')) == TEXT_LIMIT
    # 文件不存在 → 空串而不是抛错
    assert _extract_text(str(tmp_path / "missing.pdf"), 'pdf') == ''


def test_prune_keeps_newest_under_limit(client, db_session, upload_root,
                                        monkeypatch):
    from api import personal_agent_attachments as att
    from models import PersonalAgentAttachment
    user = _make_user(db_session)
    _make_org(db_session, user)
    # 用 monkeypatch 而不是直接赋值：模块级常量泄漏到后续用例会把别人的
    # 附件也顺手删掉（全量跑时才暴露的单测相互污染）。
    monkeypatch.setattr(att, 'MAX_PER_USER', 3)
    ids = []
    for i in range(5):
        resp = _upload(client, user, f"n{i}.md", f"第 {i} 份".encode())
        assert resp.status_code == 201, resp.get_json()
        ids.append(resp.get_json()["data"]["id"])
    rows = PersonalAgentAttachment.query.filter_by(user_id=user.id).all()
    assert len(rows) == 3
    kept = sorted(r.id for r in rows)
    assert kept == sorted(ids[-3:])
    # 被淘汰的文件也从磁盘消失
    files = [p.name for p in upload_root.rglob('*') if p.is_file()]
    assert len(files) == 3
