"""个人代理附件：服务器侧文件上传 / 下载 / 正文抽取。

在对话之前补齐「把东西丢给助手」这一步：用户上传一张截图或一份 PDF，
宿主负责落盘、抽取正文、按用户隔离保存元数据，再把引用（``id`` + ``url`` +
``text_excerpt``）交回给 ``POST /agents/personal/chat`` 的 ``attachments``。
契约层的 ``attachments_as_context`` 认 ``file_ref`` / ``image`` 两种形状，
把它们渲染成模型能读的段落——这样「我问的是这份文件」不再靠客户端自己
在本地读文件。

设计取舍：

- **只认白名单 + 大小预检**。和 ``api/tasks/routes_attachments.py`` 同一口径：
  ``Content-Length`` 先挡一次，落盘后再 ``stat`` 一次，两次都超限就删文件。
  类型嗅探看扩展名 + 魔数（图片必须真是图片），避免把 ``.png`` 伪装的
  任意二进制塞进磁盘。
- **落盘按用户分区**：``uploads/personal/<user_id>/<yyyymm>/``。下载端点只按
  ``(attachment_id, user_id)`` 取行，**永不拼客户端传来的路径**。
- **正文抽取是增强**：PDF 用 ``pypdf``（可选依赖，缺失或损坏时跳过），纯文本
  直接读。抽取结果进 ``text_excerpt``（截断在 ``TEXT_LIMIT``），不塞进对话正文，
  由契约层渲染。
- **不做 vision**：图片只返回 ``url``/``mime`` 元数据，多模态（image_url 段）
  是后续任务。这里的 ``type`` 已经分好（``image`` vs ``file_ref``），下游不用再猜。
"""

from __future__ import annotations

import base64
import os
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

from flask import current_app, request, send_file

from models import PersonalAgentAttachment, db

from .agents._shared import (
    agents_bp, ApiResponse, AuditLog, _client_ip, get_current_user,
    unified_auth_required,
)

# 单文件上限：比任务附件（20MB）更小——对话的附件是「上下文」，不是归档。
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
# 抽取正文上限（字符）：超出部分对模型的边际价值很低，只会挤占注意力。
TEXT_LIMIT = 20_000
# 每用户保留条数：超出后按「最旧且无引用」淘汰（引用计数由消息 payload 维护）。
MAX_PER_USER = 500
DOWNLOAD_URL_PREFIX = '/todo-for-ai/api/v1/agents/personal/attachments'

TEXT_EXTENSIONS = {'.txt', '.md', '.markdown', '.json', '.csv', '.log', '.yaml',
                   '.yml', '.py', '.js', '.ts', '.tsx', '.html', '.css', '.xml',
                   '.sh', '.sql', '.ini', '.toml'}
IMAGE_MAGIC = {
    b'\x89PNG\r\n\x1a\n': 'image/png',
    b'\xff\xd8\xff': 'image/jpeg',
    b'RIFF': 'image/webp',        # 需要再看 WEBP 标记
    b'GIF87a': 'image/gif',
    b'GIF89a': 'image/gif',
    b'BM': 'image/bmp',
}
PDF_MAGIC = b'%PDF-'
PDF_EXTENSIONS = {'.pdf'}
# 扩展名 → 首选 MIME（浏览器上传时 mimetype 常常是 application/octet-stream）
EXT_MIME = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.webp': 'image/webp', '.gif': 'image/gif', '.bmp': 'image/bmp',
    '.pdf': 'application/pdf', '.txt': 'text/plain', '.md': 'text/markdown',
    '.json': 'application/json', '.csv': 'text/csv', '.py': 'text/x-python',
    '.ts': 'text/typescript', '.tsx': 'text/typescript', '.js': 'text/javascript',
    '.html': 'text/html', '.css': 'text/css', '.xml': 'application/xml',
    '.yaml': 'text/yaml', '.yml': 'text/yaml', '.log': 'text/plain',
    '.sh': 'text/x-shellscript', '.sql': 'text/plain', '.ini': 'text/plain',
    '.toml': 'text/plain', '.markdown': 'text/markdown',
}


