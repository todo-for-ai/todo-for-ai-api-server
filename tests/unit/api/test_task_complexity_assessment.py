"""任务复杂度评估（独立产物）回归。

拆解是一次性重写任务结构的操作。评估端点先给出「该不该拆、拆几块、风险」，
不创建任何子任务，供用户决定是否再调 ai-split。
"""

import json
import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import Organization, Project, Task, TaskPriority, TaskStatus, User, db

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


def _llm_stub(monkeypatch, payload: dict):
    """替换 call_llm_production，返回固定 JSON 内容。"""
    import api.ai_task_split as mod

    def fake(**kwargs):
        return {
            'success': True,
            'data': json.dumps(payload),
            'context': {'request_id': 'req_test'},
            'cached': False,
            'usage': {'total_tokens': 120},
        }

    monkeypatch.setattr(mod, 'call_llm_production', fake)


@pytest.fixture
def env(_isolated_app):
    user = User(username=f"c_{uuid.uuid4().hex[:8]}", email=f"c_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id)
    db.session.add(project)
    db.session.flush()
    task = Task(title="重构支付回调", content="涉及三方对账与幂等",
                project_id=project.id, owner_id=user.id,
                is_ai_task=True, status=TaskStatus.TODO,
                priority=TaskPriority.HIGH)
    db.session.add(task)
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return {"user": user, "project": project, "task": task,
            "headers": {"Authorization": f"Bearer {token}"}}


class TestComplexityAssessment:
    def test_returns_normalized_assessment(self, env, client, monkeypatch):
        _llm_stub(monkeypatch, {
            'complexity_score': 7, 'recommended_subtasks': 3, 'should_split': True,
            'estimated_hours': 12, 'reasoning': '跨系统且接口未定',
            'risk_factors': ['接口未定'], 'suggested_focus': ['对账'],
        })
        resp = client.post(f"{BASE}/tasks/{env['task'].id}/complexity-assessment",
                           headers=env["headers"])
        assert resp.status_code == 200, resp.get_json()
        d = resp.get_json()["data"]
        assert d["complexity_score"] == 7
        assert d["recommended_subtasks"] == 3
        assert d["should_split"] is True
        assert d["reasoning"] == "跨系统且接口未定"
        assert d["risk_factors"] == ["接口未定"]

    def test_score_is_clamped(self, env, client, monkeypatch):
        _llm_stub(monkeypatch, {'complexity_score': 99, 'recommended_subtasks': 1})
        resp = client.post(f"{BASE}/tasks/{env['task'].id}/complexity-assessment",
                           headers=env["headers"])
        d = resp.get_json()["data"]
        assert d["complexity_score"] == 10

    def test_small_task_is_not_split(self, env, client, monkeypatch):
        # 推荐数低于最小拆分块数（2）时，即使模型说 should_split 也不建议拆
        _llm_stub(monkeypatch, {
            'complexity_score': 2, 'recommended_subtasks': 1, 'should_split': True,
        })
        resp = client.post(f"{BASE}/tasks/{env['task'].id}/complexity-assessment",
                           headers=env["headers"])
        d = resp.get_json()["data"]
        assert d["should_split"] is False
        assert d["recommended_subtasks"] == 1

    def test_creates_no_subtasks(self, env, client, monkeypatch):
        _llm_stub(monkeypatch, {'complexity_score': 5, 'recommended_subtasks': 2})
        before = Task.query.count()
        client.post(f"{BASE}/tasks/{env['task'].id}/complexity-assessment",
                    headers=env["headers"])
        assert Task.query.count() == before

    def test_requires_auth(self, env, client):
        resp = client.post(f"{BASE}/tasks/{env['task'].id}/complexity-assessment")
        assert resp.status_code == 401

    def test_other_user_project_forbidden(self, env, client, _isolated_app):
        # 另起一个用户，无该项目权限
        outsider = User(username=f"o_{uuid.uuid4().hex[:8]}",
                        email=f"o_{uuid.uuid4().hex[:6]}@t.io")
        db.session.add(outsider)
        db.session.commit()
        token = create_access_token(identity=str(outsider.id))
        resp = client.post(f"{BASE}/tasks/{env['task'].id}/complexity-assessment",
                           headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 403
