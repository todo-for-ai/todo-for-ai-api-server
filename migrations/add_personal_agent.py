"""
Migration: add_personal_agent
Description: Personal Agent 表 —— 每个用户的个人代理绑定
             (personal_agent_profiles) 与 Personal Agent 间的任务委托
             (personal_agent_delegations)。Agent 本体复用 agents 表。
Created: 2026-11-11
"""

import os  # noqa: E402
import sys  # noqa: E402

sys.path.append(os.path.dirname(os.path.abspath(__file__)) + "/..")

from models import db  # noqa: E402


def _table_exists(connection, table_name):
    dialect = connection.dialect.name
    if dialect == "mysql":
        row = connection.execute(
            db.text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = :t"
            ),
            {"t": table_name},
        ).first()
        return bool(row and row[0])
    row = connection.execute(
        db.text("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=:t"),
        {"t": table_name},
    ).first()
    return bool(row and row[0])


def _index_exists(connection, table_name, index_name):
    dialect = connection.dialect.name
    if dialect == "mysql":
        row = connection.execute(
            db.text(
                "SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = :t AND index_name = :i"
            ),
            {"t": table_name, "i": index_name},
        ).first()
        return bool(row and row[0])
    rows = connection.execute(
        db.text(f"PRAGMA index_list({table_name})")
    ).fetchall()
    return any(row[1] == index_name for row in rows)


def upgrade(connection):
    dialect = connection.dialect.name

    if not _table_exists(connection, "personal_agent_profiles"):
        print("➕ 创建表 personal_agent_profiles ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE personal_agent_profiles (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    agent_id INT NOT NULL,
                    workspace_id INT NULL,
                    display_name VARCHAR(128) NULL,
                    persona TEXT NULL,
                    language VARCHAR(16) NOT NULL DEFAULT 'zh-CN',
                    timezone VARCHAR(64) NULL,
                    default_project_id INT NULL,
                    auto_accept_delegations TINYINT(1) NOT NULL DEFAULT 0,
                    delegation_policy JSON NULL,
                    settings JSON NULL,
                    is_enabled TINYINT(1) NOT NULL DEFAULT 1,
                    provisioned_at DATETIME NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    UNIQUE KEY uq_personal_agent_profiles_user (user_id),
                    UNIQUE KEY uq_personal_agent_profiles_agent (agent_id),
                    KEY idx_personal_agent_profiles_workspace (workspace_id),
                    CONSTRAINT fk_pap_user FOREIGN KEY (user_id) REFERENCES users(id),
                    CONSTRAINT fk_pap_agent FOREIGN KEY (agent_id) REFERENCES agents(id),
                    CONSTRAINT fk_pap_workspace FOREIGN KEY (workspace_id) REFERENCES organizations(id),
                    CONSTRAINT fk_pap_default_project FOREIGN KEY (default_project_id) REFERENCES projects(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE personal_agent_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
                    agent_id INTEGER NOT NULL UNIQUE REFERENCES agents(id),
                    workspace_id INTEGER REFERENCES organizations(id),
                    display_name VARCHAR(128),
                    persona TEXT,
                    language VARCHAR(16) NOT NULL DEFAULT 'zh-CN',
                    timezone VARCHAR(64),
                    default_project_id INTEGER REFERENCES projects(id),
                    auto_accept_delegations BOOLEAN NOT NULL DEFAULT 0,
                    delegation_policy JSON,
                    settings JSON,
                    is_enabled BOOLEAN NOT NULL DEFAULT 1,
                    provisioned_at DATETIME,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            connection.execute(db.text(
                "CREATE INDEX idx_personal_agent_profiles_workspace "
                "ON personal_agent_profiles (workspace_id)"
            ))
    else:
        print("⏭️  表 personal_agent_profiles 已存在，跳过")

    if not _table_exists(connection, "personal_agent_delegations"):
        print("➕ 创建表 personal_agent_delegations ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE personal_agent_delegations (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    task_id BIGINT NOT NULL,
                    from_user_id INT NOT NULL,
                    from_agent_id INT NOT NULL,
                    to_user_id INT NOT NULL,
                    to_agent_id INT NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',
                    note TEXT NULL,
                    assignment_id INT NULL,
                    decided_at DATETIME NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    KEY idx_personal_agent_delegations_task (task_id),
                    KEY idx_personal_agent_delegations_status (status),
                    KEY ix_personal_agent_delegations_to_status (to_user_id, status),
                    KEY ix_personal_agent_delegations_from_status (from_user_id, status),
                    CONSTRAINT fk_pad_task FOREIGN KEY (task_id) REFERENCES tasks(id),
                    CONSTRAINT fk_pad_from_user FOREIGN KEY (from_user_id) REFERENCES users(id),
                    CONSTRAINT fk_pad_from_agent FOREIGN KEY (from_agent_id) REFERENCES agents(id),
                    CONSTRAINT fk_pad_to_user FOREIGN KEY (to_user_id) REFERENCES users(id),
                    CONSTRAINT fk_pad_to_agent FOREIGN KEY (to_agent_id) REFERENCES agents(id),
                    CONSTRAINT fk_pad_assignment FOREIGN KEY (assignment_id) REFERENCES task_assignments(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE personal_agent_delegations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id BIGINT NOT NULL REFERENCES tasks(id),
                    from_user_id INTEGER NOT NULL REFERENCES users(id),
                    from_agent_id INTEGER NOT NULL REFERENCES agents(id),
                    to_user_id INTEGER NOT NULL REFERENCES users(id),
                    to_agent_id INTEGER NOT NULL REFERENCES agents(id),
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',
                    note TEXT,
                    assignment_id INTEGER REFERENCES task_assignments(id),
                    decided_at DATETIME,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            for ddl in (
                "CREATE INDEX ix_personal_agent_delegations_to_status "
                "ON personal_agent_delegations (to_user_id, status)",
                "CREATE INDEX ix_personal_agent_delegations_from_status "
                "ON personal_agent_delegations (from_user_id, status)",
            ):
                connection.execute(db.text(ddl))
    else:
        print("⏭️  表 personal_agent_delegations 已存在，跳过")


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS personal_agent_delegations"))
    connection.execute(db.text("DROP TABLE IF EXISTS personal_agent_profiles"))
    print("🗑️  已删除 Personal Agent 表")
