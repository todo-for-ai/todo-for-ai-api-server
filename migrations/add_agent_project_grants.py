"""Migration: add_agent_project_grants
Description: 新增 ``agent_project_grants`` 关系表，并把 ``agents.allowed_project_ids``
             （JSON 列）里的存量授权搬进表（source='migration'）。旧列不删除，
             只作只读兼容（读取端双读见 services/agent_project_grants.py）。
             脚本幂等：重复执行只打印跳过计数，不重复建表/重复插入。
Created: 2027-01-02

执行：python migrations/add_agent_project_grants.py
"""

import json
import os
import sys
from datetime import datetime

sys.path.append(os.path.dirname(os.path.abspath(__file__)) + "/..")

from models import db  # noqa: E402

TABLE = 'agent_project_grants'
SOURCE_MIGRATION = 'migration'


def _table_exists(connection, table_name):
    """表是否存在（MySQL / PostgreSQL / SQLite 三方言兼容）。"""
    dialect = connection.dialect.name
    if dialect == 'mysql':
        return connection.execute(
            db.text("SHOW TABLES LIKE :table_name"), {'table_name': table_name}
        ).first() is not None
    if dialect == 'postgresql':
        return connection.execute(
            db.text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = :table_name"
            ),
            {'table_name': table_name},
        ).first() is not None
    return connection.execute(
        db.text("SELECT name FROM sqlite_master WHERE type='table' AND name = :table_name"),
        {'table_name': table_name},
    ).first() is not None


