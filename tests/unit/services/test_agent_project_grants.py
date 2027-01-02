"""agent_project_grants 关系表：读写、双读兼容（表优先、JSON 列回退）与幂等迁移。

对应设计文档 docs/design/2027-01-02-role-model-redesign.md 的跨项目授权关系化章节。
"""

import importlib.util
import json
import pathlib

import pytest
from sqlalchemy import text

from models import AgentProjectGrant, db
from services import agent_project_grants as grants
from services.agent_project_grants import (
    SOURCE_MANUAL,
    SOURCE_MIGRATION,
    add_project_grant,
    agent_has_grants,
    effective_agent_project_ids,
    list_granted_project_ids,
    remove_project_grant,
    set_agent_project_grants,
)
from services.project_access import _agent_allowed_project_ids, agent_project_access

MIGRATION_PATH = (
    pathlib.Path(__file__).resolve().parents[3]
    / 'migrations' / 'add_agent_project_grants.py'
)


def _load_migration_module():
    spec = importlib.util.spec_from_file_location(
        'add_agent_project_grants_migration', MIGRATION_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _new_agent(agent_factory, **kwargs):
    return agent_factory(**kwargs)


@pytest.fixture(autouse=True)
def _clean_grant_rows():
    """根 conftest 的 app 是 session 级、表不随用例重建：每个用例前清空授权关系，避免串味。"""
    db.session.query(AgentProjectGrant).delete()
    db.session.commit()
    yield
    db.session.query(AgentProjectGrant).delete()
    db.session.commit()


class TestGrantWrites:
    """写端：整体替换 / 单条增删都只落关系表。"""

    def test_set_grants_lists_granted_project_ids(self, agent_factory, project_factory, user_factory):
        user = user_factory()
        agent = _new_agent(agent_factory)
        projects = [project_factory(owner_id=user.id) for _ in range(2)]

        set_agent_project_grants(agent, [p.id for p in projects], granted_by_user_id=user.id)

        assert list_granted_project_ids(agent.id) == {p.id for p in projects}
        assert agent_has_grants(agent.id) is True
        rows = AgentProjectGrant.query.filter_by(agent_id=agent.id).all()
        assert {row.source for row in rows} == {SOURCE_MANUAL}
        assert {row.granted_by_user_id for row in rows} == {user.id}
        # 写端不回填 JSON 列：关系表才是唯一真相。
        assert agent.allowed_project_ids is None

    def test_set_grants_replaces_previous_set(self, agent_factory, project_factory, user_factory):
        user = user_factory()
        agent = _new_agent(agent_factory)
        p1, p2 = project_factory(owner_id=user.id), project_factory(owner_id=user.id)

        set_agent_project_grants(agent, [p1.id], granted_by_user_id=user.id)
        set_agent_project_grants(agent, [p2.id], granted_by_user_id=user.id)

        assert list_granted_project_ids(agent.id) == {p2.id}

    def test_add_and_remove_are_idempotent(self, agent_factory, project_factory, user_factory):
        user = user_factory()
        agent = _new_agent(agent_factory)
        project = project_factory(owner_id=user.id)

        assert add_project_grant(agent, project, granted_by_user_id=user.id) is True
        assert add_project_grant(agent, project, granted_by_user_id=user.id) is False
        assert list_granted_project_ids(agent.id) == {project.id}

        assert remove_project_grant(agent, project) is True
        assert remove_project_grant(agent, project) is False
        assert list_granted_project_ids(agent.id) == set()

    def test_grant_survives_reload(self, agent_factory, project_factory, user_factory, db_session):
        user = user_factory()
        agent = _new_agent(agent_factory)
        project = project_factory(owner_id=user.id)
        add_project_grant(agent, project, granted_by_user_id=user.id)
        db_session.commit()

        db_session.expire_all()
        assert list_granted_project_ids(agent.id) == {project.id}


class TestEffectiveRead:
    """读端：先表后列的双读顺序，以及空集合的「整个组织可见」语义。"""

    def test_grant_table_wins_over_legacy_json(self, agent_factory, project_factory, user_factory):
        user = user_factory()
        agent = _new_agent(agent_factory)
        legacy_project = project_factory(owner_id=user.id)
        granted_project = project_factory(owner_id=user.id)

        agent.allowed_project_ids = [legacy_project.id]
        db.session.flush()
        add_project_grant(agent, granted_project, granted_by_user_id=user.id)

        assert effective_agent_project_ids(agent) == {granted_project.id}
        assert _agent_allowed_project_ids(agent) == {granted_project.id}

    def test_falls_back_to_legacy_json_when_table_empty(self, agent_factory, project_factory, user_factory):
        user = user_factory()
        agent = _new_agent(agent_factory)
        project = project_factory(owner_id=user.id)
        agent.allowed_project_ids = [str(project.id)]  # 存量脏数据可能是字符串
        db.session.flush()

        assert agent_has_grants(agent.id) is False
        assert effective_agent_project_ids(agent) == {project.id}
        assert _agent_allowed_project_ids(agent) == {project.id}

    def test_empty_sources_mean_no_project_restriction(self, agent_factory):
        agent = _new_agent(agent_factory)
        assert effective_agent_project_ids(agent) == set()
        assert _agent_allowed_project_ids(agent) is not None
        assert effective_agent_project_ids(None) == set()

    def test_access_denied_when_granted_set_excludes_project(self, agent_factory, project_factory, organization_factory, user_factory):
        org = organization_factory()
        agent = _new_agent(agent_factory, workspace_id=org.id)
        allowed = project_factory(owner_id=org.owner_id, organization_id=org.id)
        other = project_factory(owner_id=org.owner_id, organization_id=org.id)
        add_project_grant(agent, allowed)

        assert agent_project_access(agent, allowed) == 'workspace'
        assert agent_project_access(agent, other) is None

    def test_empty_grant_set_grants_whole_organization(self, agent_factory, project_factory, organization_factory):
        org = organization_factory()
        agent = _new_agent(agent_factory, workspace_id=org.id)
        project = project_factory(owner_id=org.owner_id, organization_id=org.id)

        assert agent_project_access(agent, project) == 'workspace'


class TestGrantMigration:
    """迁移脚本：建表 + 存量 JSON 回填，且重复执行幂等。"""

    def _reset_grants_table(self):
        db.session.execute(text('DROP TABLE agent_project_grants'))
        db.session.commit()
        grants._TABLE_READY_CACHE.clear()

    @pytest.fixture(autouse=True)
    def _restore_grants_table(self):
        """本类会把表删掉做迁移验证；用完必须按 ORM 定义重建，避免污染同会话其它用例。"""
        yield
        AgentProjectGrant.__table__.create(bind=db.engine, checkfirst=True)
        grants._TABLE_READY_CACHE.clear()

    def test_upgrade_creates_table_and_backfills_legacy_json(
        self, agent_factory, project_factory, user_factory
    ):
        user = user_factory()
        agent = _new_agent(agent_factory)
        p1, p2 = project_factory(owner_id=user.id), project_factory(owner_id=user.id)
        agent.allowed_project_ids = [p1.id, p2.id, 999999]
        db.session.flush()
        db.session.commit()

        self._reset_grants_table()
        module = _load_migration_module()

        with db.engine.begin() as connection:
            module.upgrade(connection)
        grants._TABLE_READY_CACHE.clear()

        rows = AgentProjectGrant.query.filter_by(agent_id=agent.id).all()
        assert {row.project_id for row in rows} == {p1.id, p2.id}
        assert {row.source for row in rows} == {SOURCE_MIGRATION}
        assert effective_agent_project_ids(agent) == {p1.id, p2.id}

    def test_upgrade_is_idempotent(self, agent_factory, project_factory, user_factory, capsys):
        user = user_factory()
        agent = _new_agent(agent_factory)
        project = project_factory(owner_id=user.id)
        agent.allowed_project_ids = [project.id]
        db.session.flush()
        db.session.commit()

        self._reset_grants_table()
        module = _load_migration_module()

        with db.engine.begin() as connection:
            module.upgrade(connection)
        first_rows = AgentProjectGrant.query.count()

        with db.engine.begin() as connection:
            module.upgrade(connection)  # 第二次：表已存在 + 无新增

        grants._TABLE_READY_CACHE.clear()
        assert AgentProjectGrant.query.count() == first_rows == 1
        output = capsys.readouterr().out
        assert '已存在，跳过建表' in output
        assert '回填 0 条授权' in output

    def test_parse_legacy_ids_tolerates_strings_and_junk(self):
        module = _load_migration_module()
        raw = json.dumps([1, '2', None, 'abc', 3.0])
        assert module._parse_legacy_ids(raw) == [1, 2, 3]
        assert module._parse_legacy_ids(None) == []
        assert module._parse_legacy_ids('') == []
        assert module._parse_legacy_ids('not-json') == []
        assert module._parse_legacy_ids(7) == [7]
