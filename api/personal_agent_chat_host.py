"""Personal Agent 对话宿主适配（api 层）。

把独立包里的对话契约接到本平台：

- ``llm_port``：走平台自带的 LLM 配置（``SystemSettings.get_llm_config``，
  OpenAI 兼容 ``/chat/completions``），并复用 ``services.ai.llm_service`` 的
  限流/预算/审计编排 —— 因此个人助理的调用与平台其他 AI 功能**同一套计量**，
  不会绕开工作区 token 预算。
- ``tool_host``：默认工具之外，注入本平台真正能「动手」的动作：
  ``create_task``（在用户可访问的项目里建任务）、``list_my_tasks``。
- ``SEED``：对话落库后通过现有 SSE 通道把 ``personal_agent.chat`` 事件推给
  前端，页面不用轮询。

本模块刻意不含业务规则：会话/消息/工具循环都在 ``personal_agent.platform.chat_service``。
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from flask import g

from personal_agent.contracts import ErrorCode, PersonalAgentError
from personal_agent.contracts_chat import (
    LLMRequest,
    LLMResult,
    LLMPort,
    LLMToolSpec,
    ToolCall,
    ToolHost,
)
from personal_agent.platform import chat_service as chat

from models import db
from services.ai.llm_service import llm_service

import models as _models

log = logging.getLogger(__name__)


def _stream_error_text(parsed) -> str:
    """把上游 ``event: error`` 的帧正文压成一句用户能读懂的话。

    网关的形态不统一：Sub2API 给 ``{"error": {"code","message"}}``，
    也有只给 ``{"error": "..."}`` 或顶层 ``{"message": ...}`` 的。这里
    尽量保住 code（限流 vs 鉴权要能区分），不把整段 JSON 甩给用户。
    """
    err = parsed.get('error') if isinstance(parsed, dict) else None
    if isinstance(err, str) and err.strip():
        return err.strip()[:300]
    if isinstance(err, dict):
        code = str(err.get('code') or '').strip()
        message = str(err.get('message') or err.get('type') or '').strip()
        if code and message:
            return f'{code}: {message}'[:300]
        return (code or message or '上游返回错误')[:300]
    message = str((parsed or {}).get('message') or '').strip()
    return (message or '上游返回错误')[:300]


_RETRY_BACKOFF_SECONDS = 1.0
# 首次之外最多重试几次（退避 1s → 2s → 4s，总等待 7s 以内）。
_MAX_RETRIES = 3

_RETRYABLE_ERROR_CODES = ('STREAM_NETWORK',)
_RATE_LIMIT_HINTS = ('concurrency', 'rate_limit', 'rate limit', 'too many',
                     'try again', 'retry', 'overloaded', 'busy')
_RETRYABLE_STATUS = (429, 500, 502, 503, 504)

# 非流式 call() 的错误码（services.ai.errors.AIErrorCode 的整数值）：
# 1003 限流 / 1004 超时 / 1005 网络。5xx 在平台侧被归成 9999 UNKNOWN_ERROR，
# 只能靠消息里的 "API returned 5xx" 认出来。
_RETRYABLE_AI_CODES = (1003, 1004, 1005)
_RETRYABLE_MESSAGE_HINTS = ('api returned 500', 'api returned 502',
                            'api returned 503', 'api returned 504',
                            'rate limit', 'timeout')

# 上游「不接受图片」的迹象：模型不支持 vision（400 报 image_url / image parts
# not supported），或网关直接拒绝多模态请求体。命中这些就剥图重发，而不是
# 把这个 4xx 当成限流去重试（重试同样的图只会再被拒一遍）。
_IMAGE_REJECTED_HINTS = ('image_url', 'image url', 'image input', 'vision',
                         'multimodal', 'multi-modal', 'image is not',
                         'image not supported', 'unsupported image',
                         "images are not supported", 'invalid content type',
                         'content type image')


def _looks_like_image_rejected(result: Dict[str, Any]) -> bool:
    """失败结果是不是「图片不被支持」（可剥图降级），而不是限流/鉴权。"""
    try:
        code = int(result.get('error_code'))
    except (TypeError, ValueError):
        code = None
    # 限流/鉴权/额度不是图片的问题：剥图重发没有意义
    if code in _RETRYABLE_AI_CODES or code in (1002, 1010, 1008):
        return False
    text = ' '.join(str(result.get(k) or '') for k in ('error', 'message')).lower()
    if not text:
        text = json.dumps(result.get('context') or {}, ensure_ascii=False).lower()
    return any(h in text for h in _IMAGE_REJECTED_HINTS)


def _stream_image_rejected(error) -> bool:
    """流式请求是不是因为「上游不吃图」被拒（且不是限流，可剥图重来）。"""
    details = getattr(error, 'details', None) or {}
    code = details.get('error_code')
    if code not in ('STREAM_HTTP', 'STREAM_ERROR'):
        return False
    if details.get('retryable'):
        return False
    status = details.get('status')
    if status is not None and not (400 <= int(status) < 500):
        return False
    text = str(error or '').lower()
    return any(h in text for h in _IMAGE_REJECTED_HINTS)


def _has_image_parts(messages) -> bool:
    return any(
        isinstance(m.get('content'), list)
        and any(isinstance(p, dict) and p.get('type') == 'image_url'
                for p in m['content'])
        for m in (messages or ()) if isinstance(m, dict)
    )


def _strip_image_parts(messages) -> Optional[List[Dict[str, Any]]]:
    """去掉 ``image_url`` 段，把该消息压回纯文本（保留文本段与占位）。"""
    out: List[Dict[str, Any]] = []
    changed = False
    for m in messages or ():
        if not isinstance(m, dict) or not isinstance(m.get('content'), list):
            out.append(m)
            continue
        kept = []
        for part in m['content']:
            if isinstance(part, dict) and part.get('type') == 'image_url':
                changed = True
                continue
            kept.append(part)
        text = '\n'.join(str(p.get('text') or '') for p in kept
                         if isinstance(p, dict) and p.get('type') == 'text')
        if not text.strip():
            text = '（本轮图片因模型不支持看图未能发送）'
        out.append({**m, 'content': text})
    return out if changed else None


def _llm_result_from(result: Dict[str, Any], *,
                     metadata: Optional[Dict[str, Any]] = None) -> LLMResult:
    """把 ``services.ai`` 的 call() 结果折成契约层的 ``LLMResult``。

    ``complete()`` 与多模态降级重发都要做同一件事，抽出来避免两处字段漂移
    （新增字段时漏改一处会让降级结果与正常结果形状不一致）。
    """
    usage = result.get('usage') or {}
    return LLMResult(
        text=result.get('data') or '',
        tool_calls=_tool_calls_from_openai(result.get('tool_calls')),
        model=result.get('model'),
        tokens_in=usage.get('prompt_tokens'),
        tokens_out=usage.get('completion_tokens'),
        finish_reason='tool_calls' if result.get('tool_calls') else 'stop',
        metadata=dict(metadata or {}),
    )


def _result_retryable(result: Dict[str, Any]) -> bool:
    """非流式 call() 的失败结果值不值得再试一次（限流/超时/5xx/网络）。"""
    try:
        code = int(result.get('error_code'))
    except (TypeError, ValueError):
        code = None
    if code in _RETRYABLE_AI_CODES:
        return True
    text = str(result.get('error') or '').lower()
    return any(h in text for h in _RETRYABLE_MESSAGE_HINTS)


def _backoff_seconds(retry_idx: int) -> float:
    """第 retry_idx 次重试前的等待（0 基）：1s、2s、4s。"""
    return _RETRY_BACKOFF_SECONDS * (2 ** max(0, int(retry_idx)))


def _rate_limited(parsed) -> bool:
    """错误帧是不是限流/瞬时过载（值得等两秒再试一次）。"""
    err = (parsed or {}).get('error')
    text = ''
    if isinstance(err, dict):
        text = f'{err.get("code") or ""} {err.get("type") or ""} {err.get("message") or ""}'
    elif isinstance(err, str):
        text = err
    text = text.lower()
    return any(h in text for h in _RATE_LIMIT_HINTS)


def _retryable(error: Optional[PersonalAgentError]) -> bool:
    """只有「还没开始输出、且明确是瞬时故障」才重试。

    鉴权失败、配置缺失、预算超限重试没有意义；已经吐出正文再重试会
    把同一段话重复给用户。
    """
    if error is None:
        return False
    details = error.details or {}
    if details.get('error_code') == 'STREAM_HTTP':
        return int(details.get('status') or 0) in _RETRYABLE_STATUS
    if details.get('error_code') in _RETRYABLE_ERROR_CODES:
        return True
    return bool(details.get('retryable'))


# ---------------------------------------------------------------------------
# 时区：提醒的 fire_at 由用户按本机时间说，库里存 UTC
# ---------------------------------------------------------------------------

UTC_TZ = timezone.utc


def _local_tz():
    """系统本地时区（含当前 DST 偏移）。"""
    return datetime.now().astimezone().tzinfo


def local_now() -> datetime:
    """当前本地 naive 时间（用户说「15:00」时的参照系）。"""
    return datetime.now()


def local_to_utc(moment: Optional[datetime]) -> Optional[datetime]:
    """本地 naive → UTC naive（与 ``datetime.utcnow()`` 同一表示，便于与库里比较）。"""
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_local_tz())
    return moment.astimezone(UTC_TZ).replace(tzinfo=None)


def utc_to_local(moment: Optional[datetime]) -> Optional[datetime]:
    """库里 UTC naive → 本地 naive（展示/回填给用户时用）。"""
    if moment is None:
        return None
    return moment.replace(tzinfo=UTC_TZ).astimezone(_local_tz()).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# LLM 端口：平台自带 LLM（OpenAI 兼容），复用限流/预算/审计
# ---------------------------------------------------------------------------

class PlatformLLMPort(LLMPort):
    """把 ``LLMRequest`` 转成平台 OpenAI 兼容调用，并返回结构化结果。

    ``service`` 默认是 ``services.ai.llm_service.llm_service``（可在测试里注入
    假的 ``call``）。模型/温度/上限来自平台 LLM 配置；用户在请求里覆盖上限时
    也受同一套预算护栏。
    """

    def __init__(self, user_id: int = 0, *, service=None, feature: str = 'personal_agent_chat'):
        self.user_id = int(user_id or 0)
        # 最近一次流式调用累计的用量（路由层据此同步记账）
        self.last_usage: Dict[str, Any] = {}
        # 最近一次调用是否发生了多模态降级（图片被上游拒绝 → 去掉图重发）。
        # 契约层 ``LLMResult.metadata`` 是 frozen dataclass，端口不能回写请求，
        # 只能随返回结果一起报；流式则用 ``meta`` 帧带出去。
        self.last_multimodal_fallback: Dict[str, Any] = {}
        self.service = service or ConfigAwareLLMService()
        self.feature = feature

    def complete(self, request: LLMRequest) -> LLMResult:
        self.last_multimodal_fallback = {}
        messages: List[Dict[str, Any]] = []
        if request.system:
            messages.append({'role': 'system', 'content': request.system})
        messages.extend(self._tool_aware_messages(request.messages))

        call_kwargs: Dict[str, Any] = dict(
            feature=self.feature,
            messages=messages,
            user_id=self.user_id,
            use_cache=False,  # 对话不缓存：同一句话在不同语境下答案不同
            cache_params=None,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
        )
        if request.tools:
            call_kwargs['tools'] = [
                {'type': 'function', 'function': spec.to_dict()}
                for spec in request.tools
            ]
        result: Dict[str, Any] = {}
        attempt_no = 0
        for attempt_no in range(1, _MAX_RETRIES + 2):
            result = self.service.call(**call_kwargs)
            if result.get('success'):
                break
            # 第一道自救：上游不吃图片（4xx「不支持 image_url」）时，把图剥掉
            # 用纯文本重发一次。用户问「图里有什么」至少还能得到「我看不到图，
            # 但文件名是 xxx」；直接抛错等于对话挂掉。
            if _looks_like_image_rejected(result) and _has_image_parts(call_kwargs['messages']):
                fallback = self._fallback_without_images(call_kwargs, result)
                if fallback is not None:
                    return fallback
            if not _result_retryable(result) or attempt_no > _MAX_RETRIES:
                break
            wait = _backoff_seconds(attempt_no - 1)
            log.warning('personal_agent.complete.retry attempt=%s wait=%ss reason=%s',
                        attempt_no, wait, str(result.get('error'))[:160])
            time.sleep(wait)
        if not result.get('success'):
            raise PersonalAgentError(
                result.get('error') or 'LLM call failed',
                ErrorCode.UNAVAILABLE,
                details={'error_code': result.get('error_code'),
                         'attempt': attempt_no,
                         'retryable': _result_retryable(result)},
            )
        return _llm_result_from(result, metadata=self.last_multimodal_fallback)

    # ── 多模态降级 ──────────────────────────────────────────
    def _fallback_without_images(self, call_kwargs: Dict[str, Any],
                                 failed: Dict[str, Any]) -> Optional[LLMResult]:
        """把请求里的多模态段折叠成文本占位，重发一次纯文本请求。

        不重试（这是一次有意的降级，再试同样的请求只会再被拒一遍）；
        降级结果写进 ``last_multimodal_fallback``，由调用方并进消息 metadata。
        """
        text_messages = _strip_image_parts(call_kwargs['messages'])
        if text_messages is None:
            return None
        self.last_multimodal_fallback = {
            'multimodal_fallback': True,
            'multimodal_fallback_reason':
                f'上游不接受图片内容（{str(failed.get("error") or "")[:160]}），已按纯文本重发',
        }
        try:
            result = self.service.call(**{**call_kwargs, 'messages': text_messages})
        except Exception:  # noqa: BLE001 — 降级请求本身失败，交回正常错误处理
            self.last_multimodal_fallback = {}
            return None
        if not result.get('success'):
            # 降级仍然失败：回到常规重试/错误路径，由外层决定怎么报。
            self.last_multimodal_fallback = {}
            return None
        return _llm_result_from(result, metadata=self.last_multimodal_fallback)

    # ── 流式 ────────────────────────────────────────────────
    def _stream_request(self, request: LLMRequest) -> Dict[str, Any]:
        """构造 OpenAI 兼容流式请求（工具、思考摘要、用量都打开）。"""
        try:
            from models import SystemSettings
            cfg = SystemSettings.get_llm_config() or {}
        except Exception:  # noqa: BLE001
            cfg = {}
        if not (cfg.get('api_key') and cfg.get('api_base') and cfg.get('model')):
            if env_llm_config_enabled():
                cfg = env_llm_config()
        if not (cfg.get('api_key') and cfg.get('api_base') and cfg.get('model')):
            raise PersonalAgentError('LLM 未配置', ErrorCode.UNAVAILABLE,
                                     details={'error_code': 'CONFIG_NOT_FOUND'})
        messages: List[Dict[str, Any]] = []
        if request.system:
            messages.append({'role': 'system', 'content': request.system})
        messages.extend(self._tool_aware_messages(request.messages))
        payload: Dict[str, Any] = {
            'model': cfg.get('model'),
            'messages': messages,
            'temperature': (request.temperature
                            if request.temperature is not None
                            else cfg.get('temperature', 0.7)),
            'max_tokens': request.max_tokens or cfg.get('max_tokens', 2000),
            'stream': True,
            'stream_options': {'include_usage': True},
        }
        if request.tools:
            payload['tools'] = [
                {'type': 'function', 'function': spec.to_dict()}
                for spec in request.tools
            ]
            payload['tool_choice'] = 'auto'
        return {
            'url': cfg.get('api_base', '').rstrip('/') + '/chat/completions',
            'payload': payload,
            'api_key': cfg.get('api_key', ''),
            'model': cfg.get('model'),
        }

    def _stream_frames(self, spec: Dict[str, Any]):
        """HTTP 层：把上游 SSE 帧解析成事件（纯 I/O，不含记账）。

        网关对单账号有并发限流（例如 Sub2API 的 gateway_concurrency_limit），
        几秒钟后就会恢复。这里对「限流 / 5xx / 连接中断」做指数退避重试
        （最多 ``_MAX_RETRIES`` 次：等 1s、2s、4s），用户不该因为一个瞬时的
        429 就白等一场；重试仍失败才把原因和尝试次数抛出去。
        """
        attempts = _MAX_RETRIES + 1
        last_error: Optional[PersonalAgentError] = None
        for attempt in range(attempts):
            last_error = None
            yielded = False
            try:
                for event in self._stream_attempt(spec):
                    yielded = True
                    yield event
                return
            except PersonalAgentError as exc:
                last_error = exc
            except Exception as exc:  # noqa: BLE001 — 连接中断也要能重试
                last_error = PersonalAgentError(
                    f'模型连接中断：{str(exc)[:200]}', ErrorCode.UNAVAILABLE,
                    details={'error_code': 'STREAM_NETWORK'})
            # 只要已经往用户那边产出过正文，就不能重试：那会重复输出。
            if yielded or not _retryable(last_error):
                last_error.details = {**(last_error.details or {}),
                                      'attempt': attempt + 1}
                raise last_error from None
            if attempt + 1 < attempts:
                wait = _backoff_seconds(attempt)
                log.warning('personal_agent.stream.retry attempt=%s wait=%ss reason=%s',
                            attempt + 1, wait, str(last_error)[:160])
                time.sleep(wait)
        # 所有尝试都失败：把总尝试次数带出来，消息 metadata 要能写明。
        last_error.details = {**(last_error.details or {}), 'attempt': attempts}
        raise last_error

    def _stream_attempt(self, spec: Dict[str, Any]):
        """单次请求：把上游 SSE 帧解析成事件。"""
        import json as _json
        import requests as _requests
        headers = {'Authorization': f'Bearer {spec["api_key"]}',
                   'Content-Type': 'application/json'}
        with _requests.post(spec['url'], headers=headers, json=spec['payload'],
                            stream=True, timeout=(30, 180)) as resp:
            if resp.status_code != 200:
                raise PersonalAgentError(
                    f'模型返回 {resp.status_code}: {(resp.text or "")[:300]}',
                    ErrorCode.UNAVAILABLE,
                    details={'error_code': 'STREAM_HTTP',
                             'status': resp.status_code})
            pending = b''
            data_lines: List[str] = []
            # 上游（网关/NLB）会用 `event: error` 包一层错误体，形状是
            # ``event: error`` + ``data: {"error": {...}}``。只认 data 行会把
            # 它当无关帧丢掉，结果 200 + 空正文，用户看到「done 但没内容」。
            event_name = ''
            for chunk in resp.raw.stream(8192, decode_content=True):
                if not chunk:
                    continue
                pending += chunk
                while b'\n' in pending:
                    raw_line, pending = pending.split(b'\n', 1)
                    line = raw_line.decode('utf-8', errors='replace').rstrip('\r')
                    if not line:
                        if not data_lines:
                            event_name = ''
                            continue
                        data = '\n'.join(data_lines)
                        name, data_lines = event_name, []
                        event_name = ''
                        if data == '[DONE]':
                            return
                        try:
                            parsed = _json.loads(data)
                        except _json.JSONDecodeError:
                            continue
                        if name == 'error' or parsed.get('error'):
                            raise PersonalAgentError(
                                _stream_error_text(parsed),
                                ErrorCode.UNAVAILABLE,
                                details={'error_code': 'STREAM_ERROR',
                                         'event': name or 'error',
                                         'retryable': _rate_limited(parsed)})
                        if parsed.get('usage'):
                            yield ('usage', parsed['usage'])
                        choice = (parsed.get('choices') or [{}])[0] or {}
                        delta = choice.get('delta') or {}
                        if delta.get('reasoning_content'):
                            yield ('reasoning_delta', delta['reasoning_content'])
                        if delta.get('content'):
                            yield ('text_delta', delta['content'])
                        for tc in delta.get('tool_calls') or ():
                            yield ('tool_call_delta', tc)
                        continue
                    if line.startswith(':'):
                        continue  # SSE 注释/心跳
                    if line.startswith('event:'):
                        event_name = line[6:].strip()
                        continue
                    if line.startswith('data:'):
                        data_lines.append(line[5:].lstrip(' '))

    def _relay_frames(self, spec: Dict[str, Any], collected_usage: Dict[str, Any]):
        """透传上游事件，顺带把 usage 累加进 ``collected_usage``。

        正常路径与多模态降级重放共用一个实现：两处各写一份 for 循环时，
        新增事件类型（如 reasoning）容易只改一处，导致降级后用量漏记。
        """
        for event in self._stream_frames(spec):
            if event[0] == 'usage':
                usage = event[1] or {}
                for k in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
                    collected_usage[k] = collected_usage.get(k, 0) + int(usage.get(k) or 0)
            yield event

    def stream(self, request: LLMRequest):
        """增量产出事件（形状见契约 ``StreamingLLMPort``）。

        复用 ``llm_service`` 的限流/预算护栏：开工前先跑两道闸，超限直接抛
        ``UNAVAILABLE``——流式不能绕开预算。
        """
        # 1) 预算/限流（与 call() 同一套护栏）
        try:
            from models import User
            from services.ai.llm_service import collect_token_budget_violations
            user = (db.session.get(User, self.user_id) if self.user_id else None)
            workspace_ids = []
            if user is not None:
                from models import Organization, OrganizationMember
                workspace_ids = [
                    row[0] for row in db.session.query(OrganizationMember.organization_id)
                    .filter(OrganizationMember.user_id == user.id).all()]
                owned = [row[0] for row in db.session.query(Organization.id)
                         .filter(Organization.owner_id == user.id).all()]
                workspace_ids = list({int(w) for w in workspace_ids + owned if w})
            violations = collect_token_budget_violations(workspace_ids) if workspace_ids else []
        except Exception:  # noqa: BLE001 — 护栏查询失败不阻断（与 call() 一致）
            violations = []
        if violations:
            top = violations[0]
            raise PersonalAgentError(
                f"工作区 token 预算超限：{top['used']}/{top['limit']}（{top['period']}）",
                ErrorCode.UNAVAILABLE,
                details={'error_code': 'BUDGET_EXCEEDED'})

        spec = self._stream_request(request)
        # 多模态：首帧之前先降级探路。流已经开始产出字节后再重发会重复输出，
        # 所以「上游不吃图」必须在第一帧之前判定：先发一个极小的纯文本探测请求？
        # 不行——那会白花一次模型调用。实际做法是：带图的请求如果在**第一帧之前**
        # 被 4xx 拒绝（错误码 STREAM_HTTP / 图片被拒），剥掉图重建 spec 重来一次。
        self.last_multimodal_fallback = {}
        fallback_applied = False
        # 计量：流式结束后按 usage 落一条 ai_request_logs，与 call() 同口径
        # （预算读的就是这张表；不记账等于流式白嫖）。
        started = time.time()
        collected_usage: Dict[str, Any] = {}
        error_text: Optional[str] = None
        try:
            yield ('meta', {'model': spec['model']})
            produced_before_error = False
            try:
                for event in self._relay_frames(spec, collected_usage):
                    produced_before_error = True
                    yield event
            except PersonalAgentError as exc:
                if (not fallback_applied and not produced_before_error
                        and _stream_image_rejected(exc)
                        and _has_image_parts(spec['payload']['messages'])):
                    text_messages = _strip_image_parts(spec['payload']['messages'])
                    if text_messages is not None:
                        fallback_applied = True
                        self.last_multimodal_fallback = {
                            'multimodal_fallback': True,
                            'multimodal_fallback_reason':
                                f'上游不接受图片内容（{str(exc)[:160]}），已按纯文本重发',
                        }
                        spec = {**spec, 'payload': {**spec['payload'],
                                                    'messages': text_messages}}
                        # 降级事实要到达外层：工具循环读 meta 帧落进消息 metadata
                        yield ('meta', dict(self.last_multimodal_fallback))
                        for event in self._relay_frames(spec, collected_usage):
                            yield event
                        return
                raise
        except BaseException as exc:  # noqa: BLE001 — 中断也要记账
            error_text = str(exc) or type(exc).__name__
            # 记账放 finally（见下）；这里只补错误信息
            raise
        finally:
            self.last_usage = dict(collected_usage)
            # 在这里（生成器收尾）记账：同线程、同 session，最可靠。
            # 客户端提前断开时 finally 仍会执行（生成器被 GC 时触发 close）。
            if collected_usage or error_text:
                self._record_usage(context_usage=collected_usage,
                                   started=started, error=error_text)

    def _record_usage(self, *, context_usage: Dict[str, Any], started: float,
                      error: Optional[str] = None) -> None:
        """把一次流式调用的用量写进审计缓冲（由定时线程批量落库）。

        **不在这里同步 commit**：流式跑在后台线程里，平台 SQLite/MySQL 的
        连接池很小（QueuePool size 5）。流未结束时同线程再开一个连接去写，
        并发几条流就会把池打满（实测报 QueuePool limit ... timed out），
        连带普通请求一起失败。审计缓冲本就是为此设计的：内存里排队，
        10 秒批量落库一次，预算读的是落库后的 ai_request_logs。
        """
        try:
            import uuid as _uuid
            from services.ai.errors import AIErrorCode, AIRequestContext
            from services.ai.llm_service import llm_service

            if not context_usage and not error:
                return
            prompt_tokens = int((context_usage or {}).get('prompt_tokens') or 0)
            completion_tokens = int((context_usage or {}).get('completion_tokens') or 0)
            ctx = AIRequestContext(
                request_id=f'ai-{_uuid.uuid4().hex[:16]}-{int(started)}',
                user_id=self.user_id or 0,
                user_email='',
                feature=self.feature,
            )
            ctx.prompt_tokens = prompt_tokens
            ctx.completion_tokens = completion_tokens
            ctx.total_tokens = int((context_usage or {}).get('total_tokens')
                                   or prompt_tokens + completion_tokens)
            ctx.latency_ms = (time.time() - started) * 1000
            if error:
                ctx.error_code = AIErrorCode.NETWORK_ERROR
                ctx.error_message = error[:500]
            llm_service.audit_logger.log(ctx)
        except Exception:  # noqa: BLE001 — 记账失败不能影响用户对话
            logging.getLogger(__name__).warning(
                "stream usage record failed", exc_info=True)

    @staticmethod
    def _tool_aware_messages(messages) -> List[Dict[str, Any]]:
        """把契约消息（含 assistant.tool_calls / tool 结果）序列化成请求形状。

        ``services.ai`` 目前只转发 role/content；工具循环需要把
        ``tool_calls`` 与 ``tool_call_id`` 也带上，否则模型看不到自己上次的
        工具请求与结果。这里只做透传，不做改写。

        ``content`` 允许是段数组（多模态：``[{'type':'text'}, {'type':'image_url'}]``），
        必须原样放行——``content or ''`` 会把空内容吞掉，但非空数组是合法形状。
        """
        out: List[Dict[str, Any]] = []
        for m in messages or ():
            content = m.get('content')
            if not isinstance(content, (str, list)):
                content = '' if content is None else str(content)
            item = {'role': m.get('role') or 'user', 'content': content}
            if m.get('tool_calls'):
                item['tool_calls'] = m['tool_calls']
            if m.get('tool_call_id'):
                item['tool_call_id'] = m['tool_call_id']
            if m.get('name'):
                item['name'] = m['name']
            out.append(item)
        return out


class ConfigAwareLLMService:
    """包装平台 ``LLMService``：数据库没配 LLM 时退回环境变量配置。

    计费/审计仍走原服务；只是 ``_get_config`` 少一层「没配就不给用」的拦截，
    让本地/演示也能用 env 指定的模型。
    """

    def __init__(self, inner=None):
        self._inner = inner or llm_service

    def call(self, **kwargs):
        import os
        try:
            from models import SystemSettings
            configured = bool((SystemSettings.get_llm_config() or {}).get('api_key'))
        except Exception:  # noqa: BLE001
            configured = False
        if configured:
            return self._inner.call(**kwargs)
        cfg = env_llm_config()
        if not (cfg.get('api_key') and cfg.get('api_base') and cfg.get('model')):
            return self._inner.call(**kwargs)

        saved = self._inner._get_config

        def _override():
            return dict(cfg)

        self._inner._get_config = _override
        try:
            return self._inner.call(**kwargs)
        finally:
            self._inner._get_config = saved


# ---------------------------------------------------------------------------
# 工具宿主：平台动作（建任务 / 列任务）
# ---------------------------------------------------------------------------

_TASK_TOOLS: tuple = (
    LLMToolSpec(
        name='create_task',
        description='在你的某个项目里创建一条新任务。标题必填；'
                    'content 用 Markdown 写清楚背景/步骤/验收标准。',
        parameters={
            'type': 'object',
            'properties': {
                'title': {'type': 'string', 'description': '任务标题（简洁明确）'},
                'content': {'type': 'string', 'description': '任务正文（Markdown）'},
                'project_id': {'type': 'integer', 'description': '项目 ID；不给则用默认项目'},
                'priority': {
                    'type': 'string',
                    'enum': ['low', 'medium', 'high', 'urgent'],
                    'description': '优先级，默认 medium',
                },
                'due_date': {'type': 'string', 'description': 'ISO 日期，如 2026-12-20'},
            },
            'required': ['title'],
        },
    ),
    LLMToolSpec(
        name='current_time',
        description='获取服务器当前日期时间（含星期几与时区）。涉及「本周五」「明天」等相对时间时先调用它。',
        parameters={'type': 'object', 'properties': {}},
    ),
    LLMToolSpec(
        name='update_task',
        description='更新你名下某条任务的字段：标题、正文、状态、优先级、截止日期。',
        parameters={
            'type': 'object',
            'properties': {
                'task_id': {'type': 'integer', 'description': '任务 ID'},
                'title': {'type': 'string'},
                'content': {'type': 'string'},
                'status': {'type': 'string',
                           'enum': ['todo', 'in_progress', 'review', 'done', 'blocked']},
                'priority': {'type': 'string', 'enum': ['low', 'medium', 'high', 'urgent']},
                'due_date': {'type': 'string', 'description': 'ISO 日期，如 2026-12-19'},
            },
            'required': ['task_id'],
        },
    ),
    LLMToolSpec(
        name='set_reminder',
        description='设置一条到点提醒（例如「今天 15:00 提醒我回评审意见」）。'
                    '时间用服务器的本地时间；「下午三点」这类相对说法先用 current_time 算好。',
        parameters={
            'type': 'object',
            'properties': {
                'content': {'type': 'string', 'description': '提醒内容'},
                'fire_at': {'type': 'string',
                            'description': '触发时间，ISO 本地时间，如 2026-12-18 15:00'},
                'repeat': {'type': 'string', 'enum': ['none', 'daily'],
                           'description': '重复规则，默认 none'},
                'task_id': {'type': 'integer', 'description': '可选：关联任务'},
            },
            'required': ['content', 'fire_at'],
        },
    ),
    LLMToolSpec(
        name='list_reminders',
        description='列出你尚未触发的提醒。',
        parameters={'type': 'object', 'properties': {}},
    ),
    LLMToolSpec(
        name='cancel_reminder',
        description='取消一条提醒。',
        parameters={
            'type': 'object',
            'properties': {'reminder_id': {'type': 'integer'}},
            'required': ['reminder_id'],
        },
    ),
    LLMToolSpec(
        name='get_task',
        description='读取你名下某条任务详情（正文、状态、优先级、截止）。动手改完后用它回读核实。',
        parameters={
            'type': 'object',
            'properties': {'task_id': {'type': 'integer', 'description': '任务 ID'}},
            'required': ['task_id'],
        },
    ),
    LLMToolSpec(
        name='list_my_tasks',
        description='列出你名下最近的任务与状态（按截止日期排，最近要交的在前）。',
        parameters={
            'type': 'object',
            'properties': {
                'status': {'type': 'string',
                           'description': '只看某个状态：todo/in_progress/review/done/blocked'},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20},
            },
        },
    ),
    LLMToolSpec(
        name='list_overdue_tasks',
        description='列出你名下已过期（超过截止日期且未完成）的任务。'
                    '用户问「有什么拖了/逾期了」时用它，而不是逐条目测。',
        parameters={
            'type': 'object',
            'properties': {
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20,
                          'description': '最多返回多少条，默认 10'},
            },
        },
    ),
    LLMToolSpec(
        name='search_tasks',
        description='按关键词在你名下任务里搜索（标题和正文都匹配）。'
                    '问「上次那个关于 X 的任务」时先搜，别凭记忆猜 ID。',
        parameters={
            'type': 'object',
            'properties': {
                'keyword': {'type': 'string', 'description': '关键词（必填）'},
                'status': {'type': 'string',
                           'description': '只看某个状态：todo/in_progress/review/done/blocked'},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20},
            },
            'required': ['keyword'],
        },
    ),
    LLMToolSpec(
        name='complete_task',
        description='把你名下某条任务标记为已完成（status=done、完成度 100%、记录完成时间）。'
                    '用户说「X 做完了」时用它；只改状态用 update_task 也行，'
                    '但这个工具会一并补齐完成度与完成时间。',
        parameters={
            'type': 'object',
            'properties': {
                'task_id': {'type': 'integer', 'description': '任务 ID'},
                'note': {'type': 'string',
                         'description': '可选：完成说明，会追加到任务正文末尾'},
            },
            'required': ['task_id'],
        },
    ),
)

# 工具 → 技能开关映射（``profile.settings.skills``）。没列出的注入工具
# 默认归 ``tasks``；``current_time`` 是纯事实查询，永远可用，显式声明 None。
_TOOL_SKILLS: dict = {
    'create_task': 'tasks',
    'update_task': 'tasks',
    'get_task': 'tasks',
    'list_my_tasks': 'tasks',
    'list_overdue_tasks': 'tasks',
    'search_tasks': 'tasks',
    'complete_task': 'tasks',
    'set_reminder': 'reminders',
    'list_reminders': 'reminders',
    'cancel_reminder': 'reminders',
    'current_time': None,
}


class PlatformToolHost(ToolHost):
    """在默认工具（收件箱/记忆）之上，追加平台动作。"""

    def __init__(self, user, profile, *, conversation_id=None):
        self.user = user
        self.profile = profile
        # 当前会话：提醒等动作要落回用户正在说话的那条线程。
        # 允许传可调用对象：首轮发言时会话是在执行过程中才被创建的，
        # 构造工具宿主时还拿不到 id。
        self._conversation_ref = conversation_id
        self._base = chat.HostToolHost(
            profile, user,
            extra_tools=_TASK_TOOLS,
            extra_runners={
                'create_task': self._create_task,
                'list_my_tasks': self._list_my_tasks,
                'list_overdue_tasks': self._list_overdue_tasks,
                'search_tasks': self._search_tasks,
                'complete_task': self._complete_task,
                'current_time': self._current_time,
                'update_task': self._update_task,
                'get_task': self._get_task,
                'set_reminder': self._set_reminder,
                'list_reminders': self._list_reminders,
                'cancel_reminder': self._cancel_reminder,
            },
            skill_of=_TOOL_SKILLS)

    @property
    def conversation_id(self):
        ref = self._conversation_ref
        return ref() if callable(ref) else ref

    def specs(self):
        return self._base.specs()

    def run(self, name: str, arguments: Dict[str, Any]) -> str:
        return self._base.run(name, arguments)

    # ── 动作实现 ───────────────────────────────────────────
    def _resolve_project(self, project_id) -> Any:
        Project = _models.Project
        if project_id is not None:
            project = db.session.get(Project, int(project_id))
            if project is None:
                raise PersonalAgentError(f'项目 {project_id} 不存在', ErrorCode.NOT_FOUND)
        elif getattr(self.profile, 'default_project_id', None):
            project = db.session.get(Project, int(self.profile.default_project_id))
            if project is None:
                raise PersonalAgentError('默认项目不存在，请在个人代理设置里重新指定',
                                         ErrorCode.NOT_FOUND)
        else:
            raise PersonalAgentError(
                '没有指定项目；请在个人代理里设置默认项目，或在调用时给 project_id',
                ErrorCode.INVALID_ARGUMENT)
        if not _project_accessible(self.user, project):
            raise PersonalAgentError('无权在该项目中创建任务', ErrorCode.ACCESS_DENIED)
        return project

    def _create_task(self, arguments: Dict[str, Any]) -> str:
        Task = _models.Task
        title = (arguments.get('title') or '').strip()
        if not title:
            raise PersonalAgentError('title is required')
        project = self._resolve_project(arguments.get('project_id'))
        content = (arguments.get('content') or '').strip()
        priority = (arguments.get('priority') or 'medium').lower()
        due = _parse_due_date(arguments.get('due_date'))
        try:
            task = Task.create(
                project_id=project.id,
                # 任务归**说话的人**，而不是项目所有者：此前写成
                # project.owner_id，导致在别人项目里建的任务不归自己，
                # 助手事后「列我的任务」看不到自己刚建的。
                owner_id=self.user.id,
                title=title[:500],
                content=content,
                status=_models.TaskStatus.TODO,
                priority=_models.TaskPriority(priority),
                due_date=due,
                revision=1,
                is_ai_task=False,
                creator_id=self.user.id,
                created_by=self.user.email,
            )
            db.session.flush()
            project.last_activity_at = datetime.utcnow()
            db.session.commit()
        except ValueError:
            db.session.rollback()
            raise PersonalAgentError(f'未知优先级：{priority}')
        due_text = (f'，截止 {task.due_date.strftime("%Y-%m-%d")}'
                    if task.due_date else '')
        return (f'已创建任务 #{task.id}「{task.title}」'
                f'（项目 {project.id}，优先级 {priority}{due_text}）')

    def _list_my_tasks(self, arguments: Dict[str, Any]) -> str:
        Task = _models.Task
        limit = max(1, min(20, int(arguments.get('limit') or 8)))
        query = Task.query.filter(Task.owner_id == int(self.user.id))
        status = (arguments.get('status') or '').strip()
        if status:
            try:
                query = query.filter(Task.status == _models.TaskStatus(status))
            except ValueError:
                raise PersonalAgentError(f'未知状态：{status}')
        # 先按截止日期（有截止的在前，越近越前），再按 id 新到旧。此前只按
        # id 排序，「今天要交的」会淹没在最近创建的一堆任务里。
        rows = (query
                .order_by(Task.due_date.is_(None), Task.due_date.asc(), Task.id.desc())
                .limit(limit).all())
        if not rows:
            return '（没有符合条件的任务）'
        lines = []
        for t in rows:
            due = (f'，截止 {t.due_date.strftime("%Y-%m-%d")}'
                   if getattr(t, 'due_date', None) else '，无截止日期')
            overdue = '，已逾期' if getattr(t, 'is_overdue', False) else ''
            lines.append(f'- #{t.id} {t.title}（{_enum(t.status)}，'
                         f'{_enum(t.priority)}{due}{overdue}）')
        return '\n'.join(lines)

    def _list_overdue_tasks(self, arguments: Dict[str, Any]) -> str:
        Task = _models.Task
        limit = max(1, min(20, int(arguments.get('limit') or 10)))
        rows = (Task.query
                .filter(Task.owner_id == int(self.user.id))
                .filter(Task.due_date.isnot(None))
                .filter(Task.due_date < datetime.utcnow())
                .filter(Task.status != _models.TaskStatus.DONE)
                .filter(Task.status != _models.TaskStatus.CANCELLED)
                .order_by(Task.due_date.asc())
                .limit(limit).all())
        if not rows:
            return '（没有已逾期的任务，都还赶得上）'
        lines = []
        for t in rows:
            days = (datetime.utcnow() - t.due_date).days
            lines.append(f'- #{t.id} {t.title}（{_enum(t.status)}，'
                         f'截止 {t.due_date.strftime("%Y-%m-%d")}，逾期 {max(0, days)} 天）')
        return '\n'.join(lines)

    def _search_tasks(self, arguments: Dict[str, Any]) -> str:
        Task = _models.Task
        keyword = (arguments.get('keyword') or '').strip()
        if not keyword:
            raise PersonalAgentError('keyword is required')
        limit = max(1, min(20, int(arguments.get('limit') or 8)))
        query = Task.query.filter(Task.owner_id == int(self.user.id))
        status = (arguments.get('status') or '').strip()
        if status:
            try:
                query = query.filter(Task.status == _models.TaskStatus(status))
            except ValueError:
                raise PersonalAgentError(f'未知状态：{status}')
        query = query.filter(
            db.or_(Task.title.contains(keyword), Task.content.contains(keyword)))
        rows = query.order_by(Task.id.desc()).limit(limit).all()
        if not rows:
            return f'（没找到包含「{keyword}」的任务）'
        lines = []
        for t in rows:
            due = (f'，截止 {t.due_date.strftime("%Y-%m-%d")}'
                   if getattr(t, 'due_date', None) else '')
            lines.append(f'- #{t.id} {t.title}（{_enum(t.status)}，'
                         f'{_enum(t.priority)}{due}）')
        return '\n'.join(lines)

    def _complete_task(self, arguments: Dict[str, Any]) -> str:
        Task = _models.Task
        task_id = arguments.get('task_id')
        if task_id is None:
            raise PersonalAgentError('task_id is required')
        task = db.session.get(Task, int(task_id))
        if task is None or int(task.owner_id or 0) != int(self.user.id):
            raise PersonalAgentError(f'任务 #{task_id} 不存在或不属于你',
                                     ErrorCode.NOT_FOUND)
        if task.status == _models.TaskStatus.DONE:
            return f'任务 #{task.id}「{task.title}」之前就已经完成了。'
        note = str(arguments.get('note') or '').strip()
        if note:
            body = (task.content or '').rstrip()
            stamp = local_now().strftime('%Y-%m-%d %H:%M')
            task.content = (body + f'\n\n【完成于 {stamp}】{note[:2000]}').strip()
        # 统一走模型自己的 complete()：完成度、完成时间、状态一处改齐。
        task.complete()
        task.revision = (task.revision or 1) + 1
        db.session.commit()
        done_at = utc_to_local(task.completed_at or datetime.utcnow())
        return (f'已完成任务 #{task.id}「{task.title}」'
                f'（完成于 {done_at.strftime("%Y-%m-%d %H:%M")}）')


    # ── 提醒（REST 与 LLM 工具共用同一路径，见 reminders 小节） ──
    def _set_reminder(self, arguments: Dict[str, Any]) -> str:
        row = set_reminder_for_user(
            self.user,
            profile=self.profile,
            content=arguments.get('content'),
            fire_at=arguments.get('fire_at'),
            repeat=arguments.get('repeat'),
            task_id=arguments.get('task_id'),
            conversation_id=getattr(self, 'conversation_id', None),
        )
        when = utc_to_local(row.fire_at)
        return (f'已设置提醒 #{row.id}：{when.strftime("%Y-%m-%d %H:%M")} — {row.content}'
                + ('（每天重复）' if row.repeat == 'daily' else ''))

    def _list_reminders(self, arguments: Dict[str, Any]) -> str:
        rows = list_reminders_for_user(self.user)
        if not rows:
            return '（没有待触发的提醒）'
        return '\n'.join(
            f'- #{r.id} {utc_to_local(r.fire_at).strftime("%Y-%m-%d %H:%M")} — {r.content}'
            for r in rows)

    def _cancel_reminder(self, arguments: Dict[str, Any]) -> str:
        row = cancel_reminder_for_user(self.user, arguments.get('reminder_id'))
        return f'已取消提醒 #{row.id}'

    def _get_task(self, arguments: Dict[str, Any]) -> str:
        Task = _models.Task
        task_id = arguments.get('task_id')
        if task_id is None:
            raise PersonalAgentError('task_id is required')
        task = db.session.get(Task, int(task_id))
        if task is None or int(task.owner_id or 0) != int(self.user.id):
            raise PersonalAgentError(f'任务 #{task_id} 不存在或不属于你',
                                     ErrorCode.NOT_FOUND)
        due = task.due_date.strftime('%Y-%m-%d') if task.due_date else '无'
        content = (task.content or '').strip()
        if len(content) > 1500:
            content = content[:1500] + '…'
        return (f'#{task.id} {task.title}\n状态：{_enum(task.status)}｜'
                f'优先级：{_enum(task.priority)}｜截止：{due}\n'
                f'正文：\n{content or "（空）"}')

    def _current_time(self, arguments: Dict[str, Any]) -> str:
        now = local_now()
        weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
        offset = now.astimezone().strftime('%z')
        offset = f'{offset[:3]}:{offset[3:]}' if offset else '+00:00'
        return (f'{now.strftime("%Y-%m-%d %H:%M")}（{weekdays[now.weekday()]}，'
                f'时区 UTC{offset}）。用户说的「15:00」都按这个本地时间来理解。')

    def _update_task(self, arguments: Dict[str, Any]) -> str:
        Task = _models.Task
        task_id = arguments.get('task_id')
        if task_id is None:
            raise PersonalAgentError('task_id is required')
        task = db.session.get(Task, int(task_id))
        if task is None or int(task.owner_id or 0) != int(self.user.id):
            raise PersonalAgentError(f'任务 #{task_id} 不存在或不属于你',
                                     ErrorCode.NOT_FOUND)
        changed = []
        if arguments.get('title'):
            task.title = str(arguments['title']).strip()[:500]
            changed.append('标题')
        if arguments.get('content') is not None:
            task.content = str(arguments['content'])
            changed.append('正文')
        if arguments.get('priority'):
            try:
                task.priority = _models.TaskPriority(arguments['priority'])
            except ValueError:
                raise PersonalAgentError(f'未知优先级：{arguments["priority"]}')
            changed.append(f'优先级={arguments["priority"]}')
        if arguments.get('status'):
            try:
                task.status = _models.TaskStatus(arguments['status'])
            except ValueError:
                raise PersonalAgentError(f'未知状态：{arguments["status"]}')
            changed.append(f'状态={arguments["status"]}')
        if arguments.get('due_date'):
            try:
                task.due_date = datetime.fromisoformat(
                    str(arguments['due_date']).replace('Z', '+00:00')).replace(tzinfo=None)
            except ValueError:
                raise PersonalAgentError(f'截止日期格式不对：{arguments["due_date"]}')
            changed.append(f'截止={arguments["due_date"]}')
        if not changed:
            return '（没有需要更新的字段）'
        task.revision = (task.revision or 1) + 1
        db.session.commit()
        return f'已更新任务 #{task.id}「{task.title}」：' + '、'.join(changed)


# ---------------------------------------------------------------------------
# 提醒：REST 端点与 LLM 工具共用（客户端不必依赖模型才能设提醒）
# ---------------------------------------------------------------------------

REMINDER_REPEAT_VALUES = ('none', 'daily')


def _reminder_owner_profile(user, profile=None):
    """提醒必须挂在用户的个人代理上：没有就给一次 provision。"""
    if profile is not None:
        return profile
    from personal_agent.platform.service import provision
    profile, _created = provision(user)
    return profile


def parse_reminder_fire_at(raw) -> datetime:
    """把用户说的触发时间解析成**本地 naive 时间**。

    支持 ``2026-12-25 15:00``、``2026-12-25T15:00``、带秒、带 ``Z``/偏移。
    带偏移的时间先换算到本地，避免出现「说好的 15 点，实际 23 点」。
    """
    text = str(raw or '').strip()
    if not text:
        raise PersonalAgentError('fire_at is required')
    # 只给「15:00」时按今天算：用户说「下午三点提醒我」就是这个意思，
    # 让调用方（网页/MCP/CLI）自己去拼日期只会拼错。
    if len(text) <= 8 and ':' in text and '-' not in text and '/' not in text:
        text = f'{local_now().strftime("%Y-%m-%d")} {text}'
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        raise PersonalAgentError(
            f'时间格式不对：{text}（用 2026-12-18 15:00 或 2026-12-18T15:00）')
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(_local_tz()).replace(tzinfo=None)
    return parsed


def set_reminder_for_user(user, *, profile=None, content=None, fire_at=None,
                          repeat=None, task_id=None, conversation_id=None):
    """建一条提醒。时间按用户本机时间口径解释，库里存 UTC。"""
    from models import PersonalAgentReminder
    profile = _reminder_owner_profile(user, profile)

    text = str(content or '').strip()
    if not text:
        raise PersonalAgentError('content is required')
    if len(text) > 2000:
        text = text[:2000]

    when_local = parse_reminder_fire_at(fire_at)

    rule = str(repeat or 'none').strip().lower()
    if rule not in REMINDER_REPEAT_VALUES:
        raise PersonalAgentError(f'未知重复规则：{rule}（可用 none / daily）')

    # 每天重复的提醒，今天这个点已经过了就顺延到明天——「每天 9:30 站会」
    # 下午才设上完全正常，报错只会让人以为设不成。
    if when_local < local_now():
        if rule == 'daily':
            while when_local < local_now():
                when_local = when_local + timedelta(days=1)
        else:
            raise PersonalAgentError(
                f'提醒时间已过去：{when_local.strftime("%Y-%m-%d %H:%M")}。'
                '既然已经过了，请直接说明要做什么，或用「明天/稍后」重新定。')
    when_utc = local_to_utc(when_local)

    task = None
    if task_id is not None:
        Task = _models.Task
        task = db.session.get(Task, int(task_id))
        if task is None or int(task.owner_id or 0) != int(user.id):
            raise PersonalAgentError(f'任务 #{task_id} 不存在或不属于你',
                                     ErrorCode.NOT_FOUND)

    row = PersonalAgentReminder(
        user_id=int(user.id),
        agent_id=int(profile.agent_id),
        conversation_id=int(conversation_id) if conversation_id else None,
        task_id=int(task_id) if task_id is not None else None,
        content=text,
        fire_at=when_utc,
        status='pending',
        repeat=rule,
        payload={},
        created_by=f'user:{user.id}',
    )
    db.session.add(row)
    db.session.commit()
    return row


def list_reminders_for_user(user, *, include_fired: bool = False, limit: int = 50):
    """列提醒：默认只看 pending，按触发时间升序。"""
    from models import PersonalAgentReminder
    query = PersonalAgentReminder.query.filter(
        PersonalAgentReminder.user_id == int(user.id))
    if not include_fired:
        query = query.filter(PersonalAgentReminder.status == 'pending')
    return query.order_by(PersonalAgentReminder.fire_at.asc()) \
        .limit(max(1, min(200, int(limit or 50)))).all()


def cancel_reminder_for_user(user, reminder_id) -> Any:
    """取消一条 pending 提醒；已触发/已取消的不是错误，原样说明。"""
    from models import PersonalAgentReminder
    if reminder_id is None:
        raise PersonalAgentError('reminder_id is required')
    try:
        rid = int(reminder_id)
    except (TypeError, ValueError):
        raise PersonalAgentError('reminder_id 必须是整数')
    row = db.session.get(PersonalAgentReminder, rid)
    if row is None or int(row.user_id) != int(user.id):
        raise PersonalAgentError(f'提醒 #{rid} 不存在或不属于你',
                                 ErrorCode.NOT_FOUND)
    if row.status == 'cancelled':
        return row
    if row.status != 'pending':
        raise PersonalAgentError(
            f'提醒 #{rid} 已经是 {row.status} 状态，无法取消',
            ErrorCode.CONFLICT)
    row.status = 'cancelled'
    db.session.commit()
    return row


def reminder_to_dict(row) -> Dict[str, Any]:
    """给客户端的提醒视图：本地时间口径，并带上与当前时间的距离。"""
    fire_local = utc_to_local(row.fire_at)
    data = row.to_dict()
    data.pop('user_id', None)
    data.pop('agent_id', None)
    data['fire_at_local'] = fire_local.isoformat()
    data['seconds_left'] = (
        int((row.fire_at - datetime.utcnow()).total_seconds())
        if row.status == 'pending' else None
    )
    return data


def _tool_calls_from_openai(raw) -> tuple:
    """OpenAI ``tool_calls`` → 契约 ``ToolCall``（参数是 JSON 字符串）。"""
    calls = []
    for i, item in enumerate(raw or ()):
        if not isinstance(item, dict):
            continue
        fn = item.get('function') or {}
        args = fn.get('arguments')
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError:
                args = {'_raw': args}
        calls.append(ToolCall(
            name=fn.get('name') or '',
            arguments=args if isinstance(args, dict) else {'_raw': args},
            call_id=item.get('id') or f'call_{i}',
        ))
    return tuple(calls)


def _parse_due_date(raw):
    """把模型给的截止日期解析成 naive datetime。

    支持 ``2026-12-20`` / ``2026-12-20 18:00`` / ISO 带时区；空值返回 None。
    死日期不能悄悄丢掉——此前 create_task 收了 due_date 却根本没写库，
    用户以为定了截止，事后「按截止排」全是无期限。
    """
    text = str(raw or '').strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        raise PersonalAgentError(
            f'截止日期格式不对：{text}（用 2026-12-20 或 2026-12-20 18:00）')
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(_local_tz()).replace(tzinfo=None)
    return parsed


def _project_accessible(user, project) -> bool:
    try:
        return bool(user.can_access_project(project))
    except Exception:  # noqa: BLE001 — 某些宿主版本没有该方法
        return project.owner_id == user.id


def _enum(value) -> str:
    return getattr(value, 'value', value)


# ---------------------------------------------------------------------------
# 服务门面：契约 / 宿主的粘合
# ---------------------------------------------------------------------------

# ── 记忆抽取（抽取式沉淀：只记「值得记住的事实」） ────────────────

# 命中这些词才值得花一次小模型调用去抽取：日常寒暄/问答不该沉淀，
# 「以后/记住/偏好」这类话才是长期有效的事实。
_MEMORY_HINT_WORDS = ('记住', '记一下', '记得', '以后', '之后都', '今后',
                      '别再', '不要再', '每次', '一律', '偏好', '我喜欢',
                      '我不喜欢', '默认', '习惯', '称呼我', '叫我')

_MEMORY_EXTRACT_PROMPT = (
    '你是记忆抽取器。判断下面这轮对话里有没有**值得长期记住、以后还会用到**的'
    '事实（用户偏好、规矩、称呼、习惯），有就输出一个 JSON 对象，没有就只输出 '
    'null。\n'
    'JSON 字段：kind（只能是 preference/rule/insight/pattern/solution/summary 之'
    '一）、title（不超过 40 字，概括这条要求）、content（一两句话写清事实本身）、'
    'confidence（0-100，越明确越高）。\n'
    '不要编造：对话里没说的事不能写；只是提问/寒暄/一次性的任务安排不算长期事实。\n\n'
    '【用户】{user}\n【助手】{reply}'
)


def memory_extract_enabled() -> bool:
    """开关：抽取会给「命中候选词」的对话多一次小模型调用。

    默认开启（不开就没有任何质量治理，记忆库会被整段对话流水灌满）；
    只有命中 ``_MEMORY_HINT_WORDS`` 的轮次才会真的调用，寒暄/问答不花额度。
    ``PERSONAL_AGENT_MEMORY_EXTRACT=0``（或 false/off/no）显式关闭。
    """
    raw = os.environ.get('PERSONAL_AGENT_MEMORY_EXTRACT')
    if raw is None:
        return True
    return str(raw).strip().lower() not in ('0', 'false', 'off', 'no')


def parse_memory_json(text) -> Optional[Dict[str, Any]]:
    """把抽取器的模型输出解析成 dict；``null``/空/坏 JSON 一律 None。

    小模型即使被要求「只输出 JSON」也常带解释文字或 ```` ```json ```` 围栏，
    直接 ``json.loads`` 会整轮抽取失败（等于白花一次调用还什么都没记）。
    """
    raw = str(text or '').strip()
    if not raw or raw.lower() == 'null':
        return None
    candidates = [raw]
    fenced = raw.split('```')
    candidates.extend(part.strip().removeprefix('json').strip()
                      for part in fenced[1::2])
    for candidate in candidates:
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _memory_extractor(llm, user_id, profile=None):
    """构造给契约层 ``send()`` 的抽取器；关闭时返回 None（旧行为）。

    ``settings.skills.memory`` 关闭时同样返回 None：否则用户关掉「记忆」，
    对话沉淀照样往记忆库写——开关只在读端生效、写端照旧，就不成立。
    """
    if not memory_extract_enabled():
        return None
    if profile is not None:
        try:
            if not chat.resolve_skills(profile).get('memory', True):
                return None
        except Exception:  # noqa: BLE001 — 读开关失败不该阻断对话
            log.debug('personal_agent.memory_extract.skill_lookup_failed', exc_info=True)

    def _extract(turn_text: str, reply_text: str):
        text = (turn_text or '').strip()
        if not text:
            return None
        # 低成本的候选过滤：没有「长期事实」意味的话不花模型调用。
        if not any(w in text for w in _MEMORY_HINT_WORDS):
            return None
        try:
            result = llm.service.call(
                feature='personal_agent_memory_extract',
                messages=[{'role': 'user', 'content': _MEMORY_EXTRACT_PROMPT.format(
                    user=_clip(text, 800), reply=_clip(reply_text or '', 800))}],
                user_id=user_id,
                use_cache=False,
                temperature=0.0,
                max_tokens=300,
                response_format='json',
            )
        except Exception:  # noqa: BLE001 — 抽取是增强，失败即「不记」
            log.warning('personal_agent.memory_extract.call_failed', exc_info=True)
            return None
        if not result.get('success'):
            return None
        return parse_memory_json(result.get('data') or '')

    return _extract