def _create_table(connection):
    dialect = connection.dialect.name
    if dialect == 'mysql':
        connection.execute(db.text("""
            CREATE TABLE agent_project_grants (
                id INTEGER NOT NULL AUTO_INCREMENT,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                created_by VARCHAR(100),
                agent_id INTEGER NOT NULL,
                project_id INTEGER NOT NULL,
                granted_by_user_id INTEGER,
                source VARCHAR(16) NOT NULL DEFAULT 'manual',
                PRIMARY KEY (id),
                UNIQUE INDEX uq_agent_project_grant_agent_project (agent_id, project_id),
                INDEX ix_agent_project_grants_agent_id (agent_id),
                INDEX ix_agent_project_grants_project_id (project_id),
                INDEX ix_agent_project_grants_granted_by_user_id (granted_by_user_id),
                FOREIGN KEY(agent_id) REFERENCES agents (id),
                FOREIGN KEY(project_id) REFERENCES projects (id),
                FOREIGN KEY(granted_by_user_id) REFERENCES users (id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))
        return
    if dialect == 'postgresql':
        connection.execute(db.text("""
            CREATE TABLE agent_project_grants (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                created_by VARCHAR(100),
                agent_id INTEGER NOT NULL REFERENCES agents(id),
                project_id INTEGER NOT NULL REFERENCES projects(id),
                granted_by_user_id INTEGER REFERENCES users(id),
                source VARCHAR(16) NOT NULL DEFAULT 'manual',
                CONSTRAINT uq_agent_project_grant_agent_project UNIQUE (agent_id, project_id)
            )
        """))
        connection.execute(db.text(
            'CREATE INDEX ix_agent_project_grants_agent_id ON agent_project_grants(agent_id)'))
        connection.execute(db.text(
            'CREATE INDEX ix_agent_project_grants_project_id ON agent_project_grants(project_id)'))
        connection.execute(db.text(
            'CREATE INDEX ix_agent_project_grants_granted_by_user_id '
            'ON agent_project_grants(granted_by_user_id)'))
        return
    connection.execute(db.text("""
        CREATE TABLE agent_project_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100),
            agent_id INTEGER NOT NULL REFERENCES agents(id),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            granted_by_user_id INTEGER REFERENCES users(id),
            source VARCHAR(16) NOT NULL DEFAULT 'manual'
        )
    """))
    connection.execute(db.text(
        'CREATE UNIQUE INDEX uq_agent_project_grant_agent_project '
        'ON agent_project_grants(agent_id, project_id)'))
    connection.execute(db.text(
        'CREATE INDEX ix_agent_project_grants_agent_id ON agent_project_grants(agent_id)'))
    connection.execute(db.text(
        'CREATE INDEX ix_agent_project_grants_project_id ON agent_project_grants(project_id)'))


def _parse_legacy_ids(raw):
    """把 agents.allowed_project_ids 的原始值解析成 int 列表（容忍 str/None/脏值）。"""
    if raw is None:
        return []
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode('utf-8', 'ignore')
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, (list, tuple, set)):
        raw = [raw]
    result = []
    for value in raw:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            continue
    return result


def _backfill(connection):
    """把存量 JSON 授权搬进关系表；已存在 (agent_id, project_id) 的成对跳过。"""
    existing_pairs = {
        (int(row[0]), int(row[1]))
        for row in connection.execute(
            db.text(f'SELECT agent_id, project_id FROM {TABLE}')
        ).fetchall()
        if row[0] is not None and row[1] is not None
    }
    valid_project_ids = {
        int(row[0]) for row in connection.execute(
            db.text('SELECT id FROM projects')
        ).fetchall() if row[0] is not None
    }
    agents_with_grants = {agent_id for agent_id, _ in existing_pairs}

    rows = connection.execute(
        db.text('SELECT id, allowed_project_ids FROM agents')
    ).fetchall()

    now = datetime.utcnow()
    pending = []
    skipped_existing = 0
    skipped_has_grants = 0
    skipped_unknown_project = 0
    for row in rows:
        agent_id = int(row[0])
        project_ids = _parse_legacy_ids(row[1])
        if not project_ids:
            continue
        if agent_id in agents_with_grants:
            # 该 Agent 已有关系表记录：以表为准，不再用旧列回填（避免双写漂移）。
            skipped_has_grants += 1
            continue
        for project_id in sorted(set(project_ids)):
            if project_id in valid_project_ids:
                pair = (agent_id, project_id)
                if pair in existing_pairs:
                    skipped_existing += 1
                    continue
                existing_pairs.add(pair)
                pending.append({
                    'created_at': now,
                    'updated_at': now,
                    'created_by': 'migration',
                    'agent_id': agent_id,
                    'project_id': project_id,
                    'granted_by_user_id': None,
                    'source': SOURCE_MIGRATION,
                })
            else:
                skipped_unknown_project += 1

    if pending:
        connection.execute(
            db.text(
                f'INSERT INTO {TABLE} (created_at, updated_at, created_by, agent_id, '
                'project_id, granted_by_user_id, source) VALUES (:created_at, '
                ':updated_at, :created_by, :agent_id, :project_id, '
                ':granted_by_user_id, :source)'
            ),
            pending,
        )
    print(
        f'✅ 回填 {len(pending)} 条授权；跳过：已存在 {skipped_existing} 条 / '
        f'该 Agent 已有关系表记录 {skipped_has_grants} 个 / 项目不存在 {skipped_unknown_project} 条'
    )
    return len(pending)


def upgrade(connection):
    if _table_exists(connection, TABLE):
        print(f'⏭️  {TABLE} 已存在，跳过建表')
    else:
        print(f'➕ 创建 {TABLE} 表 ...')
        _create_table(connection)
        print(f'✅ {TABLE} 表创建完成')
    _backfill(connection)


def downgrade(connection):
    if not _table_exists(connection, TABLE):
        print(f'⏭️  {TABLE} 不存在，跳过')
        return
    connection.execute(db.text(f'DROP TABLE {TABLE}'))
    print(f'🗑️  已删除 {TABLE} 表（agents.allowed_project_ids 旧列保留，数据不丢失）')


def migrate():
    """Run the migration（幂等，可重复执行）。"""
    try:
        print('Running migration: add_agent_project_grants...')
        with db.engine.connect() as connection:
            upgrade(connection)
            connection.commit()
        print('Migration completed successfully.')
        return True
    except Exception as e:  # noqa: BLE001 - 迁移脚本要打印失败原因并回滚
        print(f'Migration failed: {e}')
        db.session.rollback()
        return False


if __name__ == '__main__':
    from app import create_app

    app = create_app()
    with app.app_context():
        sys.exit(0 if migrate() else 1)