def _upload_root() -> str:
    return os.environ.get('PERSONAL_AGENT_UPLOAD_ROOT') or os.path.join(
        current_app.root_path, 'uploads', 'personal')


IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}


def _ext(filename: str) -> str:
    return os.path.splitext((filename or '').strip().lower())[1]


def _kind_for(filename: str) -> Optional[str]:
    """按扩展名分类；不支持时返回 None（调用方 400）。"""
    ext = _ext(filename)
    if ext in IMAGE_EXTENSIONS:
        return 'image'
    if ext in PDF_EXTENSIONS:
        return 'pdf'
    if ext in TEXT_EXTENSIONS:
        return 'text'
    return None


def _sniff(head: bytes, kind: str) -> bool:
    """魔数校验：扩展名说是什么，就得真是什么（防 .png 伪装的随机字节）。"""
    if kind == 'pdf':
        return head.startswith(PDF_MAGIC)
    if kind == 'image':
        for magic, _mime in IMAGE_MAGIC.items():
            if head.startswith(magic):
                # RIFF 头不足以证明是 WEBP（也可能是 WAV/AVI，虽然扩展名不允许）
                if magic == b'RIFF' and head[8:12] != b'WEBP':
                    continue
                return True
        return False
    # 文本：不做魔数（UTF-8 内容千变万化），但只允许白名单扩展名。
    return True


def _extract_text(path: str, kind: str) -> str:
    """抽取附件正文（失败返回空串——抽取是增强，不能把上传变成失败）。"""
    try:
        if kind == 'text':
            with open(path, 'rb') as fh:
                raw = fh.read()
            return _normalize_text(raw)[:TEXT_LIMIT]
        if kind == 'pdf':
            try:
                from pypdf import PdfReader
            except Exception:  # noqa: BLE001 — 可选依赖
                return ''
            reader = PdfReader(path)
            parts = []
            for page in reader.pages[:60]:
                try:
                    parts.append(page.extract_text() or '')
                except Exception:  # noqa: BLE001 — 单页坏页跳过
                    continue
            return _normalize_text('\n'.join(parts))[:TEXT_LIMIT]
    except Exception:  # noqa: BLE001
        return ''
    return ''


def _normalize_text(raw) -> str:
    if isinstance(raw, bytes):
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            text = raw.decode('utf-8', errors='ignore')
    else:
        text = raw or ''
    text = text.replace('\x00', '')
    return '\n'.join(line.rstrip() for line in text.splitlines()).strip()


def _abs_paths(attachment) -> str:
    return os.path.join(_upload_root(), attachment.file_path)


class _UploadRejected(ValueError):
    """落盘后的二次校验拒绝（大小/空文件/魔数），携带业务错误码。"""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


def _save_upload(user_id: int, uploaded, *, kind: str) -> PersonalAgentAttachment:
    root = os.path.join(_upload_root(), str(int(user_id)),
                        datetime.utcnow().strftime('%Y%m'))
    os.makedirs(root, exist_ok=True)
    stored_name = f'{uuid.uuid4().hex[:24]}{_ext(uploaded.filename)}'
    abs_path = os.path.join(root, stored_name)
    uploaded.save(abs_path)
    try:
        size = os.path.getsize(abs_path)
        if size > MAX_ATTACHMENT_BYTES:
            os.remove(abs_path)
            raise _UploadRejected('file too large', 'ATTACHMENT_TOO_LARGE')
        if size <= 0:
            os.remove(abs_path)
            raise _UploadRejected('empty file', 'ATTACHMENT_EMPTY_FILE')
        with open(abs_path, 'rb') as fh:
            head = fh.read(16)
        if not _sniff(head, kind):
            os.remove(abs_path)
            raise _UploadRejected('content does not match file type',
                                  'ATTACHMENT_CONTENT_MISMATCH')
        text = _extract_text(abs_path, kind)
        row = PersonalAgentAttachment(
            user_id=int(user_id),
            kind=kind,
            original_name=(uploaded.filename or '')[:255],
            stored_name=stored_name,
            file_path=os.path.relpath(abs_path, _upload_root()),
            size=size,
            mime=EXT_MIME.get(_ext(uploaded.filename)) or uploaded.mimetype,
            text_excerpt=text or None,
            excerpt_chars=len(text or ''),
        )
        db.session.add(row)
        db.session.commit()
        return row
    except Exception:
        if os.path.exists(abs_path):
            try:
                os.remove(abs_path)
            except OSError:
                pass
        raise


