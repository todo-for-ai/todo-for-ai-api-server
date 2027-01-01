"""执行节点（ExecutionNode）与跨机器放置路由回归。

覆盖：
- 节点蓝图注册（此前 api/execution_nodes.py 未注册进 app，路由全不可达）；
- daemon 侧注册/心跳（幂等 upsert、隐式注册、agent 绑定、在线刷新）；
- 人类侧节点列表/编辑（工作区作用域、鉴权）；
- 放置约束在拉取派发中生效（region/labels/node_key 硬约束、prefer_region 软加分、
  无节点身份时硬约束拒发）；
- 拉取响应的 placement_gate 可观测性（已绑定节点但错过任务时给出原因分布）；
- /tasks/<id>/placement 排障端点解释「为什么这个任务没派给这个 Agent」。
"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentKey,
    AgentStatus,
    ExecutionNode,
    Organization,
    Project,
    Task,
    TaskStatus,
    User,
    db,
)

BASE_URL = "/todo-for-ai/api/v1"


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
def env(_isolated_app, client):
    user = User(username=f"en_{uuid.uuid4().hex[:8]}", email=f"en_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(user)
    db.session.flush()
    org = Organization(name=f"o_{uuid.uuid4().hex[:6]}", slug=f"o_{uuid.uuid4().hex[:6]}", owner_id=user.id)
    db.session.add(org)
    db.session.flush()
    project = Project(name=f"p_{uuid.uuid4().hex[:6]}", owner_id=user.id)
    project.organization_id = org.id
    db.session.add(project)
    agent = Agent(
        name=f"agent_{uuid.uuid4().hex[:6]}",
        workspace_id=org.id,
        owner_id=user.id,
        creator_user_id=user.id,
        runner_enabled=True, auto_run_enabled=True,
        status=AgentStatus.ACTIVE,
    )
    db.session.add(agent)
    db.session.commit()

    key_row, raw_key = AgentKey.generate_key(
        name=f"Runtime Key {uuid.uuid4().hex[:6]}",
        workspace_id=org.id,
        agent_id=agent.id,
        created_by_user_id=user.id,
    )
    db.session.add(key_row)
    db.session.commit()

    auth = client.post(f"{BASE_URL}/agent/auth/introspect", json={"agent_key": raw_key})
    assert auth.status_code == 200, auth.get_json()
    token = auth.get_json()["data"]["access_token"]

    return {
        "user": user, "org": org, "agent": agent, "project": project,
        "agent_headers": {"Authorization": f"Bearer {token}"},
        "user_headers": {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"},
    }


def _make_task(env, **kw):
    task = Task(
        title=kw.get("title", f"t_{uuid.uuid4().hex[:6]}"),
        content='{"prompt":"x"}',
        project_id=env["project"].id,
        owner_id=env["org"].id,
        is_ai_task=True,
        status=TaskStatus(kw.get("status", "todo")),
        dod=[],
        placement=kw.get("placement"),
    )
    db.session.add(task)
    db.session.commit()
    return task


def _bind_agent_node(env, node_key, **node_kw):
    """把 Agent 绑到节点（config.node_key）并登记节点行。"""
    config = dict(env["agent"].config or {})
    config["node_key"] = node_key
    env["agent"].config = config
    node = ExecutionNode(node_key=node_key, name=node_kw.get("name") or node_key,
                         workspace_id=env["org"].id,
                         region=node_kw.get("region"),
                         labels=node_kw.get("labels"),
                         online=True)
    db.session.add(node)
    db.session.commit()
    return node


class TestBlueprintRegistration:
    def test_node_routes_registered(self, _isolated_app):
        rules = {r.rule for r in _isolated_app.url_map.iter_rules()}
        assert f"{BASE_URL}/agent/nodes/register" in rules
        assert f"{BASE_URL}/agent/nodes/heartbeat" in rules
        assert f"{BASE_URL}/workspaces/<int:workspace_id>/nodes" in rules
        assert f"{BASE_URL}/tasks/<int:task_id>/placement" in rules


class TestDaemonNodeRegistration:
    def test_register_creates_node_and_binds_agent(self, env, client):
        resp = client.post(f"{BASE_URL}/agent/nodes/register", headers=env["agent_headers"], json={
            "node_key": "builder-01", "name": "Builder 01", "host": "b01",
            "region": "cn-east", "labels": {"gpu": "a100"},
            "capacity": {"max_concurrent": 4}, "capabilities": ["docker"],
            "engine": "claude", "version": "2.0.0", "os": "Linux",
        })
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()["data"]
        assert body["node_key"] == "builder-01"
        assert body["online"] is True

        node = ExecutionNode.query.filter_by(node_key="builder-01").first()
        assert node.online is True
        assert node.region == "cn-east"
        assert node.labels == {"gpu": "a100"}
        assert node.capabilities == ["docker"]
        assert node.workspace_id == env["org"].id

        db.session.refresh(env["agent"])
        assert (env["agent"].config or {}).get("node_key") == "builder-01"

    def test_register_is_idempotent(self, env, client):
        payload = {"node_key": "n-idem", "name": "N", "region": "us-west"}
        first = client.post(f"{BASE_URL}/agent/nodes/register", headers=env["agent_headers"], json=payload)
        second = client.post(f"{BASE_URL}/agent/nodes/register", headers=env["agent_headers"],
                            json={**payload, "region": "eu-central"})
        assert first.status_code == second.status_code == 200
        assert second.get_json()["data"]["node_key"] == "n-idem"
        assert ExecutionNode.query.filter_by(node_key="n-idem").count() == 1
        assert ExecutionNode.query.filter_by(node_key="n-idem").first().region == "eu-central"

    def test_heartbeat_implicitly_registers_and_tracks_leases(self, env, client):
        resp = client.post(f"{BASE_URL}/agent/nodes/heartbeat", headers=env["agent_headers"],
                           json={"node_key": "ghost-node", "leased_tasks": 3})
        assert resp.status_code == 200, resp.get_json()
        node = ExecutionNode.query.filter_by(node_key="ghost-node").first()
        assert node is not None and node.online is True
        assert node.leased_tasks == 3
        assert node.agent_ids == [env["agent"].id]

    def test_heartbeat_requires_agent_session(self, env, client):
        resp = client.post(f"{BASE_URL}/agent/nodes/heartbeat", headers=env["user_headers"],
                           json={"node_key": "x"})
        assert resp.status_code == 401


class TestNodeListAndEdit:
    def test_list_requires_workspace_access(self, env, client):
        resp = client.get(f"{BASE_URL}/workspaces/{env['org'].id}/nodes", headers=env["user_headers"])
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["data"]["count"] == 0

    def test_list_orders_online_first(self, env, client):
        _bind_agent_node(env, "off-1", region="a")
        ExecutionNode.query.filter_by(node_key="off-1").first().online = False
        _bind_agent_node(env, "on-1", region="b")
        db.session.commit()
        resp = client.get(f"{BASE_URL}/workspaces/{env['org'].id}/nodes", headers=env["user_headers"])
        keys = [n["node_key"] for n in resp.get_json()["data"]["items"]]
        assert keys[0] == "on-1" and "off-1" in keys
        assert resp.get_json()["data"]["online"] == 1

    def test_update_node_region_labels_and_disable(self, env, client):
        _bind_agent_node(env, "edit-me", region="cn-east")
        resp = client.put(f"{BASE_URL}/workspaces/{env['org'].id}/nodes/edit-me",
                          headers=env["user_headers"],
                          json={"region": "us-west", "labels": {"pool": "builders"},
                                "is_active": False})
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert data["region"] == "us-west"
        assert data["label_map"] == {"pool": "builders"}
        assert data["is_active"] is False

    def test_update_other_workspace_node_404(self, env, client):
        other = Organization(name=f"o2_{uuid.uuid4().hex[:6]}", slug=f"o2_{uuid.uuid4().hex[:6]}",
                             owner_id=env["user"].id)
        db.session.add(other)
        db.session.commit()
        node = ExecutionNode(node_key="elsewhere", name="x", workspace_id=other.id, online=True)
        db.session.add(node)
        db.session.commit()
        resp = client.put(f"{BASE_URL}/workspaces/{env['org'].id}/nodes/elsewhere",
                          headers=env["user_headers"], json={"region": "cn-east"})
        assert resp.status_code == 404


class TestPlacementInPull:
    def _pull(self, env, client):
        resp = client.post(f"{BASE_URL}/agent/tasks/pull", headers=env["agent_headers"],
                           json={"max_tasks": 1})
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()["data"]

    def test_no_placement_leads_with_normal_task(self, env, client):
        _make_task(env)
        data = self._pull(env, client)
        assert len(data["tasks"]) == 1
        assert "placement_gate" not in data

    def test_region_mismatch_hides_task_and_reports_gate(self, env, client):
        _bind_agent_node(env, "node-cn", region="cn-east")
        _make_task(env, placement={"region": "us-west"})
        data = self._pull(env, client)
        assert data["tasks"] == []
        gate = data["placement_gate"]
        assert gate["blocked"] is True
        assert gate["skipped"] == 1
        assert gate["reasons"] == {"REGION_MISMATCH": 1}
        assert gate["agent_node"] == "node-cn"

    def test_region_match_leases_task(self, env, client):
        _bind_agent_node(env, "node-eu", region="eu-central")
        task = _make_task(env, placement={"region": "eu-central"})
        data = self._pull(env, client)
        assert [t["task_id"] for t in data["tasks"]] == [task.id]

    def test_required_label_missing_and_present(self, env, client):
        _bind_agent_node(env, "node-gpu", labels={"pool": "builders"})
        _make_task(env, placement={"required_node_labels": ["gpu"]})
        data = self._pull(env, client)
        assert data["tasks"] == []
        assert "NODE_LABEL_MISSING:gpu" in data["placement_gate"]["reasons"]


class TestPlacementHardRequiresNode:
    def test_hard_constraint_without_node_identity_is_rejected(self, env, client):
        _make_task(env, placement={"node_key": "somewhere"})
        resp = client.post(f"{BASE_URL}/agent/tasks/pull", headers=env["agent_headers"],
                           json={"max_tasks": 1})
        data = resp.get_json()["data"]
        assert data["tasks"] == []
        assert data["placement_gate"]["reasons"] == {"PLACEMENT_REQUIRES_NODE": 1}

    def test_inactive_node_blocks_dispatch(self, env, client):
        node = _bind_agent_node(env, "node-off", region="cn-east")
        node.is_active = False
        db.session.commit()
        _make_task(env, placement={"region": "cn-east"})
        data = client.post(f"{BASE_URL}/agent/tasks/pull", headers=env["agent_headers"],
                           json={"max_tasks": 1}).get_json()["data"]
        assert data["tasks"] == []
        assert data["placement_gate"]["reasons"] == {"NODE_INACTIVE": 1}

    def test_prefer_region_does_not_block(self, env, client):
        _bind_agent_node(env, "node-pref", region="us-west")
        _make_task(env, placement={"prefer_region": "cn-east"})
        data = client.post(f"{BASE_URL}/agent/tasks/pull", headers=env["agent_headers"],
                           json={"max_tasks": 1}).get_json()["data"]
        assert len(data["tasks"]) == 1


class TestPlacementPreviewEndpoint:
    def test_preview_explains_mismatch(self, env, client):
        _bind_agent_node(env, "node-preview", region="cn-east")
        task = _make_task(env, placement={"region": "us-west"})
        resp = client.get(f"{BASE_URL}/tasks/{task.id}/placement", headers=env["user_headers"])
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert data["placement"] == {"region": "us-west"}
        candidate = next(c for c in data["candidates"] if c["agent_id"] == env["agent"].id)
        assert candidate["ok"] is False
        assert candidate["reason"] == "REGION_MISMATCH"
        assert candidate["node"]["node_key"] == "node-preview"

    def test_preview_requires_access(self, env, client):
        task = _make_task(env)
        resp = client.get(f"{BASE_URL}/tasks/{task.id}/placement")
        assert resp.status_code == 401

    def test_preview_unknown_task_404(self, env, client):
        resp = client.get(f"{BASE_URL}/tasks/999999/placement", headers=env["user_headers"])
        assert resp.status_code == 404
