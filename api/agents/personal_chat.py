"""Personal Agent 对话 HTTP 端点。

挂在本平台既有的 ``agents_bp``（前缀 ``/todo-for-ai/api/v1/agents``）下，
路径与平台其它个人代理端点同族::

    用户视角
    GET    /personal/chat/status          模型是否就绪（绝不返回密钥）
    GET    /personal/conversations        会话列表
    POST   /personal/conversations        新建会话
    DELETE /personal/conversations/<id>   删除会话
    GET    /personal/conversations/<id>/messages   消息（支持 after_id 增量）
    POST   /personal/chat                 发言（落库 → 调模型 → 回包）
    POST   /personal/chat/digest          主动推送收件箱摘要

    运行时视角（agent 会话鉴权）
    POST   /agent/personal/chat           以个人代理身份发言（宿主工具受限）

响应沿用平台 ``ApiResponse`` 信封；错误仍由契约码映射（与既有个人代理端点一致）。
"""

from __future__ import annotations

import json

from flask import Response, request, stream_with_context

from personal_agent.contracts import ErrorCode, PersonalAgentError
from personal_agent.contracts_chat import ChatTurn

from ._shared import agents_bp, ApiResponse, get_current_user, unified_auth_required
from . import personal as _personal
from .. import personal_agent_chat_host as chat_host


def _body():
    payload = request.get_json(silent=True) if request.is_json else None
    return payload if isinstance(payload, dict) else {}


def _int_arg(name, default=None):
    value = request.args.get(name)
    if value in (None, ''):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise PersonalAgentError(f'{name} must be an integer')


def _int_field(payload, name, required=False):
    if name not in payload or payload[name] is None:
        if required:
            raise PersonalAgentError(f'{name} is required')
        return None
    try:
        return int(payload[name])
    except (TypeError, ValueError):
        raise PersonalAgentError(f'{name} must be an integer')


def _unknown(payload, allowed):
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        raise PersonalAgentError(f'unknown fields: {", ".join(unknown)}')


def _svc():
    return chat_host.service_for(get_current_user())


def _error(exc):
    return _personal._error(exc)


# ── 模型状态 ──────────────────────────────────────────────────────

@agents_bp.route('/personal/chat/status', methods=['GET'])
@unified_auth_required
def personal_chat_status():
    return ApiResponse.success(chat_host.describe_llm_status(),
                               'Personal agent chat status').to_response()


# ── 会话 ──────────────────────────────────────────────────────────

@agents_bp.route('/personal/conversations', methods=['GET'])
@unified_auth_required
def list_personal_conversations():
    try:
        data = _svc().list_conversations(
            get_current_user(),
            kind=request.args.get('kind') or None,
            task_id=_int_arg('task_id'),
            page=_int_arg('page', 1) or 1,
            per_page=_int_arg('per_page', 20) or 20,
        )
        return ApiResponse.success(data, 'Conversations retrieved').to_response()
    except PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/conversations', methods=['POST'])
@unified_auth_required
def create_personal_conversation():
    try:
        payload = _body()
        _unknown(payload, {'title', 'kind', 'task_id', 'project_id', 'metadata'})
        meta = payload.get('metadata') or {}
        if not isinstance(meta, dict):
            raise PersonalAgentError('metadata must be an object')
        conversation = _svc().create_conversation(
            get_current_user(),
            title=payload.get('title'),
            kind=payload.get('kind') or 'chat',
            task_id=_int_field(payload, 'task_id'),
            project_id=_int_field(payload, 'project_id'),
            metadata=meta,
        )
        return ApiResponse.success(conversation.to_dict(), 'Conversation created',
                                   code=201).to_response()
    except PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/conversations/<int:conversation_id>', methods=['PATCH'])
@unified_auth_required
def rename_personal_conversation(conversation_id: int):
    """给会话改名（空字符串表示清空标题）。"""
    try:
        payload = _body()
        _unknown(payload, {'title'})
        if 'title' not in payload:
            raise PersonalAgentError('title is required')
        from personal_agent.platform import chat_service as chat
        from .. import personal_agent_host as pa_host
        _, profile = pa_host.get_service()._owner_profile(
            pa_host.caller_from_user(get_current_user()), provision=True)
        conv = chat.rename_conversation(profile, conversation_id,
                                        str(payload.get('title') or ''))
        return ApiResponse.success(conv.to_dict(), 'Conversation renamed').to_response()
    except PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/conversations/<int:conversation_id>', methods=['DELETE'])