def _public_url(attachment) -> str:
    return f'{DOWNLOAD_URL_PREFIX}/{attachment.id}'


def attachment_view(attachment) -> Dict[str, Any]:
    """上传/列表统一返回形状（不含正文，正文用 text_preview 有选择地给）。"""
    data = attachment.to_dict()
    data['url'] = _public_url(attachment)
    data['name'] = attachment.original_name
    # 契约层的引用形状：客户端把整个对象塞进 chat 的 attachments 即可
    ref_type = 'image' if attachment.kind == 'image' else 'file_ref'
    data['type'] = ref_type
    data['attachment_ref'] = {
        'type': ref_type,
        'id': attachment.id,
        'name': attachment.original_name,
        'kind': attachment.kind,
        'mime': attachment.mime,
        'url': data['url'],
        'size': attachment.size,
        **({'text_excerpt': attachment.text_excerpt}
           if attachment.text_excerpt else {}),
    }
    return data


# ── 端点 ────────────────────────────────────────────────────────────

@agents_bp.route('/personal/attachments', methods=['POST'])
@unified_auth_required
def upload_personal_attachment():
    """上传一个附件（multipart/form-data，字段名 ``file``）。"""
    try:
        user = get_current_user()
        uploaded = request.files.get('file')
        if uploaded is None or not (uploaded.filename or '').strip():
            return ApiResponse.error('file is required', 400,
                                     error_details={'code': 'ATTACHMENT_FILE_MISSING'}
                                     ).to_response()
        kind = _kind_for(uploaded.filename)
        if kind is None:
            return ApiResponse.error(
                f'unsupported file type: {_ext(uploaded.filename) or "(none)"}',
                400, error_details={'code': 'ATTACHMENT_TYPE_UNSUPPORTED'},
            ).to_response()
        declared = request.content_length
        if declared and declared > MAX_ATTACHMENT_BYTES:
            return ApiResponse.error(
                f'file too large (max {MAX_ATTACHMENT_BYTES} bytes)', 400,
                error_details={'code': 'ATTACHMENT_TOO_LARGE'}).to_response()
        try:
            row = _save_upload(user.id, uploaded, kind=kind)
        except ValueError as exc:
            code = getattr(exc, 'code', 'ATTACHMENT_CONTENT_MISMATCH')
            return ApiResponse.error(str(exc), 400,
                                     error_details={'code': code}).to_response()
        _prune_user_attachments(user.id)
        AuditLog.record(action='personal_agent.attachment.uploaded',
                        resource_type='agent', resource_id=row.id,
                        actor_type='user', actor_user_id=user.id,
                        detail={'kind': row.kind, 'size': row.size},
                        ip_address=_client_ip())
        return ApiResponse.created(attachment_view(row),
                                   'Attachment uploaded').to_response()
    except Exception as exc:  # noqa: BLE001
        current_app.logger.warning('personal_agent.attachment.upload_failed: %s',
                                   exc)
        return ApiResponse.error('failed to store attachment', 500,
                                 error_details={'code': 'ATTACHMENT_STORE_FAILED'}
                                 ).to_response()


@agents_bp.route('/personal/attachments', methods=['GET'])
@unified_auth_required
def list_personal_attachments():
    user = get_current_user()
    rows = (PersonalAgentAttachment.query
            .filter(PersonalAgentAttachment.user_id == user.id)
            .order_by(PersonalAgentAttachment.id.desc()).limit(100).all())
    return ApiResponse.success(
        {'items': [attachment_view(r) for r in rows], 'total': len(rows)},
        'Attachments retrieved').to_response()


