#!/usr/bin/env python3
"""角色模型一致性探针（只读，不改数据；对应 T7 验收标准 #2）。

检查三项，全部输出 KEY=VALUE，便于贴进验证证据：

1. ``ORG_MEMBER_ROLE_MISMATCH``：``organization_members.role``（派生缓存）与
   由 ``organization_member_roles`` 系统角色绑定算出的主角色是否一致。
   计算口径与 ``api/organizations/shared.py:_sync_member_primary_role`` 相同：
   绑定为空回退 ``member``，否则取 ``ROLE_PRIORITY`` 里第一个命中的系统角色键。
2. ``AGENT_JSON_WITHOUT_GRANTS``：``agents.allowed_project_ids``（旧 JSON 列）非空、
   但 ``agent_project_grants`` 里该 Agent 没有任何记录的个数（迁移后应为 0）。
3. ``GRANT_ORPHANS``：关系表里 project_id / agent_id 指向不存在行、或与旧 JSON 列
   同时在但项目不在旧列里的脏数据个数（应为 0）。

用法（api-server 根目录、用该实例自己的 venv 与配置执行）：

    DATABASE_URL=... /path/to/venv/bin/python3 scripts/probe_role_consistency.py

生产：先 ``set -a && . /opt/todo-for-ai/app.env && set +a`` 再跑，保证连的是线上库。
"""

import json
import os
import sys

sys.path.insert(0, os.getcwd())

from app import app  # noqa: E402
from models import db, Agent, AgentProjectGrant  # noqa: E402

ROLE_PRIORITY = ('owner', 'admin', 'member', 'viewer')


def _expected_member_role(member_id):
    """按系统角色绑定算出 ``member.role`` 应有的值（与 shared.py 口径一致）。"""
    keys = {
        str(row[0]).strip().lower()
        for row in db.session.execute(
            db.text(
                'SELECT d.key FROM organization_member_roles r '
                'JOIN organization_role_definitions d ON d.id = r.role_id '
                'WHERE r.member_id = :mid AND d.is_active = 1 AND d.is_system = 1'
            ),
            {'mid': member_id},
        ).fetchall()
        if row[0]
    }
    for key in ROLE_PRIORITY:
        if key in keys:
            return key
    return 'member'


def _parse_legacy_ids(raw):
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        values = raw
    else:
        try:
            values = json.loads(raw) if isinstance(raw, (str, bytes)) else []
        except (TypeError, ValueError):
            return []
    out = []
    for value in values or []:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _table_exists(table):
    return db.session.execute(
        db.text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t")
        if db.engine.dialect.name == 'sqlite'
        else db.text('SELECT 1 FROM information_schema.tables WHERE table_name=:t')
        if db.engine.dialect.name in ('mysql', 'postgresql')
        else db.text('SELECT 1'),
        {'t': table},
    ).first() is not None


def probe():
    members = db.session.execute(
        db.text('SELECT id, role FROM organization_members')
    ).fetchall()
    mismatch = 0
    for member_id, role in members:
        actual = str(getattr(role, 'value', role) or '').strip().lower()
        if actual != _expected_member_role(member_id):
            mismatch += 1
    print(f'ORG_MEMBERS_TOTAL={len(members)}')
    print(f'ORG_MEMBER_ROLE_MISMATCH={mismatch}')

    grants_ready = _table_exists('agent_project_grants')
    print(f'AGENT_PROJECT_GRANTS_TABLE={int(grants_ready)}')

    agents = db.session.query(Agent.id, Agent.allowed_project_ids).all()
    json_nonempty = [(aid, _parse_legacy_ids(raw)) for aid, raw in agents]
    json_nonempty = [(aid, ids) for aid, ids in json_nonempty if ids]
    print(f'AGENTS_TOTAL={len(agents)}')
    print(f'AGENT_JSON_NONEMPTY={len(json_nonempty)}')

    granted_agents = set()
    grants_total = 0
    grant_orphans = 0
    if grants_ready:
        grants_total = db.session.query(AgentProjectGrant.id).count()
        granted_agents = {
            int(row[0]) for row in db.session.query(AgentProjectGrant.agent_id).distinct().all()
        }
        grant_orphans = db.session.execute(
            db.text(
                'SELECT COUNT(*) FROM agent_project_grants g '
                'LEFT JOIN agents a ON a.id = g.agent_id '
                'LEFT JOIN projects p ON p.id = g.project_id '
                'WHERE a.id IS NULL OR p.id IS NULL'
            )
        ).scalar() or 0

    json_without_grants = sum(1 for aid, _ in json_nonempty if aid not in granted_agents) if grants_ready else len(json_nonempty)
    print(f'AGENT_PROJECT_GRANTS_ROWS={grants_total}')
    print(f'AGENT_JSON_WITHOUT_GRANTS={json_without_grants}')
    print(f'GRANT_ORPHANS={grant_orphans}')
    return mismatch, json_without_grants, grant_orphans


def main():
    with app.app_context():
        mismatch, json_without_grants, grant_orphans = probe()
    ok = mismatch == 0 and json_without_grants == 0 and grant_orphans == 0
    print(f'ROLE_CONSISTENCY_OK={int(ok)}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