def service_for(user) -> '_ChatAdapter':
    return _ChatAdapter(user)


def _clip(text: str, limit: int) -> str:
    text = (text or '').strip()
    return text[:limit] + ('…' if len(text) > limit else '')


class _ChatAdapter:
    """把 ``personal-agent`` 的对话函数包装成 ``PersonalAgentChatService`` 形状。"""

    def __init__(self, user):
        self.user = user

    def _profile(self):
        from . import personal_agent_host as host
        _, profile = host.get_service()._owner_profile(
            host.caller_from_user(self.user), provision=True)
        return self.user, profile

    # 会话 ---------------------------------------------------------
    def list_conversations(self, user, *, kind=None, task_id=None,
                           page=1, per_page=20):
        _, profile = self._profile()
        data = chat.list_conversations(profile, kind=kind, task_id=task_id,
                                       page=page, per_page=per_page)
        items = [c.to_dict() for c in data['items']]
        data['items'] = self._fill_unread(user, items)
        return data

    def _fill_unread(self, user, items):
        """按会话已读水位补算未读：契约层的 ``Conversation.unread`` 恒为 0。

        主动推送与提醒都落在 ``kind=digest`` 会话里，没有这一步，聊天页
        永远看不出「助手给我推了几条还没看」。整页一次 SQL 算完，不逐条查库。
        """
        if not items:
            return items
        try:
            from api import personal_agent_digest as digest_mod
            uid = int(getattr(user, 'id', 0) or 0)
            counts = digest_mod.conversation_unread_map(uid)
            for item in items:
                item['unread'] = int(counts.get(int(item.get('id') or 0), 0))
        except Exception:  # noqa: BLE001 — 角标算不出来不该让列表整个挂掉
            log.debug('personal_agent.unread_lookup_failed', exc_info=True)
        return items

    def create_conversation(self, user, *, title=None, kind='chat', task_id=None,
                            project_id=None, metadata=None):
        _, profile = self._profile()
        return chat.create_conversation(profile, title=title, kind=kind,
                                        task_id=task_id, project_id=project_id,
                                        metadata=metadata)

    def delete_conversation(self, user, conversation_id: int) -> bool:
        _, profile = self._profile()
        return chat.delete_conversation(profile, conversation_id)

    def list_messages(self, user, conversation_id: int, *, after_id=None, limit=50):
        _, profile = self._profile()
        return chat.list_messages(profile, conversation_id,
                                  after_id=after_id, limit=limit)

    # 发言 ---------------------------------------------------------
    def _tool_host(self, owner, profile, turn, with_tools):
        if not with_tools:
            # 无工具模式没有注入动作，但内置的收件箱/记忆同样受技能开关约束：
            # 否则「关掉 inbox」在带工具与不带工具两条路径上行为不一致。
            return chat.HostToolHost(profile, owner, extra_tools=())
        # 传可调用对象：动作执行时再解析「当前是哪个会话」（首轮发言会新建会话）
        def _resolve_conv():
            if turn.conversation_id is not None:
                conv = chat.get_conversation(turn.conversation_id)
                return getattr(conv, 'id', None)
            try:
                from models import PersonalAgentConversation
                row = (PersonalAgentConversation.query
                       .filter(PersonalAgentConversation.user_id == owner.id)
                       .order_by(PersonalAgentConversation.id.desc()).first())
                return getattr(row, 'id', None)
            except Exception:  # noqa: BLE001
                return None
        return PlatformToolHost(owner, profile, conversation_id=_resolve_conv)

    def send(self, user, turn, *, with_tools: bool = True):
        owner, profile = self._profile()
        llm = PlatformLLMPort(owner.id)
        host = self._tool_host(owner, profile, turn, with_tools)
        reply = chat.send(profile, owner, turn, llm=llm, tool_host=host,
                          memory_extractor=_memory_extractor(llm, owner.id, profile))
        _notify_sse(owner, reply)
        return reply

    def stream(self, user, turn, *, with_tools: bool = True):
        """流式发言：产出 ``(event_name, payload)``（合同见 ``stream_reply``）。"""
        owner, profile = self._profile()
        self._user = owner
        llm = PlatformLLMPort(owner.id)
        self._llm = llm
        host = self._tool_host(owner, profile, turn, with_tools)
        usage_acc: Dict[str, int] = {}
        for name, payload in chat.stream_reply(
                profile, owner, turn, llm=llm, tool_host=host,
                memory_extractor=_memory_extractor(llm, owner.id, profile)):
            if name == 'usage' and isinstance(payload, dict):
                for k in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
                    if payload.get(k):
                        usage_acc[k] = usage_acc.get(k, 0) + int(payload[k])
            yield name, payload
        self._last_usage = usage_acc

    def run_digest(self, user, *, force: bool = False):
        owner, profile = self._profile()
        return chat.run_digest(profile, owner, PlatformLLMPort(owner.id), force=force)


