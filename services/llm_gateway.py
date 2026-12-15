"""LLM 网关（metered 等级，BUDGET_CONTROL_DESIGN §3.5.1）

平台侧的 Anthropic 兼容转发层。它把任务预算的**计量权收回平台**：

- 校验单任务绑定的 ``LlmGatewayToken``（Agent 进程拿不到上游 key）；
- 请求前按已用 + 预算判定，超限直接 402 ``BUDGET_EXCEEDED``（不接触上游）；
- 响应里的 usage 转成 ``llm_call_metrics`` 行（与 runtime 遥测同表同口径）；
- 上游故障/超时 fail-open（放行并标记），绝不把预算保证变成可用性事故。

上游凭据来自部署环境（``LLM_GATEWAY_UPSTREAM_BASE_URL`` /
``LLM_GATEWAY_UPSTREAM_AUTH_TOKEN`` / ``LLM_GATEWAY_UPSTREAM_API_KEY``）。
未配置上游时网关整体未启用（``enabled()`` 返回 False），派发路径据此降级为
``enforced`` —— 不允许静默声称 metered。

本模块只做纯逻辑与 HTTP 转发，不 import api 层。
"""

import json
import os
import time
import uuid
from typing import Any, Dict, Optional, Tuple

import requests
from sqlalchemy import func

import structlog

from models import LlmCallMetric, LlmGatewayToken, Task, db

logger = structlog.get_logger()

BUDGET_METRIC_RESOURCE = 'tokens'

# ── 熔断（BREAKER）：连续上游故障后短期快速失败，避免每个请求都等满超时。
# 这是**可用性**保护：网关挂掉时任务本来就会 fail-open 到 enforce 降级，
# 但让每个请求卡 5 分钟超时同样是事故。熔断窗口内直接 503 快速失败。
_BREAKER_LOCK = __import__('threading').Lock()
_BREAKER_STATE = {
    'failures': 0,
    'open_until': 0.0,
}
BREAKER_FAILURE_THRESHOLD = 3
BREAKER_OPEN_SECONDS = 30


def breaker_open() -> bool:
    """熔断是否处于打开状态（快速失败窗口）。"""
    return _BREAKER_STATE['open_until'] > time.time()


def breaker_record_success() -> None:
    with _BREAKER_LOCK:
        _BREAKER_STATE['failures'] = 0
        _BREAKER_STATE['open_until'] = 0.0


def breaker_record_failure() -> None:
    with _BREAKER_LOCK:
        _BREAKER_STATE['failures'] += 1
        if _BREAKER_STATE['failures'] >= BREAKER_FAILURE_THRESHOLD:
            _BREAKER_STATE['open_until'] = time.time() + BREAKER_OPEN_SECONDS
            logger.warning(
                'llm_gateway.breaker_open',
                failures=_BREAKER_STATE['failures'],
                open_seconds=BREAKER_OPEN_SECONDS,
            )


def breaker_reset() -> None:
    """测试/运维用：清空熔断状态。"""
    with _BREAKER_LOCK:
        _BREAKER_STATE['failures'] = 0
        _BREAKER_STATE['open_until'] = 0.0


def _env(name: str, default: str = '') -> str:
    return str(os.environ.get(name, default) or '').strip()


def enabled() -> bool:
    """网关是否具备运行条件（上游地址配置了）。"""
    return bool(_env('LLM_GATEWAY_UPSTREAM_BASE_URL')) and \
        bool(_env('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN') or _env('LLM_GATEWAY_UPSTREAM_API_KEY'))


def upstream_config() -> Dict[str, str]:
    base = _env('LLM_GATEWAY_UPSTREAM_BASE_URL').rstrip('/')
    return {
        'base_url': base,
        'auth_token': _env('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN'),
        'api_key': _env('LLM_GATEWAY_UPSTREAM_API_KEY'),
        'timeout': _env('LLM_GATEWAY_UPSTREAM_TIMEOUT', '300'),
    }


def extract_bearer(auth_header: Optional[str], token_header: Optional[str] = None) -> str:
    """从请求头取网关凭据：Authorization: Bearer <lgw_...> 或 x-api-key。"""
    raw = str(auth_header or '').strip()
    if raw.lower().startswith('bearer '):
        return raw[7:].strip()
    if token_header:
        value = str(token_header).strip()
        if value:
            return value
    return ''


def authenticate(raw_token: str) -> Tuple[Optional[LlmGatewayToken], Optional[str]]:
    """校验凭据并随之落 last_used_at。返回 (row, error_code)。"""
    if not raw_token:
        return None, 'GATEWAY_TOKEN_MISSING'
    row = LlmGatewayToken.verify(raw_token)
    if row is None:
        return None, 'GATEWAY_TOKEN_INVALID'
    row.last_used_at = __import__('datetime').datetime.utcnow()
    return row, None


def _budget_cap_cents(task: Task) -> Optional[int]:
    """任务预算的 token 上限（billable），无预算返回 None。"""
    try:
        from services.task_budget_compiler import budget_dict_for
        budget = budget_dict_for(task)
    except Exception:  # noqa: BLE001
        return None
    value = budget.get('tokens_max') if budget else None
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def used_tokens_for_task(task_id: int) -> int:
    """该任务已计量 tokens（llm_call_metrics 累计）。"""
    total = (
        db.session.query(func.coalesce(func.sum(LlmCallMetric.total_tokens), 0))
        .filter(LlmCallMetric.task_id == int(task_id))
        .scalar()
    )
    return int(total or 0)


