"""代码平面闭环：commit 后自动开 PR（L0 审批 / L1 直接开 / L2 自动合并）。

覆盖：
- 发布信息缺失 / 未 push / 未绑仓库 → 不触达 GitHub；
- L0 → 入 interaction 审批队列，PR 不创建；
- L1 → 直接开 PR 并以证据存证；
- L2 → 开 PR 后走自动合并；
- 已记录 PR / 分支等于 base → 跳过；
- pull 下发工作分支与仓库凭据（daemon 推分支、平台开 PR 的契约）。
"""

from unittest.mock import patch

import pytest

BASE_URL = "/todo-for-ai/api/v1"


@pytest.fixture(autouse=True)
def _cleanup(db_session):
    from models import ProjectRepoBinding, TaskEvidenceRecord, AgentTaskEvent

    def _purge():
        db_session.rollback()
        db_session.query(TaskEvidenceRecord).delete(synchronize_session=False)
        db_session.query(AgentTaskEvent).delete(synchronize_session=False)
        db_session.query(ProjectRepoBinding).delete(synchronize_session=False)
        db_session.commit()

    _purge()
    yield
    _purge()


@pytest.fixture
def world(db_session, user_factory, organization_factory, project_factory):
    user = user_factory()
    org = organization_factory(owner_id=user.id)
    project = project_factory(owner_id=user.id, organization_id=org.id)
    return {"user": user, "org": org, "project": project}


def _bind(world, level):
    from models import ProjectRepoBinding, db

    binding = ProjectRepoBinding(
        project_id=world["project"].id,
        repo_owner="acme",
        repo_name="widget",
        default_branch="main",
        autonomy_level=level,
    )
    db.session.add(binding)
    db.session.commit()
    return binding


def _task(world, title="code task"):
    from models import Task, TaskStatus, db

    task = Task(
        title=title, content="do things", project_id=world["project"].id,
        creator_id=world["user"].id, owner_id=world["user"].id,
        status=TaskStatus.IN_PROGRESS, is_ai_task=True,
    )
    db.session.add(task)
    db.session.commit()
    return task


def _agent(world):
    from models import Agent, AgentStatus, db

    agent = Agent(
        name=f"agent-{world['project'].id}", workspace_id=world["org"].id,
        status=AgentStatus.ACTIVE,
    )
    db.session.add(agent)
    db.session.commit()
    return agent


def _result(branch="todo4ai/task-9", pushed=True):
    return {"metadata": {"code_publish": {
        "pushed": pushed, "branch": branch, "commit": "abc123", "changed_files": 3,
    }}}


def _pr(number=11, merged=False):
    return {
        "number": number, "state": "open", "merged": merged,
        "title": "auto", "html_url": f"https://github.com/acme/widget/pull/{number}",
        "head": {"ref": "todo4ai/task-9"}, "base": {"ref": "main"},
    }


