"""LLM 网关（metered 等级，BUDGET_CONTROL_DESIGN §3.5.1）回归。

覆盖：凭据生命周期、请求前 402 切断、响应 usage 落账、上游故障 fail-open、
账本对账、未配置上游时明确 503（不假装 metered）。
"""

import json
import uuid

import pytest

from models import (
    LlmCallMetric, LlmGatewayToken, Organization, OrganizationMember, Project,
    Task, TaskStatus, User, db,
)
from services import llm_gateway as gw

BASE = "/todo-for-ai/api/v1"


@pytest.fixture(scope="function", autouse=True)
def _isolated_app():
    from app import create_app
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


@pytest.fixture
def env(_isolated_app):
    user = User(username=f"g_{uuid.uuid4().hex[:8]}", email=f"g_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}",
                       owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    db.session.add(OrganizationMember(organization_id=org.id, user_id=user.id, role='owner'))
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.commit()
    return {"user": user, "org": org, "project": project}


def _task(env, **budget):
    task = Task(title=f"t_{uuid.uuid4().hex[:5]}", content='{"prompt":"x"}',
                project_id=env["project"].id, owner_id=env["org"].id,
                is_ai_task=True, status=TaskStatus.TODO, dod=[], budget=budget or None)
    db.session.add(task)
    db.session.commit()
    return task


def _token(env, task):
    row, raw = LlmGatewayToken.issue(
        workspace_id=env["org"].id, task_id=task.id, attempt_id='att-gw', agent_id=None)
    db.session.add(row)
    db.session.commit()
    return row, raw


class TestGatewayToken:
    def test_issue_and_verify(self, env):
        task = _task(env)
        row, raw = _token(env, task)
        assert LlmGatewayToken.verify(raw) is not None
        assert LlmGatewayToken.verify("lgw_wrong") is None
        assert raw.startswith("lgw_")

    def test_revoked_token_invalid(self, env):
        task = _task(env)
        row, raw = _token(env, task)
        row.revoke()
        assert LlmGatewayToken.verify(raw) is None

    def test_expired_token_invalid(self, env):
        from datetime import datetime, timedelta
        task = _task(env)
        row, raw = _token(env, task)
        row.expires_at = datetime.utcnow() - timedelta(seconds=5)
        db.session.commit()
        assert LlmGatewayToken.verify(raw) is None


class TestGatewayPreflight:
    def test_over_budget_blocks_with_402_payload(self, env):
        task = _task(env, tokens_max=1000, on_overrun='stop')
        db.session.add(LlmCallMetric(
            call_id=str(uuid.uuid4()), workspace_id=env["org"].id, task_id=task.id,
            engine='gateway', model='m', status='success', duration_ms=1,
            input_tokens=2000, output_tokens=0, total_tokens=2000))
        db.session.commit()
        row, _ = _token(env, task)
        blocked = gw.preflight(row)
        assert blocked is not None
        assert blocked['error']['type'] == 'budget_exceeded'

    def test_under_budget_passes(self, env):
        task = _task(env, tokens_max=10000, on_overrun='stop')
        row, _ = _token(env, task)
        assert gw.preflight(row) is None

    def test_report_policy_never_blocks(self, env):
        task = _task(env, tokens_max=100, on_overrun='report')
        db.session.add(LlmCallMetric(
            call_id=str(uuid.uuid4()), workspace_id=env["org"].id, task_id=task.id,
            engine='gateway', model='m', status='success', duration_ms=1,
            input_tokens=5000, output_tokens=0, total_tokens=5000))
        db.session.commit()
        row, _ = _token(env, task)
        assert gw.preflight(row) is None

    def test_no_budget_passes(self, env):
        task = _task(env)
        row, _ = _token(env, task)
        assert gw.preflight(row) is None


class TestGatewayUsageRecord:
    def test_apply_usage_records_billable_tokens(self, env):
        task = _task(env, tokens_max=1000)
        row, _ = _token(env, task)
        metric = gw.apply_usage(row, {
            'input_tokens': 100, 'output_tokens': 20,
            'cache_read_input_tokens': 999999,
        }, model='claude-sonnet', status='success', duration_ms=50)
        assert metric is not None
        # billable = input + output，cache 单列存
        assert metric.total_tokens == 120
        assert metric.cache_read_tokens == 999999
        assert metric.engine == 'gateway'

    def test_usage_advances_budget_so_next_request_blocks(self, env):
        task = _task(env, tokens_max=500, on_overrun='stop')
        row, _ = _token(env, task)
        gw.apply_usage(row, {'input_tokens': 400, 'output_tokens': 200})
        assert gw.preflight(row) is not None

    def test_empty_usage_does_not_fabricate(self, env):
        task = _task(env)
        row, _ = _token(env, task)
        metric = gw.apply_usage(row, {})
        # 没有 usage 时字段为空而不是 0，避免把「未知」写成「零消耗」
        assert metric.total_tokens is None


class TestGatewayDisabled:
    def test_messages_returns_503_when_upstream_unset(self, env, client, monkeypatch):
        monkeypatch.delenv('LLM_GATEWAY_UPSTREAM_BASE_URL', raising=False)
        monkeypatch.delenv('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN', raising=False)
        resp = client.post(f"{BASE}/llm-gateway/v1/messages",
                           headers={"Authorization": "Bearer lgw_x"},
                           json={"model": "m", "messages": []})
        assert resp.status_code == 503
        assert resp.get_json()['error']['type'] == 'gateway_disabled'

    def test_invalid_token_401(self, env, client, monkeypatch):
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_BASE_URL', 'http://up.example')
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN', 'up-token')
        resp = client.post(f"{BASE}/llm-gateway/v1/messages",
                           headers={"Authorization": "Bearer lgw_bad"},
                           json={"model": "m", "messages": []})
        assert resp.status_code == 401


class TestGatewayFailOpen:
    def test_upstream_error_is_fail_open_502(self, env, client, monkeypatch):
        """上游不可达时回 502 并落 failed 指标，而不是把任务锁死。"""
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_BASE_URL', 'http://127.0.0.1:1')
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN', 'up-token')
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_TIMEOUT', '2')
        task = _task(env)
        row, raw = _token(env, task)
        resp = client.post(f"{BASE}/llm-gateway/v1/messages",
                           headers={"Authorization": f"Bearer {raw}"},
                           json={"model": "m", "messages": []})
        assert resp.status_code == 502
        metrics = LlmCallMetric.query.filter_by(task_id=task.id).all()
        assert any(m.status == 'failed' and m.error_code == 'GATEWAY_UPSTREAM_ERROR'
                   for m in metrics)


class TestGatewayReconcile:
    def test_ledger_share(self, env, client):
        from flask_jwt_extended import create_access_token
        task = _task(env)
        db.session.add(LlmCallMetric(
            call_id=str(uuid.uuid4()), workspace_id=env["org"].id, task_id=task.id,
            engine='gateway', model='m', status='success', duration_ms=1,
            input_tokens=100, output_tokens=0, total_tokens=100))
        db.session.add(LlmCallMetric(
            call_id=str(uuid.uuid4()), workspace_id=env["org"].id, task_id=task.id,
            engine='claude', model='m', status='success', duration_ms=1,
            input_tokens=50, output_tokens=0, total_tokens=50))
        db.session.commit()
        headers = {"Authorization": f"Bearer {create_access_token(identity=str(env['user'].id))}"}
        resp = client.get(f"{BASE}/workspaces/{env['org'].id}/llm-gateway/reconcile",
                          headers=headers)
        assert resp.status_code == 200
        data = resp.get_json()['data']
        assert data['gateway_tokens'] == 100
        assert data['non_gateway_tokens'] == 50
        assert data['consistent'] is False


class TestGatewayStatusEndpoints:
    def test_status_endpoint_works(self, env, client):
        from flask_jwt_extended import create_access_token
        headers = {"Authorization": f"Bearer {create_access_token(identity=str(env['user'].id))}"}
        resp = client.get(f"{BASE}/workspaces/{env['org'].id}/llm-gateway/status",
                          headers=headers)
        assert resp.status_code == 200, resp.data
        data = resp.get_json()['data']
        assert 'enabled' in data and 'api_key_configured' in data

    def test_status_never_leaks_secret(self, env, client, monkeypatch):
        from flask_jwt_extended import create_access_token
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN', 'super-secret-token')
        headers = {"Authorization": f"Bearer {create_access_token(identity=str(env['user'].id))}"}
        resp = client.get(f"{BASE}/workspaces/{env['org'].id}/llm-gateway/status",
                          headers=headers)
        assert b'super-secret-token' not in resp.data


class TestGatewayOverBudgetEndToEnd:
    """真机复现过的缺陷回归：402 分支曾因函数内 import 遮蔽 Response 而 500。"""

    def test_second_call_returns_402_with_anthropic_error_body(self, env, client, monkeypatch):
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_BASE_URL', 'http://127.0.0.1:1')
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN', 'up')
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_TIMEOUT', '1')
        task = _task(env, tokens_max=100, on_overrun='stop')
        db.session.add(LlmCallMetric(
            call_id=str(uuid.uuid4()), workspace_id=env["org"].id, task_id=task.id,
            engine='gateway', model='m', status='success', duration_ms=1,
            input_tokens=200, output_tokens=0, total_tokens=200))
        db.session.commit()
        row, raw = _token(env, task)
        resp = client.post(f"{BASE}/llm-gateway/v1/messages",
                           headers={"Authorization": f"Bearer {raw}"},
                           json={"model": "m", "messages": []})
        assert resp.status_code == 402, resp.data
        body = resp.get_json()
        assert body['error']['type'] == 'budget_exceeded'
        # 超支被拒时不接触上游（上游地址是死端口也能 402 而不是 502）
        assert len(LlmCallMetric.query.filter_by(task_id=task.id, engine='gateway').all()) == 1


class TestGatewayBreaker:
    """熔断：连续上游故障后快速失败，避免每个请求等满超时。"""

    def test_breaker_opens_after_threshold(self):
        gw.breaker_reset()
        for _ in range(gw.BREAKER_FAILURE_THRESHOLD):
            gw.breaker_record_failure()
        assert gw.breaker_open() is True

    def test_breaker_success_resets(self):
        gw.breaker_reset()
        gw.breaker_record_failure()
        gw.breaker_record_success()
        assert gw.breaker_open() is False

    def test_breaker_open_returns_503_fast(self, env, client, monkeypatch):
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_BASE_URL', 'http://127.0.0.1:1')
        monkeypatch.setenv('LLM_GATEWAY_UPSTREAM_AUTH_TOKEN', 'up')
        task = _task(env)
        row, raw = _token(env, task)
        gw.breaker_reset()
        for _ in range(gw.BREAKER_FAILURE_THRESHOLD):
            gw.breaker_record_failure()
        resp = client.post(f"{BASE}/llm-gateway/v1/messages",
                           headers={"Authorization": f"Bearer {raw}"},
                           json={"model": "m", "messages": []})
        assert resp.status_code == 503
        assert resp.get_json()['error']['type'] == 'gateway_breaker_open'
        gw.breaker_reset()

    def test_status_exposes_breaker(self, env, client):
        from flask_jwt_extended import create_access_token
        gw.breaker_reset()
        headers = {"Authorization": f"Bearer {create_access_token(identity=str(env['user'].id))}"}
        resp = client.get(f"{BASE}/workspaces/{env['org'].id}/llm-gateway/status",
                          headers=headers)
        assert resp.get_json()['data']['breaker_open'] is False