@unified_auth_required
def delete_personal_conversation(conversation_id: int):
    try:
        if not _svc().delete_conversation(get_current_user(), conversation_id):
            return ApiResponse.not_found('conversation not found').to_response()
        return ApiResponse.success({'id': conversation_id, 'deleted': True},
                                   'Conversation deleted').to_response()
    except PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/conversations/<int:conversation_id>/read',
                 methods=['POST'])
@unified_auth_required
def mark_personal_conversation_read(conversation_id: int):
    """置读：把会话已读水位推到指定消息（缺省 = 该会话最新一条）。

    主动推送/提醒落在 digest 会话里，前端打开会话后调这里清角标；
    属于别人的会话一律 404（不泄露存在性）。
    """
    try:
        payload = _body()
        _unknown(payload, {'message_id'})
        from api import personal_agent_digest as digest_mod
        result = digest_mod.mark_conversation_read(
            int(get_current_user().id), conversation_id,
            message_id=_int_field(payload, 'message_id', required=False))
        if result is None:
            return ApiResponse.not_found('conversation not found').to_response()
        return ApiResponse.success(result, 'Conversation marked read').to_response()
    except PersonalAgentError as e:
        return _error(e)


@agents_bp.route('/personal/conversations/<int:conversation_id>/messages',
                 methods=['GET'])
@unified_auth_required
def list_personal_conversation_messages(conversation_id: int):
    try:
        rows = _svc().list_messages(
            get_current_user(), conversation_id,
            after_id=_int_arg('after_id'),
            limit=_int_arg('limit', 50) or 50,
        )
        items = [row.to_dict() for row in rows]
        return ApiResponse.success({'items': items, 'total': len(items)},
                                   'Messages retrieved').to_response()
    except PersonalAgentError as e:
        return _error(e)


# ── 发言 ──────────────────────────────────────────────────────────

def _parse_turn(payload):
    _unknown(payload, {'text', 'conversation_id', 'task_id', 'project_id',
                       'attachments', 'metadata', 'with_tools'})
    text = (payload.get('text') or '').strip()
    if not text:
        raise PersonalAgentError('text is required')
    attachments = payload.get('attachments') or []
    if not isinstance(attachments, list):
        raise PersonalAgentError('attachments must be an array')
    attachments = _hydrate_attachment_refs(attachments)
    meta = payload.get('metadata') or {}
    if not isinstance(meta, dict):
        raise PersonalAgentError('metadata must be an object')
    return ChatTurn(
        text=text,
        conversation_id=_int_field(payload, 'conversation_id'),
        task_id=_int_field(payload, 'task_id'),
        project_id=_int_field(payload, 'project_id'),
        attachments=attachments,
        metadata=meta,
    )


def _hydrate_attachment_refs(attachments):
    """把上传得到的 ``{type:file_ref|image, id}`` 补成带正文的契约附件。

    客户端只传 ``id``：正文必须由服务器从自己的库里读，不能让客户端用
    ``text_excerpt`` 伪造一段「文件内容」。不属于本人的 id 静默跳过（与契约
    「一条坏引用不该打掉整轮对话」的口径一致）。其余旧形状原样透传。
    """
    if not attachments:
        return attachments
    from api.personal_agent_attachments import resolve_ref_for_chat
    user = get_current_user()
    out = []
    for raw in attachments:
        kind = ''
        if isinstance(raw, dict):
            kind = str(raw.get('type') or raw.get('kind') or '').strip().lower()
        if kind in ('file_ref', 'image') and isinstance(raw, dict):
            resolved = resolve_ref_for_chat(getattr(user, 'id', 0), raw)
            if resolved is not None:
                out.append({k: v for k, v in resolved.items() if k != 'kind'})
            continue
        out.append(raw)
    return out


@agents_bp.route('/personal/chat', methods=['POST'])
@unified_auth_required
def send_personal_chat():
    try:
        payload = _body()
        turn = _parse_turn(payload)
        reply = _svc().send(get_current_user(), turn,
                            with_tools=payload.get('with_tools', True) is not False)
        return ApiResponse.success(reply.to_dict(), 'Reply generated').to_response()
    except PersonalAgentError as e:
        return _error(e)


def _release_request_session() -> None:
    """归还当前请求线程的 DB 会话（流式端点专用）。

    Flask-SQLAlchemy 的 scoped session 绑定在 app context 上；流式响应把
    context 一直挂到响应结束，连接也就一直被占。流式端点只需要在**请求
    处理阶段**查库，开始转发字节后不再碰 DB，所以这里主动 remove。
    """
    try:
        from models import db as _db
        _db.session.remove()
    except Exception:  # noqa: BLE001 — 释放失败不应影响响应
        pass


