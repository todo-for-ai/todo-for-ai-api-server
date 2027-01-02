"""Agent 跨项目授权的读写单一入口。

存储事实：``agent_project_grants`` 关系表（``models/agent_project_grant.py``）。
存量兼容：``Agent.allowed_project_ids``（JSON 列）**只读**，仅当关系表里该 Agent
没有任何记录时作为回退来源使用（双读，先表后列）。

约定：
- 读：``list_granted_project_ids()`` / ``effective_agent_project_ids()``；
- 写：``set_agent_project_grants()`` / ``add_project_grant()`` / ``remove_project_grant()``，
  只写关系表，绝不回写 JSON 列（避免出现两份会漂移的真相）。
"""

from typing import Iterable, Optional, Set

import sqlalchemy as sa

from models import AgentProjectGrant, Project, db

SOURCE_MANUAL = 'manual'
SOURCE_MIGRATION = 'migration'

# 关系表可用性缓存（key=绑定标识）。未跑迁移的库（例如老实例/尚未建表的历史库）
# 直接回退旧 JSON 列，避免读取端 500；每次拿到表名后都会重新探测一次，成本可忽略，
# 也避免测试里 drop/create 表后缓存不失效的问题。
_TABLE_READY_CACHE = {}


def _coerce_id(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _table_ready() -> bool:
    """``agent_project_grants`` 当前是否可读（在会话自身的连接上探测，避免另开连接丢未提交事务）。"""
    try:
        connection = db.session.connection()
    except Exception:  # pragma: no cover - 无 app/session 上下文
        return False
    key = id(connection.engine)
    try:
        ready = sa.inspect(connection).has_table(AgentProjectGrant.__tablename__)
    except Exception:  # pragma: no cover - 方言不支持 has_table
        ready = False
    _TABLE_READY_CACHE[key] = ready
    return ready


def _legacy_project_ids(agent) -> Set[int]:
    """从旧 JSON 列解析出的项目 id 集合（存量兼容路径）。"""
    raw = getattr(agent, 'allowed_project_ids', None) or []
    if not isinstance(raw, (list, tuple, set)):
        raw = [raw]
    result = set()
    for value in raw:
        project_id = _coerce_id(value)
        if project_id is not None:
            result.add(project_id)
    return result


def list_granted_project_ids(agent_id) -> Set[int]:
    """关系表里该 Agent 被显式授权的项目 id 集合（无记录/表未建返回空集合）。"""
    agent_id = _coerce_id(agent_id)
    if agent_id is None or not _table_ready():
        return set()
    rows = db.session.query(AgentProjectGrant.project_id).filter(
        AgentProjectGrant.agent_id == agent_id
    ).all()
    return {int(row[0]) for row in rows if row[0] is not None}


def agent_has_grants(agent_id) -> bool:
    """关系表中是否已有该 Agent 的授权记录（决定是否需要回退旧 JSON 列）。"""
    agent_id = _coerce_id(agent_id)
    if agent_id is None or not _table_ready():
        return False
    return db.session.query(AgentProjectGrant.id).filter(
        AgentProjectGrant.agent_id == agent_id
    ).first() is not None


def effective_agent_project_ids(agent) -> Set[int]:
    """Agent 生效的授权项目集合：先读关系表，表为空回退旧 JSON 列。

    ``agent`` 可以是 ORM 对象，也可以是只带 ``id`` / ``allowed_project_ids``
    属性的轻量对象（测试替身）；两者口径一致，避免出现第二份实现。
    空集合语义由调用方解释：历史语义里「空」代表「整个组织可见」。
    """
    if agent is None:
        return set()
    agent_id = _coerce_id(getattr(agent, 'id', None))
    if agent_id is not None:
        granted = list_granted_project_ids(agent_id)
        if granted:
            return granted
    return _legacy_project_ids(agent)


def set_agent_project_grants(agent, project_ids: Iterable, granted_by_user_id=None,
                             source: str = SOURCE_MANUAL) -> Set[int]:
    """把 Agent 的授权集合整体替换为 ``project_ids``（只写关系表）。

    语义上与历史 JSON 列一致：传空列表即「无项目限制」。返回最终生效的 id 集合。
    """
    if agent is None or _coerce_id(getattr(agent, 'id', None)) is None:
        return set()
    desired = {pid for pid in (_coerce_id(v) for v in (project_ids or [])) if pid is not None}

    existing = {
        row.project_id: row
        for row in AgentProjectGrant.query.filter_by(agent_id=agent.id).all()
    }
    for project_id, row in existing.items():
        if project_id not in desired:
            db.session.delete(row)
    for project_id in desired:
        if project_id in existing:
            continue
        db.session.add(AgentProjectGrant(
            agent_id=agent.id,
            project_id=project_id,
            granted_by_user_id=_coerce_id(granted_by_user_id),
            source=source,
        ))
    db.session.flush()
    return desired


def add_project_grant(agent, project, granted_by_user_id=None,
                      source: str = SOURCE_MANUAL) -> bool:
    """新增单条授权；已存在时返回 False（幂等）。"""
    agent_id = _coerce_id(getattr(agent, 'id', agent))
    project_id = _coerce_id(getattr(project, 'id', project))
    if agent_id is None or project_id is None:
        return False
    if AgentProjectGrant.query.filter_by(agent_id=agent_id,
                                         project_id=project_id).first():
        return False
    db.session.add(AgentProjectGrant(
        agent_id=agent_id,
        project_id=project_id,
        granted_by_user_id=_coerce_id(granted_by_user_id),
        source=source,
    ))
    db.session.flush()
    return True


def remove_project_grant(agent, project) -> bool:
    """撤销单条授权；不存在时返回 False（幂等）。"""
    agent_id = _coerce_id(getattr(agent, 'id', agent))
    project_id = _coerce_id(getattr(project, 'id', project))
    if agent_id is None or project_id is None:
        return False
    row = AgentProjectGrant.query.filter_by(agent_id=agent_id,
                                            project_id=project_id).first()
    if row is None:
        return False
    db.session.delete(row)
    db.session.flush()
    return True


def list_granted_projects(agent_id) -> list:
    """该 Agent 被授权、且项目仍存在的 Project 列表（按 id 升序）。"""
    ids = list_granted_project_ids(agent_id)
    if not ids:
        return []
    return Project.query.filter(Project.id.in_(list(ids))).order_by(Project.id.asc()).all()
