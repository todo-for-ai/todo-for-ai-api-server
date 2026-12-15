"""任务派发字段（能力要求 / 放置约束）入口归一化回归。

真实缺陷：tasks 创建/更新接口的 optional_fields 白名单里没有
required_capabilities 与 placement，前端或 API 传了会被**静默丢弃**，
导致「创建时选的能力要求」从未生效、派发解释永远说不出缺口。
"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import Organization, Project, Task, TaskStatus, User, db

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
    user = User(username=f"r_{uuid.uuid4().hex[:8]}", email=f"r_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id)
    db.session.add(project)
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return {"user": user, "project": project,
            "headers": {"Authorization": f"Bearer {token}"}}


class TestNormalizers:
    def test_capabilities_string_and_case(self):
        from api.tasks.task_work_routing import _normalize_required_capabilities
        caps, err = _normalize_required_capabilities('GPU_Training， Python ,,, gpu_training')
        assert err is None
        assert caps == ['gpu_training', 'python']

    def test_capabilities_space_separated(self):
        from api.tasks.task_work_routing import _normalize_required_capabilities
        caps, err = _normalize_required_capabilities('research writing')
        assert err is None
        assert caps == ['research', 'writing']

    def test_capabilities_rejects_wrong_type(self):
        from api.tasks.task_work_routing import _normalize_required_capabilities
        caps, err = _normalize_required_capabilities(123)
        assert caps is None and err

    def test_placement_valid_and_invalid(self):
        from api.tasks.task_work_routing import _normalize_task_placement
        ok, err = _normalize_task_placement({'region': 'CN-EAST', 'required_node_labels': ['gpu']})
        assert err is None and ok['region'] == 'cn-east'
        bad, err2 = _normalize_task_placement({'bogus': 1})
        assert bad is None and 'unknown placement' in err2


class TestTaskEndpointsStoreRoutingFields:
    def test_create_stores_capabilities_and_placement(self, env, client):
        resp = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "GPU 训练",
            "project_id": env["project"].id,
            "required_capabilities": "GPU_Training, python",
            "placement": {"required_node_labels": ["gpu"]},
            "is_ai_task": True,
        })
        assert resp.status_code == 201, resp.get_json()
        task = db.session.get(Task, resp.get_json()["data"]["id"])
        assert task.required_capabilities == ["gpu_training", "python"]
        assert task.placement == {"required_node_labels": ["gpu"]}

    def test_invalid_placement_is_rejected(self, env, client):
        resp = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "x", "project_id": env["project"].id,
            "placement": {"bogus_key": 1},
        })
        assert resp.status_code == 400
        assert "unknown placement" in resp.get_json()["message"]

    def test_update_changes_capabilities(self, env, client):
        created = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "t", "project_id": env["project"].id,
            "required_capabilities": ["a", "b"],
        }).get_json()["data"]
        resp = client.put(f"{BASE}/tasks/{created['id']}", headers=env["headers"],
                          json={"required_capabilities": ["b"]})
        assert resp.status_code == 200, resp.get_json()
        task = db.session.get(Task, created["id"])
        assert task.required_capabilities == ["b"]

    def test_update_can_clear_placement(self, env, client):
        created = client.post(f"{BASE}/tasks", headers=env["headers"], json={
            "title": "t", "project_id": env["project"].id,
            "placement": {"region": "cn-east"},
        }).get_json()["data"]
        resp = client.put(f"{BASE}/tasks/{created['id']}", headers=env["headers"],
                          json={"placement": {}})
        assert resp.status_code == 200, resp.get_json()
        assert db.session.get(Task, created["id"]).placement == {}