@agents_bp.route('/personal/attachments/<int:attachment_id>', methods=['GET'])
@unified_auth_required
def download_personal_attachment(attachment_id):
    """下载自己上传的附件；他人的文件一律 404（不泄漏存在性）。"""
    user = get_current_user()
    row = PersonalAgentAttachment.query.filter_by(
        id=int(attachment_id), user_id=int(user.id)).first()
    if row is None:
        return ApiResponse.not_found('attachment not found').to_response()
    path = _abs_paths(row)
    if not os.path.isfile(path):
        return ApiResponse.not_found('attachment file missing').to_response()
    as_download = request.args.get('download') in ('1', 'true', 'yes')
    return send_file(path, mimetype=row.mime or 'application/octet-stream',
                     as_attachment=as_download,
                     download_name=row.original_name or row.stored_name)


@agents_bp.route('/personal/attachments/<int:attachment_id>', methods=['DELETE'])
@unified_auth_required
def delete_personal_attachment(attachment_id):
    user = get_current_user()
    row = PersonalAgentAttachment.query.filter_by(
        id=int(attachment_id), user_id=int(user.id)).first()
    if row is None:
        return ApiResponse.not_found('attachment not found').to_response()
    path = _abs_paths(row)
    db.session.delete(row)
    db.session.commit()
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        current_app.logger.warning('personal_agent.attachment.unlink_failed id=%s',
                                   attachment_id)
    return ApiResponse.success({'id': int(attachment_id), 'deleted': True},
                               'Attachment deleted').to_response()


def _prune_user_attachments(user_id: int) -> None:
    """超过保留条数时删最旧的（磁盘是共享资源，对话附件不该无限堆积）。"""
    try:
        rows = (PersonalAgentAttachment.query
                .filter(PersonalAgentAttachment.user_id == int(user_id))
                .order_by(PersonalAgentAttachment.id.asc())
                .all())
        excess = len(rows) - MAX_PER_USER
        for row in rows[:max(0, excess)]:
            path = _abs_paths(row)
            db.session.delete(row)
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        if excess > 0:
            db.session.commit()
    except Exception:  # noqa: BLE001 — 清理失败不影响本次上传
        db.session.rollback()
        current_app.logger.warning('personal_agent.attachment.prune_failed')


def resolve_ref_for_chat(user_id: int, raw) -> Optional[Dict[str, Any]]:
    """把客户端传来的引用（``{type/id}``）解析成带正文的契约附件。

    客户端只该传 ``id``（或整个 ``attachment_ref``）；正文由服务器读盘，客户端
    不用也不能伪造 ``text_excerpt``。不属于本人的 id 视为无效引用（跳过，不报错
    —— 和契约层「一条写坏的引用不该把整轮对话打掉」的口径一致）。
    """
    if not isinstance(raw, dict):
        return None
    try:
        attachment_id = int(raw.get('id') or raw.get('attachment_id') or 0)
    except (TypeError, ValueError):
        return None
    if attachment_id <= 0:
        return None
    row = PersonalAgentAttachment.query.filter_by(
        id=attachment_id, user_id=int(user_id)).first()
    if row is None:
        return None
    out = dict(attachment_view(row)['attachment_ref'])
    out['title'] = row.original_name
    if out.get('type') == 'image':
        uri = _image_data_uri(row)
        if uri:
            out['image_url'] = uri
    return out


def _image_data_uri(row) -> Optional[str]:
    """把图片读成 data URI（>2MB 或不认识的 MIME 返回 None，不报错）。

    上限与契约层 ``image_segments`` 的 ``_IMAGE_MAX_BYTES`` 一致：超过就编码
    出来也必然被拒，白读 10MB 进内存；不编码但保留 ``size``，契约层据此说
    「太大」而不是「宿主没给数据」。
    """
    limit = 2 * 1024 * 1024
    try:
        if int(row.size or 0) > limit:
            return None
    except (TypeError, ValueError):
        pass
    mime = (row.mime or '').split(';')[0].strip().lower()
    if not mime.startswith('image/'):
        return None
    path = _abs_paths(row)
    try:
        with open(path, 'rb') as fh:
            raw = fh.read(limit + 1)
    except OSError:
        return None
    if not raw or len(raw) > limit:
        return None
    return f'data:{mime};base64,{base64.b64encode(raw).decode("ascii")}'


__all__ = ['attachment_view', 'resolve_ref_for_chat', 'MAX_ATTACHMENT_BYTES',
           'TEXT_LIMIT']