def _sse(event: str, payload: dict) -> str:
    data = json.dumps(payload, ensure_ascii=False, default=str)
    return f'event: {event}\ndata: {data}\n\n'


@agents_bp.route('/personal/chat/stream', methods=['POST'])
@unified_auth_required
def send_personal_chat_stream():
    """流式发言（SSE）。

    事件：``delta``（正文增量）/ ``reasoning``（思考摘要）/ ``tool_start`` /
    ``tool_result`` / ``round`` / ``message``（最终落库消息）/ ``error`` /
    ``heartbeat``。前端用 fetch 流式读取（EventSource 不支持 POST）。
    """
    payload = _body()
    try:
        turn = _parse_turn(payload)
        svc = _svc()
        user = get_current_user()
        with_tools = payload.get('with_tools', True) is not False
    except PersonalAgentError as e:
        return _error(e)

    # 先在这里就归还（返回 Response 之前）：生成器是惰性的，放进 _generate
    # 里要等第一次 next 才执行，那时后续并发请求可能已经抢不到连接。
    _release_request_session()

    def _generate():
        # 流期间本线程只做字节转发，不再碰 DB（模型调用在 nova 后台线程里）。

        # 记账触发点：最终 message 帧里带 tokens（多轮循环已在上游合计）。
        # 记账只进内存审计缓冲（不在这里开连接，见 _record_usage 的说明）。
        try:
            for name, data in svc.stream(user, turn, with_tools=with_tools):
                if name == 'message' and isinstance(data, dict):
                    tokens_in = int(data.get('tokens_in') or 0)
                    tokens_out = int(data.get('tokens_out') or 0)
                    if tokens_in or tokens_out:
                        try:
                            chat_host.record_stream_usage(user, {
                                'prompt_tokens': tokens_in,
                                'completion_tokens': tokens_out,
                                'total_tokens': tokens_in + tokens_out,
                            })
                        except Exception:  # noqa: BLE001 — 记账失败不影响响应
                            pass
                yield _sse(name, data)
        except PersonalAgentError as e:
            yield _sse('error', {'message': str(e), 'code': e.code.value})
        except Exception as e:  # noqa: BLE001 — 流已开始，只能用事件报错
            yield _sse('error', {'message': str(e)[:500], 'code': 'internal_error'})
        yield _sse('done', {})

    return Response(stream_with_context(_generate()), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache',
                             'X-Accel-Buffering': 'no',
                             'Connection': 'keep-alive'})


@agents_bp.route('/personal/chat/digest', methods=['POST'])
@unified_auth_required
def personal_chat_digest():
    """手动「现在给我摘要」。

    与主动推送的区别：这是用户自己点出来的，``push.enabled=false`` 不影响它
    （关推送是「别主动打扰我」，不是「不许我要」）。响应里带上推送设置，
    前端可以据此提示「定时推送已关闭」。
    """
    try:
        payload = _body()
        _unknown(payload, {'force'})
        user = get_current_user()
        reply = _svc().run_digest(user, force=payload.get('force') is True)
        from api import personal_agent_digest as digest_mod
        from api import personal_agent_host as pa_host
        _, profile = pa_host.get_service()._owner_profile(
            pa_host.caller_from_user(user), provision=True)
        push = digest_mod.push_settings(profile)
        push_view = {
            'enabled': bool(push['enabled']),
            'interval_minutes': push['interval_minutes'],
            'scheduler_running': digest_mod.is_running(),
        }
        if reply is None:
            return ApiResponse.success({'pushed': False, 'push': push_view},
                                       'Nothing to report').to_response()
        data = reply.to_dict()
        data['pushed'] = True
        data['push'] = push_view
        return ApiResponse.success(data, 'Digest pushed').to_response()
    except PersonalAgentError as e:
        return _error(e)


# ── 用量与效果 ────────────────────────────────────────────────────

@agents_bp.route('/personal/insights', methods=['GET'])
@unified_auth_required
def personal_agent_insights():
    """助手到底干了多少活、坏在哪：会话/消息/失败率/tokens/工具/提醒。"""
    try:
        from .. import personal_agent_insights as insights
        data = insights.summarize(
            int(get_current_user().id),
            window_days=request.args.get('window_days'),
        )
        return ApiResponse.success(data, 'Personal agent insights').to_response()
    except PersonalAgentError as e:
        return _error(e)