def record_stream_usage(user, usage) -> None:
    """路由层用：把一次流式调用的累计用量写进 ai_request_logs（同步）。"""
    if not usage:
        return
    port = PlatformLLMPort(int(getattr(user, 'id', 0) or 0))
    port._record_usage(context_usage=usage, started=time.time())


def _notify_sse(owner, reply) -> None:
    """把新消息推到前端 SSE（失败不影响落库结果）。"""
    try:
        from api.agents._shared import flush_sse_notifications, _queue_sse
        payload = {
            'conversation_id': reply.conversation.id,
            'message_id': reply.assistant_message.id,
            'role': reply.assistant_message.role,
            'status': reply.assistant_message.status,
            'content': _clip(reply.assistant_message.content, 4000),
        }
        _queue_sse(owner.id, 'personal_agent.chat', payload)
        flush_sse_notifications()
    except Exception:  # noqa: BLE001 — SSE 是增强
        pass


# ---------------------------------------------------------------------------
# 平台 LLM 配置缺失时的环境变量兜底（用于本地/演示起一个可用模型）
# ---------------------------------------------------------------------------

_ENV_LLM_KEYS = (
    'PERSONAL_AGENT_LLM_BASE_URL', 'PERSONAL_AGENT_LLM_API_KEY',
    'PERSONAL_AGENT_LLM_MODEL', 'PERSONAL_AGENT_LLM_TEMPERATURE',
)


