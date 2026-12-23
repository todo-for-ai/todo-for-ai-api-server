"""首页看板缓存层（Redis L2 + 本地 L1）、Redis 降级与关键接口集成测试。"""

import time
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import Flask, g, jsonify
from flask_jwt_extended import create_access_token

from core.dashboard_cache import (
    clear_local_analytics_cache,
    dashboard_cached,
    get_cached_value,
    set_cached_value,
)
from models import (
    Agent,
    AgentExperience,
    AgentReputation,
    AgentSandbox,
    AgentStatus,
    CrossProjectAgent,
    Organization,
    Project,
    SandboxViolation,
    SandboxViolationType,
    Task,
    TaskAssignment,
    TaskAssignmentState,
    User,
    db,
)
from models.sandbox import SandboxExecution


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_local_analytics_cache()
    from core import redis_client

    redis_client._redis_client = None
    redis_client._redis_retry_after = 0.0
    yield
    clear_local_analytics_cache()
    redis_client._redis_client = None
    redis_client._redis_retry_after = 0.0


class TestDashboardCacheModule:
    def test_redis_failure_falls_back_to_local_cache(self, app, monkeypatch):
        from core import dashboard_cache

        def _boom(*args, **kwargs):
            raise RuntimeError("redis down")

        monkeypatch.setitem(app.config, "DASHBOARD_CACHE_ENABLED", True)
        monkeypatch.setitem(app.config, "REDIS_ENABLED", False)
        orig_get, orig_set = dashboard_cache.redis_get_json, dashboard_cache.redis_set_json
        dashboard_cache.redis_get_json = _boom
        dashboard_cache.redis_set_json = _boom
        try:
            with app.app_context():
                assert get_cached_value(1, "ns", "id") is None
                set_cached_value(1, "ns", "id", {"v": 1})
                assert get_cached_value(1, "ns", "id") == {"v": 1}
                # 用户隔离
                assert get_cached_value(2, "ns", "id") is None
                clear_local_analytics_cache(1)
                assert get_cached_value(1, "ns", "id") is None
        finally:
            dashboard_cache.redis_get_json, dashboard_cache.redis_set_json = orig_get, orig_set

    def test_redis_l2_payload_is_promoted_to_local(self, app, monkeypatch):
        from core import dashboard_cache

        monkeypatch.setitem(app.config, "DASHBOARD_CACHE_ENABLED", True)
        monkeypatch.setitem(app.config, "REDIS_ENABLED", False)
        redis_store = {}
        orig_get, orig_set = dashboard_cache.redis_get_json, dashboard_cache.redis_set_json
        dashboard_cache.redis_get_json = lambda key: redis_store.get(key)
        dashboard_cache.redis_set_json = lambda key, value, ttl: redis_store.update({key: value})
        try:
            with app.app_context():
                set_cached_value(7, "ns", "q", [1, 2, 3], ttl_seconds=45)
                redis_keys = [k for k in redis_store if k.startswith("dashboard:user:7:analytics:ns:")]
                assert len(redis_keys) == 1
                clear_local_analytics_cache(7)
                assert get_cached_value(7, "ns", "q") == [1, 2, 3]
        finally:
            dashboard_cache.redis_get_json, dashboard_cache.redis_set_json = orig_get, orig_set

    def test_disabled_cache_bypasses_reads_and_writes(self, app, monkeypatch):
        monkeypatch.setitem(app.config, "DASHBOARD_CACHE_ENABLED", False)
        with app.app_context():
            set_cached_value(1, "ns", "id", {"v": 1})
            assert get_cached_value(1, "ns", "id") is None


