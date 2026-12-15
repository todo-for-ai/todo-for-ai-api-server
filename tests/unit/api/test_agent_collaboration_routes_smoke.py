"""协作面已注册端点的冒烟回归：这些路由长期无测试覆盖，曾因
未导入符号 / paginate_query 签名不匹配 / 方言专有 SQL 直接 500。"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import Agent, AgentStatus, Organization, User, db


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
def ctx(_isolated_app):
    app = _isolated_app
    user = User(username=f"u_{uuid.uuid4().hex[:8]}", email=f"u_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}",
                       slug=f"o_{uuid.uuid4().hex[:6]}", owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    agent = Agent(workspace_id=org.id, owner_id=user.id, creator_user_id=user.id,
                  name=f"ag_{uuid.uuid4().hex[:6]}", status=AgentStatus.ACTIVE,
                  capabilities=["code"], runner_enabled=True)
    db.session.add(agent)
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return {
        "client": app.test_client(),
        "agent": agent,
        "headers": {"Authorization": f"Bearer {token}"},
    }


class TestCollaborationRouteSmoke:
    @pytest.mark.parametrize("path", [
        "/todo-for-ai/api/v1/agents/protocols",
        "/todo-for-ai/api/v1/agents/conflicts",
        "/todo-for-ai/api/v1/agents/sandboxes",
        "/todo-for-ai/api/v1/agents/dashboard/metrics",
        "/todo-for-ai/api/v1/agents/dashboard/agent-monitor",
        "/todo-for-ai/api/v1/agents/collaboration-graph",
        "/todo-for-ai/api/v1/agents/health",
    ])
    def test_registered_endpoint_does_not_500(self, ctx, path):
        resp = ctx["client"].get(path, headers=ctx["headers"])
        assert resp.status_code == 200, resp.get_data(as_text=True)[:500]

    def test_knowledge_list_is_paginated_payload(self, ctx):
        path = f"/todo-for-ai/api/v1/agents/{ctx['agent'].id}/knowledge"
        resp = ctx["client"].get(path, headers=ctx["headers"])
        assert resp.status_code == 200
        data = resp.get_json()["data"]
        assert data["items"] == []
        assert data["pagination"]["page"] == 1