def env_llm_config_enabled() -> bool:
    import os
    return bool(os.environ.get('PERSONAL_AGENT_LLM_BASE_URL')
                and os.environ.get('PERSONAL_AGENT_LLM_MODEL'))


def env_llm_config() -> Dict[str, Any]:
    """从进程环境构造 LLM 配置（不落库、不打印密钥）。

    用途：数据库里没有 ``llm_config`` 时（本地演示、临时联调），让个人助理
    真的能用。生产应走管理员在系统设置里配置的平台 LLM 配置。
    """
    import os
    return {
        'provider': 'openai',
        'api_base': os.environ.get('PERSONAL_AGENT_LLM_BASE_URL', '').rstrip('/'),
        'api_key': os.environ.get('PERSONAL_AGENT_LLM_API_KEY', ''),
        'model': os.environ.get('PERSONAL_AGENT_LLM_MODEL', ''),
        'temperature': float(os.environ.get('PERSONAL_AGENT_LLM_TEMPERATURE', '0.6')),
        'max_tokens': int(os.environ.get('PERSONAL_AGENT_LLM_MAX_TOKENS', '2000')),
        'timeout': 120,
    }


def describe_llm_status() -> Dict[str, Any]:
    """给前端展示的模型状态（绝不输出密钥）。"""
    try:
        from models import SystemSettings
        config = SystemSettings.get_llm_config() or {}
    except Exception:  # noqa: BLE001 — 表未建/无上下文
        config = {}
    source = 'system_settings'
    if not config.get('api_key') or not config.get('api_base'):
        if env_llm_config_enabled():
            config = env_llm_config()
            source = 'env'
    return {
        'configured': bool(config.get('api_key') and config.get('api_base')
                           and config.get('model')),
        'source': source,
        'model': config.get('model'),
        'provider': config.get('provider'),
    }