class TestRedisClientResilience:
    def test_connect_failure_enters_cooldown(self, app, monkeypatch):
        from core import redis_client as rc

        monkeypatch.setitem(app.config, "REDIS_ENABLED", True)
        calls = []

        class _BoomRedis:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            def ping(self):
                raise ConnectionError("refused")

        monkeypatch.setattr(rc.redis, "Redis", _BoomRedis)
        with app.app_context():
            assert app.config["REDIS_ENABLED"] is True
            assert rc.get_redis_client() is None
            assert rc.get_redis_client() is None
        assert len(calls) == 1

    def test_runtime_get_error_degrades_and_resets_client(self, app, monkeypatch):
        from core import redis_client as rc

        class _BrokenOps:
            def get(self, key):
                raise ConnectionError("drop")

            def setex(self, key, ttl, value):
                raise ConnectionError("drop")

        monkeypatch.setitem(app.config, "REDIS_ENABLED", True)
        monkeypatch.setattr(rc, "_redis_client", _BrokenOps())
        monkeypatch.setattr(rc, "_redis_retry_after", 0.0)
        with app.app_context():
            assert rc.get_json("k") is None
            assert rc._redis_client is None
            assert rc._redis_retry_after > time.monotonic()
            assert rc.set_json("k", {"a": 1}, 10) is False


class TestCacheInvalidation:
    def test_invalidate_dashboard_pattern_and_local_cleanup(self, app, monkeypatch):
        from core import cache_invalidation
        from core.dashboard_cache import _local_set

        monkeypatch.setitem(app.config, "DASHBOARD_CACHE_ENABLED", True)
        monkeypatch.setitem(app.config, "REDIS_ENABLED", False)
        deleted = []

        class _FakeClient:
            def scan_iter(self, match=None, count=None):
                yield f"dashboard:user:9:analytics:ns:abc"
                yield f"tasks:list:user:9:abc"

            def delete(self, *keys):
                deleted.extend(keys)

        monkeypatch.setattr(cache_invalidation, "get_redis_client", lambda: _FakeClient())
        with app.app_context():
            set_cached_value(9, "ns", "abc", {"v": 1})
            set_cached_value(10, "ns", "abc", {"v": 2})
            cache_invalidation.invalidate_user_caches(9, invalidate_dashboard=True)
            assert get_cached_value(9, "ns", "abc") is None
            assert get_cached_value(10, "ns", "abc") == {"v": 2}
        assert "dashboard:user:9:analytics:ns:abc" in deleted
        assert not any(k.startswith("dashboard:user:10:") for k in deleted)

    def test_scan_error_does_not_raise(self, app, monkeypatch):
        from core import cache_invalidation

        class _BrokenClient:
            def scan_iter(self, match=None, count=None):
                raise ConnectionError("drop")

        monkeypatch.setattr(cache_invalidation, "get_redis_client", lambda: _BrokenClient())
        cache_invalidation.invalidate_user_caches(1, invalidate_dashboard=True)