def preflight(token_row: LlmGatewayToken, estimated_tokens: int = 0) -> Optional[Dict[str, Any]]:
    """请求前预算判定。返回 None 放行，否则返回 402 响应体。

    口径：已用 + 本次单次调用估算 >= 上限即拒（估算缺失按 0，只防「已经超了
    还继续打」）。task 预算策略为 report 时不拦（与任务级语义一致）。
    """
    task = db.session.get(Task, int(token_row.task_id))
    if task is None:
        return None  # 任务已删除：不阻塞回收中的请求
    cap = _budget_cap_cents(task)
    if not cap:
        return None
    try:
        from services.task_budget_compiler import budget_dict_for
        budget = budget_dict_for(task) or {}
        on_overrun = str(budget.get('on_overrun') or 'report')
    except Exception:  # noqa: BLE001
        on_overrun = 'report'
    if on_overrun == 'report':
        return None
    used = used_tokens_for_task(task.id)
    if used >= cap:
        return {
            'type': 'error',
            'error': {
                'type': 'budget_exceeded',
                'message': (
                    f"Task budget exhausted at gateway: used {used} / limit {cap} billable tokens"
                ),
            },
        }
    return None


def apply_usage(row: LlmGatewayToken, usage: Dict[str, Any], *,
                model: str = '', status: str = 'success',
                duration_ms: int = 0, error_code: str = None,
                error_message: str = None) -> Optional[LlmCallMetric]:
    """把上游响应里的 usage 落成一条 llm_call_metrics（幂等 call_id）。

    usage 字段与 runtime 遥测同一口径：billable = input+output（不含 cache）。
    """
    if not isinstance(usage, dict):
        return None

    def _int(key):
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    input_tokens = _int('input_tokens')
    output_tokens = _int('output_tokens')
    total_tokens = (
        input_tokens + output_tokens
        if input_tokens is not None and output_tokens is not None else None
    )
    if total_tokens is None and usage.get('total_tokens') is not None:
        total_tokens = _int('total_tokens')

    task = db.session.get(Task, int(row.task_id))
    if task is None:
        return None
    project = getattr(task, 'project', None)
    workspace_id = getattr(project, 'organization_id', None) or row.workspace_id

    metric = LlmCallMetric(
        call_id=str(uuid.uuid4()),
        workspace_id=workspace_id,
        agent_id=row.agent_id,
        owner_user_id=None,
        task_id=row.task_id,
        attempt_id=row.attempt_id or None,
        engine='gateway',
        model=str(model or '')[:128],
        base_url=upstream_config()['base_url'][:255],
        status=status,
        duration_ms=max(0, int(duration_ms or 0)),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cache_read_tokens=_int('cache_read_input_tokens') or _int('cache_read_tokens'),
        cost_usd=None,
        num_turns=None,
        error_code=error_code,
        error_message=(error_message or '')[:512] or None,
        created_by=f"gateway:{row.id}",
    )
    db.session.add(metric)
    db.session.commit()
    return metric


def _build_upstream_headers(client_headers: Dict[str, str], config: Dict[str, str]) -> Dict[str, str]:
    """构造发往上游的请求头：**用部署环境的上游凭据替换客户端凭据**。"""
    headers: Dict[str, str] = {
        'Content-Type': 'application/json',
        'anthropic-version': client_headers.get('anthropic-version') or '2023-06-01',
    }
    for key in ('anthropic-beta', 'accept'):
        if client_headers.get(key):
            headers[key] = client_headers[key]
    if config['auth_token']:
        headers['Authorization'] = f"Bearer {config['auth_token']}"
    if config['api_key']:
        headers['x-api-key'] = config['api_key']
    return headers


def forward(path: str, body: Any, client_headers: Dict[str, str]):
    """同步转发到上游，返回 (status, headers, body_bytes, elapsed_ms, text)。

    上游不可达/超时 → 抛出异常（由调用方 fail-open）。
    """
    config = upstream_config()
    url = f"{config['base_url']}{path}"
    headers = _build_upstream_headers(client_headers, config)
    started = time.monotonic()
    resp = requests.request(
        method='POST',
        url=url,
        headers=headers,
        json=body,
        timeout=float(config['timeout'] or 300),
        stream=False,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    out_headers = {        'Content-Type': resp.headers.get('Content-Type', 'application/json'),
    }
    # usage 需要从响应体里取；同时把原始字节回给客户端
    return resp.status_code, out_headers, resp.content, elapsed_ms, resp.text


def reconcile_ledger(workspace_id: int, start=None) -> Dict[str, Any]:
    """网关账本对账：llm_call_metrics（engine=gateway）与其它上报源的总量对比。

    对账目的：确认「网关记的账」和「runtime/Agent 自报的账」一致，偏差过大
    说明有绕过网关的流量（那就不再是 metered，必须暴露给人）。
    """
    q = LlmCallMetric.query.filter(LlmCallMetric.workspace_id == int(workspace_id))
    if start:
        q = q.filter(LlmCallMetric.created_at >= start)
    gateway_tokens = (
        q.filter(LlmCallMetric.engine == 'gateway')
        .with_entities(func.coalesce(func.sum(LlmCallMetric.total_tokens), 0)).scalar()
    ) or 0
    other_tokens = (
        q.filter(LlmCallMetric.engine != 'gateway')
        .with_entities(func.coalesce(func.sum(LlmCallMetric.total_tokens), 0)).scalar()
    ) or 0
    gateway_tokens = int(gateway_tokens)
    other_tokens = int(other_tokens)
    total = gateway_tokens + other_tokens
    return {
        'gateway_tokens': gateway_tokens,
        'non_gateway_tokens': other_tokens,
        'total_tokens': total,
        'gateway_share': round(gateway_tokens / total, 4) if total else None,
        'consistent': other_tokens == 0,
    }