class TestAutoPrOnCommit:
    def test_no_publish_info_is_noop(self, world, db_session):
        from api.project_repo.auto_pr import maybe_open_pr_after_commit

        _bind(world, 1)
        task = _task(world)
        agent = _agent(world)
        assert maybe_open_pr_after_commit(task, agent, None) is None
        assert maybe_open_pr_after_commit(task, agent, {}) is None
        assert maybe_open_pr_after_commit(task, agent, _result(pushed=False)) is None

    def test_no_binding_is_reported(self, world, db_session):
        from api.project_repo.auto_pr import maybe_open_pr_after_commit

        task = _task(world)
        agent = _agent(world)
        out = maybe_open_pr_after_commit(task, agent, _result())
        assert out == {"opened": False, "reason": "NO_REPO_BOUND", "branch": "todo4ai/task-9"}

    def test_l0_queues_approval_without_calling_github(self, world, db_session):
        from api.project_repo.auto_pr import maybe_open_pr_after_commit
        from models import AgentTaskEvent

        _bind(world, 0)
        task = _task(world)
        agent = _agent(world)

        with patch("api.project_repo._shared.GitHubClient") as gh:
            out = maybe_open_pr_after_commit(task, agent, _result())
            gh.assert_not_called()

        assert out["opened"] is False
        assert out["reason"] == "approval_required"
        events = AgentTaskEvent.query.filter_by(task_id=task.id, event_type="interaction_request").all()
        assert len(events) == 1
        assert events[0].payload["interaction_type"] == "pr_create"
        assert events[0].payload["metadata"]["head_branch"] == "todo4ai/task-9"

    def test_l1_opens_pr_and_records_evidence(self, world, db_session):
        from api.project_repo.auto_pr import maybe_open_pr_after_commit
        from models import TaskEvidenceRecord

        _bind(world, 1)
        task = _task(world)
        agent = _agent(world)

        with patch("api.project_repo.auto_pr.resolve_token", return_value="ghs_x"), \
             patch("api.project_repo._shared.GitHubClient") as gh:
            gh.return_value.create_pull_request.return_value = _pr()
            out = maybe_open_pr_after_commit(task, agent, _result())

        assert out["opened"] is True
        assert out["pr_number"] == 11
        gh.return_value.create_pull_request.assert_called_once()
        args, kwargs = gh.return_value.create_pull_request.call_args
        assert args[2] == "todo4ai/task-9"      # head
        assert args[3] == "main"                 # base
        evidence = TaskEvidenceRecord.query.filter_by(task_id=task.id, evidence_type="pr").all()
        assert len(evidence) == 1
        assert evidence[0].detail["pr_number"] == 11
        assert evidence[0].created_by == f"agent:{agent.id}"

    def test_l2_merge_not_attempted_when_evidence_missing(self, world, db_session):
        from api.project_repo.auto_pr import maybe_open_pr_after_commit

        _bind(world, 2)
        task = _task(world)
        agent = _agent(world)

        with patch("api.project_repo.auto_pr.resolve_token", return_value="ghs_x"), \
             patch("api.project_repo._shared.GitHubClient") as gh, \
             patch("api.project_repo._shared._execute_merge") as merge:
            gh.return_value.create_pull_request.return_value = _pr()
            out = maybe_open_pr_after_commit(task, agent, _result())
            merge.assert_not_called()

        assert out["opened"] is True
        assert out["auto_merge"]["merged"] is False
        assert out["auto_merge"]["reason"] == "evidence_not_all_passed"

    def test_skips_when_pr_already_recorded(self, world, db_session):
        from api.project_repo.auto_pr import maybe_open_pr_after_commit
        from models import TaskEvidenceRecord, db

        _bind(world, 1)
        task = _task(world)
        agent = _agent(world)
        db.session.add(TaskEvidenceRecord(
            task_id=task.id, evidence_type="pr", status="unknown",
            detail={"pr_number": 5}, created_by="system",
        ))
        db.session.commit()

        with patch("api.project_repo._shared.GitHubClient") as gh:
            out = maybe_open_pr_after_commit(task, agent, _result())
            gh.assert_not_called()
        assert out["reason"] == "PR_ALREADY_RECORDED"

    def test_head_equals_base_is_rejected(self, world, db_session):
        from api.project_repo.auto_pr import maybe_open_pr_after_commit

        _bind(world, 1)
        task = _task(world)
        agent = _agent(world)
        out = maybe_open_pr_after_commit(task, agent, _result(branch="main"))
        assert out["reason"] == "HEAD_EQUALS_BASE"


class TestPullRepoDispatch:
    def test_pull_item_carries_branch_and_credential(self, db_session, world):
        """绑仓库 + 任务声明 repo 时，pull item 带工作分支与 lease_env 凭据。"""
        import json
        from models import Task, TaskStatus, db
        from api.agent_runtime_pull import _build_pull_item

        binding = _bind(world, 1)
        task = Task(
            title="repo task", content=json.dumps({"repo": {"url": "https://github.com/acme/widget.git"}}),
            project_id=world["project"].id, creator_id=world["user"].id,
            owner_id=world["user"].id, status=TaskStatus.TODO, is_ai_task=True,
        )
        db.session.add(task)
        db.session.commit()

        from datetime import datetime, timedelta
        with patch("services.github_client.resolve_token", return_value="ghs_secret"):
            item = _build_pull_item(task, "att_x", "lea_x", datetime.utcnow() + timedelta(minutes=10))

        payload = item["payload"]
        assert payload["repo"]["work_branch"] == f"todo4ai/task-{task.id}"
        assert payload["repo"]["ref"] == "main"
        assert payload["repo"]["credential_env"] == "TODO4AI_REPO_TOKEN"
        assert payload["lease_env"] == {"TODO4AI_REPO_TOKEN": "ghs_secret"}

    def test_pull_item_untouched_without_binding(self, db_session, world):
        import json
        from models import Task, TaskStatus, db
        from api.agent_runtime_pull import _build_pull_item
        from datetime import datetime, timedelta

        task = Task(
            title="repo task", content=json.dumps({"repo": {"url": "https://github.com/acme/widget.git"}}),
            project_id=world["project"].id, creator_id=world["user"].id,
            owner_id=world["user"].id, status=TaskStatus.TODO, is_ai_task=True,
        )
        db.session.add(task)
        db.session.commit()

        item = _build_pull_item(task, "att_x", "lea_x", datetime.utcnow() + timedelta(minutes=10))
        assert "lease_env" not in item["payload"]
        assert "work_branch" not in item["payload"]["repo"]