class TestDashboardCachedDecorator:
    def test_caches_get_by_user_and_normalized_query(self, app):
        from flask import request

        test_app = Flask(__name__)
        test_app.config["DASHBOARD_CACHE_ENABLED"] = True
        test_app.config["REDIS_ENABLED"] = False
        calls = []

        @test_app.before_request
        def _set_user():
            g.current_user = SimpleNamespace(id=int(request.headers.get("X-User", "1")))

        @test_app.route("/probe")
        @dashboard_cached("probe")
        def probe():
            calls.append((g.current_user.id, tuple(
                sorted((k, tuple(v)) for k, v in request.args.lists() if k != "token")
            )))
            return jsonify({"call": len(calls), "user": g.current_user.id})

        client = test_app.test_client()
        r1 = client.get("/probe?b=2&a=1&token=t1", headers={"X-User": "1"})
        r2 = client.get("/probe?token=t2&a=1&b=2", headers={"X-User": "1"})
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.get_json() == r2.get_json()
        assert len(calls) == 1
        assert calls[0][1] == (("a", ("1",)), ("b", ("2",)))

        r3 = client.get("/probe?a=2&b=2", headers={"X-User": "1"})
        assert r3.get_json()["call"] == 2
        r4 = client.get("/probe?b=2&a=1", headers={"X-User": "2"})
        assert r4.get_json()["user"] == 2
        assert len(calls) == 3

    def test_shared_namespace_does_not_mix_views(self, app):
        test_app = Flask(__name__)
        test_app.config["DASHBOARD_CACHE_ENABLED"] = True
        test_app.config["REDIS_ENABLED"] = False
        calls = []

        @test_app.before_request
        def _set_user():
            g.current_user = SimpleNamespace(id=1)

        @test_app.route("/events")
        @dashboard_cached("security_events")
        def events():
            calls.append("events")
            return jsonify({"shape": "items", "call": len(calls)})

        @test_app.route("/trend")
        @dashboard_cached("security_events")
        def trend():
            calls.append("trend")
            return jsonify({"shape": "days", "call": len(calls)})

        client = test_app.test_client()
        r1 = client.get("/events")
        r2 = client.get("/trend")
        assert r1.get_json() == {"shape": "items", "call": 1}
        assert r2.get_json() == {"shape": "days", "call": 2}
        # 各自路由仍命中缓存
        assert client.get("/events").get_json() == {"shape": "items", "call": 1}
        assert client.get("/trend").get_json() == {"shape": "days", "call": 2}
        assert calls == ["events", "trend"]

    def test_non_200_and_post_not_cached(self, app):
        test_app = Flask(__name__)
        test_app.config["DASHBOARD_CACHE_ENABLED"] = True
        test_app.config["REDIS_ENABLED"] = False
        calls = []

        @test_app.before_request
        def _user():
            g.current_user = SimpleNamespace(id=1)

        @test_app.route("/fail")
        @dashboard_cached("fail")
        def fail():
            calls.append("fail")
            return jsonify({"n": len(calls)}), 400

        @test_app.route("/write", methods=["POST"])
        @dashboard_cached("write")
        def write():
            calls.append("write")
            return jsonify({"n": len(calls)})

        client = test_app.test_client()
        assert client.get("/fail").status_code == 400
        assert client.get("/fail").status_code == 400
        assert client.post("/write").get_json() == {"n": 3}
        assert client.post("/write").get_json() == {"n": 4}
        assert calls.count("fail") == 2
        assert calls.count("write") == 2


@pytest.fixture
def api_app(monkeypatch):
    from app import create_app
    from core import dashboard_cache

    app = create_app("testing")
    app.config.update({
        "TESTING": True,
        "DASHBOARD_CACHE_ENABLED": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {},
    })
    store = {}
    monkeypatch.setattr(dashboard_cache, "redis_get_json", lambda key: store.get(key))
    monkeypatch.setattr(dashboard_cache, "redis_set_json", lambda key, value, ttl: store.update({key: value}))
    ctx = app.app_context()
    ctx.push()
    db.create_all()
    yield app, store
    db.session.remove()
    db.drop_all()
    ctx.pop()
    clear_local_analytics_cache()


