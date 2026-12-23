"""多用户 + 多 Agent 混合开发同一项目的权限与协作回归。"""

import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import (
    Agent,
    AgentKey,
    AgentStatus,
    Organization,
    Project,
    ProjectMember,
    ProjectMemberRole,
    ProjectMemberStatus,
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


def _mk_user(prefix):
    u = User(username=f"{prefix}_{uuid.uuid4().hex[:8]}",
             email=f"{prefix}_{uuid.uuid4().hex[:6]}@t.io")
    db.session.add(u)
    db.session.flush()
    return u


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def _agent_headers(client, agent, workspace_id, owner):
    key_row, raw_key = AgentKey.generate_key(
        name=f"k_{uuid.uuid4().hex[:6]}",
        workspace_id=workspace_id,
        agent_id=agent.id,
        created_by_user_id=owner.id,
    )
    db.session.add(key_row)
    db.session.commit()
    resp = client.post(f"{BASE}/agent/auth/introspect", json={"agent_key": raw_key})
    assert resp.status_code == 200, resp.get_json()
    token = resp.get_json()["data"]["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _member(project, user, role):
    row = ProjectMember(
        project_id=project.id, user_id=user.id, role=role,
        status=ProjectMemberStatus.ACTIVE,
    )
    db.session.add(row)
    db.session.flush()
    return row


@pytest.fixture
def world(_isolated_app, client):
    owner = _mk_user("ow")
    member = _mk_user("mem")
    viewer = _mk_user("vw")
    outsider = _mk_user("out")
    org = Organization(name=f"org_{uuid.uuid4().hex[:6]}",
                       slug=f"org-{uuid.uuid4().hex[:8]}", owner_id=owner.id)
    db.session.add(org)
    db.session.flush()

    # 挂组织的共享项目
    project = Project(name=f"proj_{uuid.uuid4().hex[:6]}", owner_id=owner.id,
                      organization_id=org.id)
    db.session.add(project)
    db.session.flush()
    _member(project, member, ProjectMemberRole.MEMBER)
    _member(project, viewer, ProjectMemberRole.VIEWER)

    # 工作区 Agent（owner 名下，显式授权本项目）
    ws_agent = Agent(
        name=f"ws_{uuid.uuid4().hex[:6]}", workspace_id=org.id,
        owner_id=owner.id, creator_user_id=owner.id, status=AgentStatus.ACTIVE,
        allowed_project_ids=[project.id],
    )
    # 成员名下的工作区 Agent（同组织 -> 工作区授权）
    member_ws_agent = Agent(
        name=f"mws_{uuid.uuid4().hex[:6]}", workspace_id=org.id,
        owner_id=member.id, creator_user_id=member.id, status=AgentStatus.ACTIVE,
        allowed_project_ids=[project.id],
    )
    db.session.add_all([ws_agent, member_ws_agent])
    db.session.flush()

    task = Task(title="shared task", content="x", project_id=project.id,
                owner_id=owner.id, creator_id=owner.id,
                status=TaskStatus.TODO, priority="MEDIUM")
    db.session.add(task)

    # 个人（未挂组织）共享项目：无工作区 Agent，只能靠成员名下 Agent
    personal = Project(name=f"personal_{uuid.uuid4().hex[:6]}", owner_id=owner.id)
    db.session.add(personal)
    db.session.flush()
    _member(personal, member, ProjectMemberRole.MEMBER)
    _member(personal, viewer, ProjectMemberRole.VIEWER)

    member_agent = Agent(
        name=f"mem_agent_{uuid.uuid4().hex[:6]}", workspace_id=org.id,
        owner_id=member.id, creator_user_id=member.id, status=AgentStatus.ACTIVE,
    )
    viewer_agent = Agent(
        name=f"vw_agent_{uuid.uuid4().hex[:6]}", workspace_id=org.id,
        owner_id=viewer.id, creator_user_id=viewer.id, status=AgentStatus.ACTIVE,
    )
    outsider_agent = Agent(
        name=f"out_agent_{uuid.uuid4().hex[:6]}", workspace_id=None,
        owner_id=outsider.id, creator_user_id=outsider.id, status=AgentStatus.ACTIVE,
    )
    db.session.add_all([member_agent, viewer_agent, outsider_agent])
    db.session.flush()

    personal_task = Task(title="personal shared task", content="y",
                         project_id=personal.id, owner_id=owner.id,
                         creator_id=owner.id, status=TaskStatus.TODO,
                         priority="MEDIUM")
    db.session.add(personal_task)
    db.session.commit()

    member_agent_headers = _agent_headers(client, member_agent, org.id, member)
    viewer_agent_headers = _agent_headers(client, viewer_agent, org.id, viewer)

    return {
        "owner": owner, "member": member, "viewer": viewer, "outsider": outsider,
        "org": org, "project": project, "personal": personal,
        "task": task, "personal_task": personal_task,
        "ws_agent": ws_agent, "member_ws_agent": member_ws_agent,
        "member_agent": member_agent, "viewer_agent": viewer_agent,
        "outsider_agent": outsider_agent,
        "owner_headers": _headers(owner), "member_headers": _headers(member),
        "viewer_headers": _headers(viewer), "outsider_headers": _headers(outsider),
        "member_agent_headers": member_agent_headers,
        "viewer_agent_headers": viewer_agent_headers,
    }


def _agent_ref(agent):
    return {"type": "agent", "id": agent.id, "name": agent.name}


def _human_ref(user):
    return {"type": "human", "id": user.id, "name": user.username}


class TestTaskWritePermissions:
    def test_viewer_is_read_only_and_outsider_denied(self, client, world):
        t = world["task"]
        vh = world["viewer_headers"]
        oh = world["owner_headers"]
        assert client.get(f"{BASE}/tasks/{t.id}", headers=vh).status_code == 200
        assert client.put(f"{BASE}/tasks/{t.id}", headers=vh, json={"title": "x"}).status_code == 403
        assert client.delete(f"{BASE}/tasks/{t.id}", headers=vh).status_code == 403
        assert client.post(f"{BASE}/tasks/{t.id}/chat", headers=vh,
                           json={"content": "hi"}).status_code == 403
        assert client.post(f"{BASE}/tasks/{t.id}/logs", headers=vh,
                           json={"content": "hi"}).status_code == 403
        assert client.post(f"{BASE}/tasks/{t.id}/attachments", headers=vh,
                           data={}).status_code == 403
        assert client.post(f"{BASE}/tasks/batch/update-status", headers=vh,
                           json={"task_ids": [t.id], "status": "in_progress"}).status_code == 403
        assert client.post(f"{BASE}/tasks/batch/assign", headers=vh,
                           json={"task_ids": [t.id], "assignees": [_human_ref(world["member"])]}).status_code == 403
        assert client.post(f"{BASE}/tasks/batch/delete", headers=vh,
                           json={"task_ids": [t.id]}).status_code == 403
        assert client.put(f"{BASE}/tasks/{t.id}/dependencies", headers=vh,
                          json={"blocked_by": []}).status_code == 403
        assert client.post(f"{BASE}/tasks/{t.id}/delegate", headers=vh,
                           json={"agent_id": world["ws_agent"].id}).status_code == 403
        assert client.post(f"{BASE}/tasks/{t.id}/reclaim", headers=vh).status_code == 403
        assert client.post(f"{BASE}/tasks/{t.id}/agent/stop", headers=vh).status_code == 403
        assert client.post(f"{BASE}/tasks/{t.id}/review", headers=vh,
                           json={"decision": "approve"}).status_code == 403

        out = world["outsider_headers"]
        assert client.get(f"{BASE}/tasks/{t.id}", headers=out).status_code == 403
        assert client.put(f"{BASE}/tasks/{t.id}", headers=out, json={"title": "x"}).status_code == 403

        # 成员可编辑、可聊天/写日志
        mh = world["member_headers"]
        assert client.put(f"{BASE}/tasks/{t.id}", headers=mh, json={"title": "member edited"}).status_code == 200
        assert client.post(f"{BASE}/tasks/{t.id}/chat", headers=mh,
                           json={"content": "member chat"}).status_code == 201
        assert client.post(f"{BASE}/tasks/{t.id}/logs", headers=mh,
                           json={"content": "member log"}).status_code == 201

    def test_review_queue_scoped_to_editors(self, client, world):
        t = world["task"]
        t.status = TaskStatus.REVIEW
        db.session.commit()
        url = f"{BASE}/tasks/workspaces/{world['org'].id}/reviews/pending"
        owner_items = client.get(url, headers=world["owner_headers"]).get_json()["data"]["items"]
        member_items = client.get(url, headers=world["member_headers"]).get_json()["data"]["items"]
        viewer_items = client.get(url, headers=world["viewer_headers"]).get_json()["data"]["items"]
        outsider_items = client.get(url, headers=world["outsider_headers"]).get_json()["data"]["items"]
        assert any(item["id"] == t.id for item in owner_items)
        assert any(item["id"] == t.id for item in member_items)
        assert all(item["id"] != t.id for item in viewer_items)
        assert all(item["id"] != t.id for item in outsider_items)


class TestParticipantsAndDelegation:
    def test_participant_validation_rejects_outsider_and_unauthorized_agent(self, client, world):
        p = world["personal"]
        mh = world["member_headers"]
        oh = world["owner_headers"]

        ok = client.post(f"{BASE}/tasks", headers=oh, json={
            "title": "valid", "project_id": p.id,
            "assignees": [_human_ref(world["member"]), _agent_ref(world["member_agent"])],
        })
        assert ok.status_code == 201, ok.get_json()

        bad_human = client.post(f"{BASE}/tasks", headers=oh, json={
            "title": "bad human", "project_id": p.id,
            "assignees": [_human_ref(world["outsider"])],
        })
        assert bad_human.status_code == 400
        assert bad_human.get_json()["error_details"]["code"] == "INVALID_PARTICIPANT"

        bad_agent = client.post(f"{BASE}/tasks", headers=oh, json={
            "title": "bad agent", "project_id": p.id,
            "assignees": [_agent_ref(world["viewer_agent"])],
        })
        assert bad_agent.status_code == 400

        outsider_agent = client.post(f"{BASE}/tasks", headers=oh, json={
            "title": "outsider agent", "project_id": p.id,
            "assignees": [_agent_ref(world["outsider_agent"])],
        })
        assert outsider_agent.status_code == 400

        # 成员更新 assignees / mentions 到项目内成员 Agent 可通过，越权参与者 400
        t = world["personal_task"]
        upd = client.put(f"{BASE}/tasks/{t.id}", headers=mh, json={
            "assignees": [_agent_ref(world["member_agent"])],
            "mentions": [_human_ref(world["member"])],
        })
        assert upd.status_code == 200, upd.get_json()
        bad_upd = client.put(f"{BASE}/tasks/{t.id}", headers=mh, json={
            "mentions": [_agent_ref(world["outsider_agent"])],
        })
        assert bad_upd.status_code == 400

        # 批量 assign 同样校验
        bad_batch = client.post(f"{BASE}/tasks/batch/assign", headers=mh, json={
            "task_ids": [t.id], "assignees": [_agent_ref(world["viewer_agent"])],
        })
        assert bad_batch.status_code == 400
        ok_batch = client.post(f"{BASE}/tasks/batch/assign", headers=mh, json={
            "task_ids": [t.id], "assignees": [_agent_ref(world["member_agent"])],
        })
        assert ok_batch.status_code == 200

    def test_delegate_to_member_agent_and_reject_unauthorized(self, client, world):
        t = world["personal_task"]
        mh = world["member_headers"]
        denied = client.post(f"{BASE}/tasks/{t.id}/delegate", headers=mh,
                             json={"agent_id": world["viewer_agent"].id})
        assert denied.status_code == 403
        resp = client.post(f"{BASE}/tasks/{t.id}/delegate", headers=mh,
                           json={"agent_id": world["member_agent"].id})
        assert resp.status_code == 200, resp.get_json()
        assignees = resp.get_json()["data"]["assignees"]
        assert any(a.get("type") == "agent" and a.get("id") == world["member_agent"].id for a in assignees)
        reclaim = client.post(f"{BASE}/tasks/{t.id}/reclaim", headers=mh)
        assert reclaim.status_code == 200


class TestAgentCollaborationOnSharedProjects:
    def test_shared_context_events_handoff_subtask(self, client, world):
        t = world["task"]
        mh = world["member_headers"]
        oh = world["owner_headers"]

        # 项目成员署名成员名下 Agent
        ctx = client.put(f"{BASE}/agents/tasks/{t.id}/shared-context", headers=mh,
                         json={"key": "plan", "value": "v1",
                               "agent_id": world["member_ws_agent"].id})
        assert ctx.status_code == 201, ctx.get_json()
        assert ctx.get_json()["data"]["author_agent_id"] == world["member_ws_agent"].id
        # Viewer 只读上下文；外部用户 404
        assert client.get(f"{BASE}/agents/tasks/{t.id}/shared-context",
                          headers=world["viewer_headers"]).status_code == 200
        assert client.put(f"{BASE}/agents/tasks/{t.id}/shared-context",
                          headers=world["viewer_headers"],
                          json={"key": "x", "value": "y"}).status_code == 404
        assert client.get(f"{BASE}/agents/tasks/{t.id}/shared-context",
                          headers=world["outsider_headers"]).status_code == 404
        # Viewer 名下 Agent 未被授权写：404
        assert client.put(f"{BASE}/agents/tasks/{t.id}/shared-context",
                          headers=world["viewer_headers"],
                          json={"key": "x", "value": "y",
                                "agent_id": world["viewer_agent"].id}).status_code == 404

        # 事件：成员以成员 Agent 身份发消息并 @ 另一成员 Agent
        ev = client.post(f"{BASE}/agents/tasks/{t.id}/events", headers=mh, json={
            "event_type": "message", "content": "cross-agent hi",
            "agent_id": world["member_ws_agent"].id,
            "to_agent_id": world["ws_agent"].id,
        })
        assert ev.status_code == 201, ev.get_json()
        # 越权 Agent 作为 actor/target 被拒绝
        assert client.post(f"{BASE}/agents/tasks/{t.id}/events", headers=mh, json={
            "content": "bad", "agent_id": world["outsider_agent"].id,
        }).status_code == 404
        assert client.get(f"{BASE}/agents/tasks/{t.id}/events",
                          headers=world["outsider_headers"]).status_code == 404

        # 交接给另一成员名下 Agent
        handoff = client.post(f"{BASE}/agents/tasks/{t.id}/handoff", headers=mh,
                              json={"to_agent_id": world["member_ws_agent"].id,
                                    "reason": "cross member handoff"})
        assert handoff.status_code == 201, handoff.get_json()
        # 交接给未授权 Agent 拒绝
        assert client.post(f"{BASE}/agents/tasks/{t.id}/handoff", headers=mh,
                           json={"to_agent_id": world["outsider_agent"].id}).status_code == 404

        # 子任务归属项目 owner，而非创建者
        sub = client.post(f"{BASE}/agents/tasks/{t.id}/subtasks", headers=mh,
                          json={"title": "child task",
                                "agent_id": world["member_ws_agent"].id})
        assert sub.status_code == 201, sub.get_json()
        assert sub.get_json()["data"]["owner_id"] == world["owner"].id

    def test_personal_project_member_agent_collaboration(self, client, world):
        t = world["personal_task"]
        oh = world["owner_headers"]
        mh = world["member_headers"]
        # 个人项目负责人可把成员名下 Agent 设为参与者
        upd = client.put(f"{BASE}/tasks/{t.id}", headers=oh, json={
            "assignees": [_agent_ref(world["member_agent"])],
        })
        assert upd.status_code == 200, upd.get_json()

        # 项目概览列出成员授权 Agent，排除未授权 Agent；外部用户 403
        ov = client.get(f"{BASE}/projects/{world['personal'].id}/overview", headers=oh)
        assert ov.status_code == 200, ov.get_json()
        ids = {a["id"] for a in ov.get_json()["data"]["agents"]}
        assert world["member_agent"].id in ids
        assert world["viewer_agent"].id not in ids
        assert world["outsider_agent"].id not in ids
        member_ov = client.get(f"{BASE}/projects/{world['personal'].id}/overview", headers=mh)
        assert member_ov.status_code == 200
        assert client.get(f"{BASE}/projects/{world['personal'].id}/overview",
                          headers=world["outsider_headers"]).status_code == 403

        # Agent 侧接口：授权 Agent 可读聊天/写聊天/看预算/写日志/求助
        mah = world["member_agent_headers"]
        vah = world["viewer_agent_headers"]
        assert client.get(f"{BASE}/tasks/agent/{t.id}/chat", headers=mah).status_code == 200
        assert client.post(f"{BASE}/tasks/agent/{t.id}/chat", headers=mah,
                           json={"content": "agent chat"}).status_code == 201
        assert client.post(f"{BASE}/tasks/agent/{t.id}/help-request", headers=mah,
                           json={"content": "need help"}).status_code == 201
        assert client.get(f"{BASE}/tasks/agent/{t.id}/budget", headers=mah).status_code == 200
        assert client.post(f"{BASE}/tasks/agent/{t.id}/budget-report", headers=mah,
                           json={"tokens_used": 10}).status_code == 200
        # 人类成员读/写预算；Viewer 只读不可上报
        assert client.get(f"{BASE}/tasks/{t.id}/budget", headers=mh).status_code == 200
        assert client.get(f"{BASE}/tasks/{t.id}/budget", headers=world["viewer_headers"]).status_code == 200
        assert client.post(f"{BASE}/tasks/{t.id}/budget-report", headers=world["viewer_headers"],
                           json={"tokens_used": 5}).status_code == 403
        assert client.get(f"{BASE}/agent/tasks/{t.id}/logs", headers=mah).status_code == 200
        assert client.post(f"{BASE}/agent/tasks/{t.id}/logs", headers=mah,
                           json={"content": "agent log"}).status_code == 201

        # Viewer 名下 Agent 在会员角色约束下只读：读接口 200、写接口 403
        assert client.get(f"{BASE}/tasks/agent/{t.id}/chat", headers=vah).status_code == 200
        assert client.post(f"{BASE}/tasks/agent/{t.id}/chat", headers=vah,
                           json={"content": "x"}).status_code == 403
        assert client.post(f"{BASE}/tasks/agent/{t.id}/help-request", headers=vah,
                           json={"content": "x"}).status_code == 403
        assert client.get(f"{BASE}/tasks/agent/{t.id}/budget", headers=vah).status_code == 200
        assert client.post(f"{BASE}/tasks/agent/{t.id}/budget-report", headers=vah,
                           json={"tokens_used": 1}).status_code == 403
        assert client.get(f"{BASE}/agent/tasks/{t.id}/logs", headers=vah).status_code == 200
        assert client.post(f"{BASE}/agent/tasks/{t.id}/logs", headers=vah,
                           json={"content": "x"}).status_code == 403

        # 个人项目的成员名下 Agent 可协作文档/事件/交接
        assert client.put(f"{BASE}/agents/tasks/{t.id}/shared-context", headers=mh,
                          json={"key": "k", "value": "v",
                                "agent_id": world["member_agent"].id}).status_code == 201
        # Viewer 不能写，但可只读
        assert client.get(f"{BASE}/agents/tasks/{t.id}/shared-context",
                          headers=world["viewer_headers"]).status_code == 200
        assert client.put(f"{BASE}/agents/tasks/{t.id}/shared-context",
                          headers=world["viewer_headers"],
                          json={"key": "k2", "value": "v2"}).status_code == 404


class TestSharedProjectAgentCollaboration:
    def test_member_broadcast_and_direct_message_in_project(self, client, world):
        mh = world["member_headers"]
        vh = world["viewer_headers"]
        oh = world["outsider_headers"]
        t = world["task"]
        from_agent = world["member_ws_agent"]
        to_agent = world["ws_agent"]

        # 共享项目成员广播到项目内其他可协作 Agent
        resp = client.post(
            f"{BASE}/agents/agents/{from_agent.id}/broadcast",
            headers=mh,
            json={"content": "hello shared project", "task_id": t.id},
        )
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()["data"]
        assert to_agent.id in data["recipient_agent_ids"]
        assert from_agent.id not in data["recipient_agent_ids"]

        # 只读成员 / 项目外用户不允许在项目任务上广播
        assert client.post(
            f"{BASE}/agents/agents/{world['viewer_agent'].id}/broadcast",
            headers=vh,
            json={"content": "no", "task_id": t.id},
        ).status_code == 403
        assert client.post(
            f"{BASE}/agents/agents/{world['outsider_agent'].id}/broadcast",
            headers=oh,
            json={"content": "no", "task_id": t.id},
        ).status_code == 404

        # 成员可让共享项目内两个 Agent 围绕任务直连
        dm = client.post(
            f"{BASE}/agents/{from_agent.id}/message/{to_agent.id}",
            headers=mh,
            json={"content": "coordinate", "task_id": t.id},
        )
        assert dm.status_code == 200, dm.get_json()

        # 只读成员在项目任务语境下不能直连
        dm_viewer = client.post(
            f"{BASE}/agents/{world['viewer_agent'].id}/message/{to_agent.id}",
            headers=vh,
            json={"content": "no", "task_id": t.id},
        )
        assert dm_viewer.status_code == 403

        # 成员可查看共享项目 Agent 的收件箱/日程/知识只读入口
        assert client.get(
            f"{BASE}/agents/{from_agent.id}/working-schedule", headers=mh
        ).status_code == 200
        assert client.get(
            f"{BASE}/agents/{from_agent.id}/working-schedule", headers=vh
        ).status_code == 200
        assert client.put(
            f"{BASE}/agents/{to_agent.id}/working-schedule",
            headers=mh,
            json={"working_schedule": {"enabled": False}},
        ).status_code == 404

    def test_run_logs_and_conflicts_respect_project_roles(self, client, world):
        t = world["task"]
        from models import AgentConflict, AgentRun, ConflictSeverity, ConflictStatus, ConflictType
        run = AgentRun(
            agent_id=world["member_ws_agent"].id,
            task_id=t.id,
            state="queued",
        )
        conflict = AgentConflict(
            owner_id=world["owner"].id,
            conflict_type=ConflictType.ASSIGNMENT_STALE,
            severity=ConflictSeverity.WARNING,
            status=ConflictStatus.DETECTED,
            task_id=t.id,
            agent_ids=[world["ws_agent"].id],
            title="shared conflict",
        )
        db.session.add_all([run, conflict])
        db.session.commit()

        # 运行日志：成员可读可写，只读成员只读，外部用户不可见
        assert client.get(
            f"{BASE}/agents/runs/{run.id}/logs", headers=world["member_headers"]
        ).status_code == 200
        assert client.get(
            f"{BASE}/agents/runs/{run.id}/logs", headers=world["viewer_headers"]
        ).status_code == 200
        assert client.get(
            f"{BASE}/agents/runs/{run.id}/logs", headers=world["outsider_headers"]
        ).status_code == 403
        assert client.post(
            f"{BASE}/agents/runs/{run.id}/logs",
            headers=world["member_headers"],
            json={"entries": [{"level": "info", "message": "member log"}]},
        ).status_code == 201
        assert client.post(
            f"{BASE}/agents/runs/{run.id}/logs",
            headers=world["viewer_headers"],
            json={"entries": [{"level": "info", "message": "viewer log"}]},
        ).status_code == 403

        # 冲突：共享项目成员可见；只读成员不能确认；外部用户不可见
        assert client.get(
            f"{BASE}/agents/conflicts/{conflict.id}", headers=world["member_headers"]
        ).status_code == 200
        assert client.get(
            f"{BASE}/agents/conflicts/{conflict.id}", headers=world["viewer_headers"]
        ).status_code == 200
        assert client.get(
            f"{BASE}/agents/conflicts/{conflict.id}", headers=world["outsider_headers"]
        ).status_code == 404
        assert client.post(
            f"{BASE}/agents/conflicts/{conflict.id}/acknowledge",
            headers=world["viewer_headers"],
        ).status_code == 404
        assert client.post(
            f"{BASE}/agents/conflicts/{conflict.id}/acknowledge",
            headers=world["member_headers"],
        ).status_code == 200
        listed = client.get(
            f"{BASE}/agents/conflicts", headers=world["member_headers"]
        ).get_json()["data"]["items"]
        assert any(item["id"] == conflict.id for item in listed)
        outsider_listed = client.get(
            f"{BASE}/agents/conflicts", headers=world["outsider_headers"]
        ).get_json()["data"]["items"]
        assert all(item["id"] != conflict.id for item in outsider_listed)

    def test_protocol_and_cross_project_permissions(self, client, world):
        p = world["project"]
        owner_headers = world["owner_headers"]
        member_headers = world["member_headers"]
        viewer_headers = world["viewer_headers"]
        outsider_headers = world["outsider_headers"]

        created = client.post(
            f"{BASE}/agents/protocols",
            headers=member_headers,
            json={
                "protocol_type": "proposal",
                "title": "shared proposal",
                "initiator_agent_id": world["member_ws_agent"].id,
                "project_id": p.id,
            },
        )
        assert created.status_code == 201, created.get_json()
        protocol_id = created.get_json()["data"]["id"]

        assert client.get(
            f"{BASE}/agents/protocols/{protocol_id}", headers=viewer_headers
        ).status_code == 200
        assert client.get(
            f"{BASE}/agents/protocols/{protocol_id}", headers=outsider_headers
        ).status_code == 404

        # 只读成员不能以 Agent 身份响应协议
        resp_viewer = client.post(
            f"{BASE}/agents/protocols/{protocol_id}/respond",
            headers=viewer_headers,
            json={"agent_id": world["viewer_agent"].id, "message_type": "comment",
                  "content": "viewer comment"},
        )
        assert resp_viewer.status_code == 400

        resp_member = client.post(
            f"{BASE}/agents/protocols/{protocol_id}/respond",
            headers=member_headers,
            json={"agent_id": world["member_ws_agent"].id, "message_type": "comment",
                  "content": "member comment"},
        )
        assert resp_member.status_code == 201, resp_member.get_json()

        # 跨项目授权只允许目标项目 ADMIN/OWNER
        resp = client.post(
            f"{BASE}/agents/cross-project/authorize",
            headers=member_headers,
            json={"agent_id": world["member_agent"].id, "project_id": p.id},
        )
        assert resp.status_code == 400
        resp = client.post(
            f"{BASE}/agents/cross-project/authorize",
            headers=owner_headers,
            json={"agent_id": world["ws_agent"].id, "project_id": p.id},
        )
        assert resp.status_code == 200, resp.get_json()

        # 外部用户看不到项目内 Agent 的跨项目列表
        assert client.get(
            f"{BASE}/agents/{world['ws_agent'].id}/cross-project",
            headers=member_headers,
        ).status_code == 200
        assert client.get(
            f"{BASE}/agents/{world['ws_agent'].id}/cross-project",
            headers=outsider_headers,
        ).status_code == 404


class TestAnalyticsAndPlacementSharedScope:
    """第三批：任务统计 / 能力分析 / 工作流分析 / 放置候选 / 审计日志按共享项目开放。"""

    def test_task_stats_and_completion_scope(self, client, world):
        p = world["project"]
        mh = world["member_headers"]
        oh = world["outsider_headers"]

        stats = client.get(f"{BASE}/tasks/stats", headers=mh)
        assert stats.status_code == 200, stats.get_json()
        assert stats.get_json()["data"]["total"] >= 2
        assert client.get(f"{BASE}/tasks/stats", headers=oh).get_json()["data"]["total"] == 0

        by_project = client.get(f"{BASE}/tasks/completion-by-project", headers=mh)
        assert by_project.status_code == 200
        data = by_project.get_json()["data"]
        assert isinstance(data.get("series"), list)

        for path in (
            "/tasks/completion-by-assignee",
            "/tasks/completion-by-priority",
            "/tasks/completion-rate-by-project",
            "/tasks/completion-forecast",
            "/tasks/overdue-trend",
            "/tasks/overdue-by-assignee",
            "/tasks/priority-trend",
            "/tasks/dependency-chain",
            "/tasks/rework-analysis",
        ):
            resp = client.get(f"{BASE}{path}", headers=mh)
            assert resp.status_code == 200, (path, resp.get_json())

    def test_capability_and_workflow_analytics_shared_scope(self, client, world):
        mh = world["member_headers"]
        for path in (
            "/agents/capability-gap-analysis",
            "/agents/skill-matching",
            "/agents/specialization-evolution",
            "/agents/capability-supply-demand",
            "/agents/workflows/run-trend",
            "/agents/workflows/success-rate-by-workflow",
            "/agents/workflows/similarity-matrix",
            "/agents/workflows/step-duration-histogram",
            "/agents/workflows/step-bottleneck-timeline",
            "/agents/workflows/structural-complexity",
        ):
            resp = client.get(f"{BASE}{path}", headers=mh)
            assert resp.status_code == 200, (path, resp.get_json())

    def test_placement_candidates_include_shared_project_agents(self, client, world):
        t = world["task"]
        resp = client.get(f"{BASE}/tasks/{t.id}/placement", headers=world["member_headers"])
        assert resp.status_code == 200, resp.get_json()
        ids = {c["agent_id"] for c in resp.get_json()["data"]["candidates"]}
        assert world["ws_agent"].id in ids
        assert client.get(
            f"{BASE}/tasks/{t.id}/placement", headers=world["outsider_headers"]
        ).status_code == 403
