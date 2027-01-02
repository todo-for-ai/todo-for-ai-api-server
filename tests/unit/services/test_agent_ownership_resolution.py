"""Agent 归属解析单元测试：effective owner 单一入口。

背景：``Agent`` 同时带 ``workspace_id`` / ``creator_user_id`` / ``owner_id`` 三个归属
字段，且 ``owner_id or creator_user_id`` 的回退表达式曾在 5 处各写一遍。现统一由
``Agent.effective_owner_user_id()`` 解析，services 层通过 ``_agent_owner_user_id``
复用同一语义。设计见 docs/design/2027-01-02-role-model-redesign.md 第一节。
"""

from services.project_access import _agent_owner_user_id


def test_owner_wins_when_both_present(agent_factory, user_factory):
    owner = user_factory()
    creator = user_factory()
    agent = agent_factory(owner_id=owner.id, creator_user_id=creator.id)

    assert agent.effective_owner_user_id() == owner.id
    assert _agent_owner_user_id(agent) == owner.id


def test_falls_back_to_creator_when_owner_missing(agent_factory, user_factory):
    creator = user_factory()
    agent = agent_factory(owner_id=None, creator_user_id=creator.id)

    assert agent.effective_owner_user_id() == creator.id
    assert _agent_owner_user_id(agent) == creator.id


def test_returns_none_when_both_missing(agent_factory):
    # 协作侧创建的 Agent 两个归属字段都允许为空
    agent = agent_factory(owner_id=None, creator_user_id=None)

    assert agent.effective_owner_user_id() is None
    assert _agent_owner_user_id(agent) is None