def _auth_header(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


class TestDashboardApiIntegration:
    def test_security_endpoints_share_collected_events_cache(self, api_app):
        app, store = api_app
        client = app.test_client()
        user = User(username=f"sec_{uuid.uuid4().hex[:8]}", email=f"sec_{uuid.uuid4().hex[:6]}@t.io")
        db.session.add(user)
        db.session.flush()
        org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}", owner_id=user.id)
        db.session.add(org)
        db.session.flush()
        agent = Agent(workspace_id=org.id, owner_id=user.id, creator_user_id=user.id,
                      name=f"ag_{uuid.uuid4().hex[:6]}", status=AgentStatus.ACTIVE,
                      capabilities=["code"], runner_enabled=True)
        db.session.add(agent)
        db.session.flush()
        project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id)
        db.session.add(project)
        db.session.flush()
        sandbox = AgentSandbox(owner_id=user.id, agent_id=agent.id, name="sb")
        db.session.add(sandbox)
        db.session.flush()
        task = Task(id=990001, project_id=project.id, owner_id=user.id,
                    title="sec task", content="c", status="TODO", priority="MEDIUM")
        db.session.add(task)
        db.session.flush()
        execution = SandboxExecution(sandbox_id=sandbox.id, agent_id=agent.id)
        db.session.add(execution)
        db.session.flush()
        db.session.add(SandboxViolation(
            execution_id=execution.id, sandbox_id=sandbox.id, agent_id=agent.id,
            violation_type=SandboxViolationType.DISALLOWED_TOOL,
            attempted_action="rm -rf /", detail="blocked", blocked_at=datetime.utcnow(),
        ))
        db.session.commit()
        headers = _auth_header(user)

        events_resp = client.get("/todo-for-ai/api/v1/agents/security/events?per_page=10", headers=headers)
        trend_resp = client.get("/todo-for-ai/api/v1/agents/security/events/daily-trend?days=7", headers=headers)
        assert events_resp.status_code == 200
        assert trend_resp.status_code == 200
        assert events_resp.get_json()["data"]["pagination"]["total"] == 1
        assert trend_resp.get_json()["data"]["totals"]["total"] >= 1

        prefix = f"dashboard:user:{user.id}:analytics:security_events:"
        security_keys = [k for k in store if k.startswith(prefix)]
        list_values = [v for k, v in store.items() if k.startswith(prefix) and isinstance(v, list)]
        assert len(list_values) == 1, security_keys
        assert len(list_values[0]) >= 1

    def test_agent_monitor_batches_related_data(self, api_app):
        app, _store = api_app
        client = app.test_client()
        user = User(username=f"mon_{uuid.uuid4().hex[:8]}", email=f"mon_{uuid.uuid4().hex[:6]}@t.io")
        db.session.add(user)
        db.session.flush()
        org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}", owner_id=user.id)
        db.session.add(org)
        db.session.flush()
        project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id)
        db.session.add(project)
        db.session.flush()
        agent = Agent(workspace_id=org.id, owner_id=user.id, creator_user_id=user.id,
                      name=f"ag_{uuid.uuid4().hex[:6]}", status=AgentStatus.ACTIVE,
                      last_seen_at=datetime.utcnow(), capabilities=["code"], runner_enabled=True)
        db.session.add(agent)
        db.session.flush()
        task = Task(id=990002, project_id=project.id, owner_id=user.id,
                    title="monitor task title", content="c", status="IN_PROGRESS", priority="MEDIUM")
        db.session.add(task)
        db.session.flush()
        db.session.add(TaskAssignment(
            task_id=task.id, agent_id=agent.id, state=TaskAssignmentState.RUNNING,
            created_at=datetime.utcnow(),
        ))
        db.session.add(AgentReputation(agent_id=agent.id, score=77.5, total_tasks=4, completed_tasks=3, failed_tasks=1))
        db.session.add(AgentExperience(agent_id=agent.id, is_valid=True, is_shared=True, confidence=0.8))
        db.session.add(AgentExperience(agent_id=agent.id, is_valid=True, is_shared=False, confidence=0.6))
        db.session.add(AgentExperience(agent_id=agent.id, is_valid=False, is_shared=True, confidence=0.4))
        db.session.add(CrossProjectAgent(agent_id=agent.id, project_id=project.id, authorized_by=user.id, is_active=True))
        db.session.add(CrossProjectAgent(agent_id=agent.id, project_id=project.id, authorized_by=user.id, is_active=False))
        db.session.commit()

        resp = client.get("/todo-for-ai/api/v1/agents/dashboard/agent-monitor?hours=24", headers=_auth_header(user))
        assert resp.status_code == 200, resp.get_data(as_text=True)[:500]
        data = resp.get_json()["data"]
        assert data["summary"]["total_agents"] == 1
        assert data["summary"]["active"] == 1
        assert data["summary"]["total_active_tasks"] == 1
        item = data["agents"][0]
        assert item["active_task_count"] == 1
        assert item["current_tasks"][0]["id"] == task.id
        assert item["current_tasks"][0]["title"] == "monitor task title"
        assert item["reputation"]["score"] == 77.5
        assert item["experience_count"] == 2
        assert item["shared_experience_count"] == 1
        assert item["cross_project_count"] == 1
        assert len(item["activity_trend"]) >= 1
        assert item["activity_trend"][0]["count"] == 1
