"""模块内漏导入修复的回归：真实调用原先必然 500 的写接口。

这些缺陷的共同点：模块导入阶段正常（名字只在使用时查找），只有走到某个
具体分支才 NameError。原有单测从未覆盖，所以一直潜伏。本文件按「真实
HTTP 调用」验证修复生效，并用 scripts/check_unresolved_names.py 作为
静态守卫（CI 可跑）。
"""

import subprocess
import sys
import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentChannel,
    AgentKind,
    AgentReputation,
    AgentRun,
    AgentRunStatus,
    AgentStatus,
    CollaborationProtocol,
    Organization,
    Project,
    RunLog,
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
    user = User(username=f"m_{uuid.uuid4().hex[:8]}", email=f"m_{uuid.uuid4().hex[:6]}@t.io")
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
    agent = Agent(name="worker", workspace_id=org.id, owner_id=user.id,
                  creator_user_id=user.id, kind=AgentKind.ASSISTANT,
                  status=AgentStatus.ACTIVE, capabilities=["python"])
    db.session.add(agent)
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return {
        "user": user, "org": org, "project": project, "agent": agent,
        "headers": {"Authorization": f"Bearer {token}"},
    }


class TestPreviouslyBrokenWriteEndpoints:
    def test_create_protocol_no_longer_500(self, env, client):
        resp = client.post(f"{BASE}/agents/protocols", headers=env["headers"], json={
            "protocol_type": "proposal",
            "title": "是否采用站点联邦",
            "initiator_agent_id": env["agent"].id,
            "project_id": env["project"].id,
        })
        assert resp.status_code == 201, resp.get_json()
        assert CollaborationProtocol.query.count() == 1

    def test_create_channel_no_longer_500(self, env, client):
        resp = client.post(f"{BASE}/agents/channels", headers=env["headers"], json={
            "name": "跨机器协作",
            "project_id": env["project"].id,
            "agent_ids": [env["agent"].id],
        })
        assert resp.status_code == 201, resp.get_json()
        assert AgentChannel.query.count() == 1
        assert resp.get_json()["data"]["members"]

    def test_append_run_logs_no_longer_500(self, env, client):
        task = Task(title="日志任务", project_id=env["project"].id,
                    owner_id=env["user"].id, is_ai_task=True, status=TaskStatus.IN_PROGRESS)
        db.session.add(task)
        db.session.flush()
        run = AgentRun(task_id=task.id, agent_id=env["agent"].id,
                       status=AgentRunStatus.RUNNING)
        db.session.add(run)
        db.session.commit()
        resp = client.post(f"{BASE}/agents/runs/{run.id}/logs",
                           headers=env["headers"], json={
                               "entries": [{"level": "info", "message": "hello"},
                                           {"level": "warn", "message": "careful"}],
                           })
        assert resp.status_code in (200, 201), resp.get_json()
        assert RunLog.query.filter_by(run_id=run.id).count() == 2

    def test_reputation_history_no_longer_500(self, env, client):
        # 写一条声誉再读历史（历史端点此前的 AuditLog 未导入）
        rep = AgentReputation(agent_id=env["agent"].id, score=80, total_tasks=5)
        db.session.add(rep)
        db.session.commit()
        resp = client.get(f"{BASE}/agents/{env['agent'].id}/reputation/history",
                          headers=env["headers"])
        assert resp.status_code == 200, resp.get_json()


class TestStaticGuard:
    def test_static_guard_reports_clean(self):
        """scripts/check_unresolved_names.py 是这类缺陷的 CI 守卫：当前必须全绿。"""
        import pathlib
        root = pathlib.Path(__file__).resolve().parents[3]
        proc = subprocess.run(
            [sys.executable, 'scripts/check_unresolved_names.py', 'api/agents'],
            cwd=str(root), capture_output=True, text=True,
        )
        assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-1000:]
        assert '未发现新的未定义引用' in proc.stdout
