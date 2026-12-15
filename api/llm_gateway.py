"""LLM 网关 HTTP 端点（Anthropic 兼容，BUDGET_CONTROL_DESIGN §3.5.1）

对外只暴露 ``/todo-for-ai/api/v1/llm-gateway/v1/messages``（以及 /count_tokens）。
Agent 侧把 ``ANTHROPIC_BASE_URL`` 指到这里、``ANTHROPIC_AUTH_TOKEN`` 用平台签发的
``lgw_`` 凭据，即可被平台计量与切断。

fail-open 原则：上游不可达/超时/5xx 时**直接放行并回 502/透传**，同时把该请求
记为 ``status=failed``；预算保证不能变成可用性事故。真正超预算时才 402。
"""

import json
import time

from flask import Blueprint, Response, request

from core.auth import get_current_user, unified_auth_required
from models import LlmGatewayToken, Task, db

from .base import ApiResponse
from .agent_common import (
    ensure_workspace_access,
    get_workspace_or_404,
    write_agent_audit,
)

llm_gateway_bp = Blueprint('llm_gateway', __name__)


def _json_error(status: int, error_type: str, message: str):
    # 网关面向 Anthropic SDK 客户端，必须回 Anthropic 风格的错误体（不是平台
    # 的 {code,data,message} 信封），否则 SDK 会把错误解析成未知异常。
    payload = {
        'type': 'error',
        'error': {'type': error_type, 'message': message},
    }
    return Response(json.dumps(payload), status=status,
                    mimetype='application/json')


def _authenticate_or_error():
    from services.llm_gateway import authenticate, extract_bearer

    raw = extract_bearer(
        request.headers.get('Authorization'),
        request.headers.get('x-api-key'),
    )
    row, error_code = authenticate(raw)
    if row is None:
        return None, _json_error(401, 'authentication_error',
                                 'Invalid or expired gateway token')
    return row, None


@llm_gateway_bp.route('/llm-gateway/v1/messages', methods=['POST'])
def gateway_messages():
    """转发 Anthropic Messages API，并在请求前/响应后做预算计量与切断。"""
    from services import llm_gateway as gw

    if not gw.enabled():
        # 网关未启用：明确 503，不假装 metered（派发侧据此降级 enforced）
        return _json_error(503, 'gateway_disabled',
                           'LLM gateway is not configured on this deployment')

    token_row, err = _authenticate_or_error()
    if err is not None:
        return err

    body = request.get_json(silent=True) or {}
    model = str(body.get('model') or '')

    # 请求前预算判定：已超就 402，不接触上游
    blocked = gw.preflight(token_row, estimated_tokens=0)
    if blocked is not None:
        write_agent_audit(
            event_type='budget.gateway_blocked',
            actor_type='system',
            actor_id=0,
            target_type='task',
            target_id=int(token_row.task_id),
            workspace_id=int(token_row.workspace_id),
            payload={'gateway_token_id': token_row.id, 'model': model},
            risk_score=30,
        )
        db.session.commit()
        return Response(json.dumps(blocked), status=402, mimetype='application/json')

    client_headers = {k.lower(): v for k, v in request.headers.items()}
    # 熔断打开：上游刚连续故障，快速失败（不排队等满超时）。
    # 仍属 fail-open 语义：调用方拿到 503 可以立即重试/降级，而不是卡住。
    if gw.breaker_open():
        return _json_error(503, 'gateway_breaker_open',
                           'LLM gateway temporarily unavailable (upstream circuit open)')
    started = time.monotonic()
    try:
        status_code, out_headers, content, elapsed_ms, text = gw.forward(
            '/v1/messages', body, client_headers)
    except Exception as exc:  # noqa: BLE001 - fail-open：上游故障不阻断任务
        gw.breaker_record_failure()
        logger_msg = f'LLM gateway upstream error: {exc}'
        gw.apply_usage(token_row, {}, model=model, status='failed',
                       duration_ms=int((time.monotonic() - started) * 1000),
                       error_code='GATEWAY_UPSTREAM_ERROR', error_message=str(exc))
        from flask import current_app
        current_app.logger.warning('llm_gateway.upstream_error task_id=%s error=%s',
                                   token_row.task_id, exc)
        return _json_error(502, 'upstream_error', logger_msg)

    # 解析 usage 落账（Anthropic 响应体里 usage 在顶层）
    usage = {}
    try:
        parsed = json.loads(text) if text else {}
        if isinstance(parsed, dict):
            usage = parsed.get('usage') or {}
    except (ValueError, TypeError):
        usage = {}
    if status_code >= 500:
        gw.breaker_record_failure()
        gw.apply_usage(token_row, usage, model=model, status='failed',
                       duration_ms=elapsed_ms, error_code='GATEWAY_UPSTREAM_5XX',
                       error_message=text[:500])
    else:
        gw.breaker_record_success()
        gw.apply_usage(token_row, usage, model=model, status='success',
                       duration_ms=elapsed_ms)

    # 把上游字节原样回给客户端（保留 Content-Type）
    return Response(content, status=status_code, headers=out_headers)


@llm_gateway_bp.route('/llm-gateway/v1/messages/count_tokens', methods=['POST'])
def gateway_count_tokens():
    """转发 count_tokens（不计量，仅探量）。"""
    from services import llm_gateway as gw
    if not gw.enabled():
        return _json_error(503, 'gateway_disabled', 'LLM gateway is not configured')
    token_row, err = _authenticate_or_error()
    if err is not None:
        return err
    body = request.get_json(silent=True) or {}
    client_headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        status_code, out_headers, content, _elapsed, _text = gw.forward(
            '/v1/messages/count_tokens', body, client_headers)
    except Exception as exc:  # noqa: BLE001
        return _json_error(502, 'upstream_error', f'count_tokens upstream error: {exc}')
    return Response(content, status=status_code, headers=out_headers)


@llm_gateway_bp.route('/workspaces/<int:workspace_id>/llm-gateway/reconcile', methods=['GET'])
@unified_auth_required
def gateway_reconcile(workspace_id: int):
    """网关账本对账（管理可见）：gateway 与其它上报源的 token 总量与占比。"""
    from services.llm_gateway import reconcile_ledger

    user = get_current_user()
    workspace, err = get_workspace_or_404(workspace_id)
    if err:
        return err
    access_err = ensure_workspace_access(user, workspace)
    if access_err:
        return access_err
    return ApiResponse.success(reconcile_ledger(workspace_id),
                               'Gateway ledger reconciliation').to_response()


@llm_gateway_bp.route('/workspaces/<int:workspace_id>/llm-gateway/status', methods=['GET'])
@unified_auth_required
def gateway_status(workspace_id: int):
    """网关可用性与强制等级说明（前端/运维可见）。"""
    from services.llm_gateway import enabled, upstream_config

    user = get_current_user()
    workspace, err = get_workspace_or_404(workspace_id)
    if err:
        return err
    access_err = ensure_workspace_access(user, workspace)
    if access_err:
        return access_err
    config = upstream_config()
    return ApiResponse.success({
        'enabled': enabled(),
        'upstream_configured': bool(config['base_url']),
        # 不返回任何密钥；只说明是否配置了
        'upstream_base_url': config['base_url'] or None,
        'auth_token_configured': bool(config['auth_token']),
        'api_key_configured': bool(config['api_key']),
        # 熔断状态：上游连续故障时网关会快速失败（fail-open + 快速退出）
        'breaker_open': __import__('services.llm_gateway', fromlist=['breaker_open']).breaker_open(),
    }, 'LLM gateway status').to_response()
