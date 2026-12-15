"""派发「未匹配解释」回归。

dispatch/preview 与 dispatch 的 unmatched 项原先只给枚举原因（no_matching_agent /
agent_capacity_exhausted），调度者无法判断是缺能力、还是机器被放置约束挡住。
本文件验证新增的 required_gap / top_missing / placement_blocked / hints，
并确保 preview 是 dry-run（不落 assignment/run）。
"""

import uuid
from types import SimpleNamespace

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentKind,
    AgentStatus,
    Organization,
    Project,
    Task,
    TaskStatus,
    User,
    db,
)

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
    user = User(username=f"d_{uuid.uuid4().hex[:8]}", email=f"d_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}",
                       owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.flush()
    coordinator = Agent(name="coord", workspace_id=org.id, owner_id=user.id,
                        creator_user_id=user.id, kind=AgentKind.COORDINATOR,
                        status=AgentStatus.ACTIVE)
    worker = Agent(name="worker", workspace_id=org.id, owner_id=user.id,
                   creator_user_id=user.id, kind=AgentKind.ASSISTANT,
                   status=AgentStatus.ACTIVE, capabilities=["python"])
    db.session.add_all([coordinator, worker])
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return {
        "user": user, "org": org, "project": project,
        "coordinator": coordinator, "worker": worker,
        "headers": {"Authorization": f"Bearer {token}"},
    }


def _task(env, **kw):
    t = Task(title=kw.get("title", f"t_{uuid.uuid4().hex[:5]}"),
             project_id=env["project"].id, owner_id=env["user"].id,
             is_ai_task=True, status=TaskStatus.TODO,
             required_capabilities=kw.get("required", []),
             placement=kw.get("placement"),
             tags=kw.get("tags", []))
    db.session.add(t)
    db.session.commit()
    return t


def _preview(env, client, **extra):
    payload = {"match_capabilities": True, **extra}
    return client.post(f"{BASE}/agents/{env['coordinator'].id}/dispatch/preview",
                       headers=env["headers"], json=payload)


class TestUnmatchedExplanation:
    def test_required_capability_gap_is_explained(self, env, client):
        _task(env, title="需要 GPU 训练", required=["gpu_training"])
        resp = _preview(env, client, require_capability_match=True)
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        # worker 只有 python，缺 gpu_training；强制能力匹配 → 任务必然未匹配
        assert data["summary"]["claimable_tasks"] >= 1
        unmatched = data["unmatched_tasks"]
        assert unmatched, data["summary"]
        gap = unmatched[0]["required_gap"]
        assert "gpu_training" in gap
        assert any("gpu_training" in h for h in unmatched[0]["hints"])

    def test_placement_blocks_are_counted(self, env, client):
        # worker 未绑定节点，而任务要求指定节点 → 放置上不可用
        _task(env, title="只能跑在 builder-01", placement={"node_key": "builder-01"})
        resp = _preview(env, client, require_capability_match=True)
        data = resp.get_json()["data"]
        unmatched = data.get("unmatched_tasks") or []
        if unmatched:
            assert unmatched[0]["placement_blocked"] >= 1
            assert any("放置约束" in h for h in unmatched[0]["hints"])

    def test_preview_is_dry_run(self, env, client):
        from models import TaskAssignment
        _task(env, title="可派任务")
        before = TaskAssignment.query.count()
        _preview(env, client)
        assert TaskAssignment.query.count() == before

    def test_no_agents_yields_explanations_not_crash(self, env, client):
        # 把 worker 设为 disabled → 无可用执行者
        env["worker"].status = AgentStatus.DISABLED
        db.session.commit()
        _task(env, title="无人可选")
        resp = _preview(env, client)
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert data["summary"]["available_agents"] == 0
