"""Migration: add_client_sessions
Description: 客户端会话表 —— client_sessions（每个 Claude Code / 外部 CLI 会话
             一行，含状态、进度、任务关联与心跳）与 client_session_events
             （会话进度事件流）。供 /client-sessions API 与前端「会话看板」使用。
Created: 2026-12-23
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


def upgrade(connection):
    dialect = connection.dialect.name

    if not _table_exists(connection, "client_sessions"):
        print("➕ 创建表 client_sessions ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE client_sessions (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    session_key VARCHAR(128) NOT NULL,
                    client VARCHAR(32) NOT NULL DEFAULT 'claude_code',
                    task_id BIGINT NULL,
                    project_id INT NULL,
                    title VARCHAR(255) NULL,
                    cwd VARCHAR(512) NULL,
                    pid INT NULL,
                    model VARCHAR(128) NULL,
                    parent_session_key VARCHAR(128) NULL,
                    state VARCHAR(20) NOT NULL DEFAULT 'running',
                    progress_percent INT NOT NULL DEFAULT 0,
                    progress_note VARCHAR(512) NULL,
                    `metadata` JSON NULL,
                    started_at DATETIME NULL,
                    last_heartbeat_at DATETIME NULL,
                    ended_at DATETIME NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    UNIQUE KEY uq_client_sessions_user_key (user_id, session_key),
                    KEY ix_client_sessions_user (user_id),
                    KEY ix_client_sessions_client (client),
                    KEY ix_client_sessions_task (task_id),
                    KEY ix_client_sessions_project (project_id),
                    KEY ix_client_sessions_user_state (user_id, state),
                    KEY ix_client_sessions_user_heartbeat (user_id, last_heartbeat_at),
                    CONSTRAINT fk_cs_user FOREIGN KEY (user_id) REFERENCES users(id),
                    CONSTRAINT fk_cs_task FOREIGN KEY (task_id) REFERENCES tasks(id),
                    CONSTRAINT fk_cs_project FOREIGN KEY (project_id) REFERENCES projects(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE client_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    session_key VARCHAR(128) NOT NULL,
                    client VARCHAR(32) NOT NULL DEFAULT 'claude_code',
                    task_id BIGINT REFERENCES tasks(id),
                    project_id INTEGER REFERENCES projects(id),
                    title VARCHAR(255),
                    cwd VARCHAR(512),
                    pid INTEGER,
                    model VARCHAR(128),
                    parent_session_key VARCHAR(128),
                    state VARCHAR(20) NOT NULL DEFAULT 'running',
                    progress_percent INTEGER NOT NULL DEFAULT 0,
                    progress_note VARCHAR(512),
                    "metadata" JSON,
                    started_at DATETIME,
                    last_heartbeat_at DATETIME,
                    ended_at DATETIME,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    UNIQUE (user_id, session_key)
                )
            """))
            for ddl in (
                "CREATE INDEX ix_client_sessions_user ON client_sessions (user_id)",
                "CREATE INDEX ix_client_sessions_client ON client_sessions (client)",
                "CREATE INDEX ix_client_sessions_task ON client_sessions (task_id)",
                "CREATE INDEX ix_client_sessions_project ON client_sessions (project_id)",
                "CREATE INDEX ix_client_sessions_user_state "
                "ON client_sessions (user_id, state)",
                "CREATE INDEX ix_client_sessions_user_heartbeat "
                "ON client_sessions (user_id, last_heartbeat_at)",
            ):
                connection.execute(db.text(ddl))
    else:
        print("⏭️  表 client_sessions 已存在，跳过")

    if not _table_exists(connection, "client_session_events"):
        print("➕ 创建表 client_session_events ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE client_session_events (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    session_id INT NOT NULL,
                    session_key VARCHAR(128) NOT NULL,
                    user_id INT NOT NULL,
                    kind VARCHAR(32) NOT NULL DEFAULT 'note',
                    message TEXT NULL,
                    percent INT NULL,
                    state VARCHAR(20) NULL,
                    tool_name VARCHAR(128) NULL,
                    tool_input JSON NULL,
                    usage JSON NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    KEY ix_client_session_events_session_key (session_key),
                    KEY ix_client_session_events_session_id (session_id, id),
                    KEY ix_client_session_events_user_id (user_id, id),
                    CONSTRAINT fk_cse_session FOREIGN KEY (session_id)
                        REFERENCES client_sessions(id) ON DELETE CASCADE,
                    CONSTRAINT fk_cse_user FOREIGN KEY (user_id) REFERENCES users(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE client_session_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL REFERENCES client_sessions(id),
                    session_key VARCHAR(128) NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    kind VARCHAR(32) NOT NULL DEFAULT 'note',
                    message TEXT,
                    percent INTEGER,
                    state VARCHAR(20),
                    tool_name VARCHAR(128),
                    tool_input JSON,
                    usage JSON,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            for ddl in (
                "CREATE INDEX ix_client_session_events_session_key "
                "ON client_session_events (session_key)",
                "CREATE INDEX ix_client_session_events_session_id "
                "ON client_session_events (session_id, id)",
                "CREATE INDEX ix_client_session_events_user_id "
                "ON client_session_events (user_id, id)",
            ):
                connection.execute(db.text(ddl))
    else:
        print("⏭️  表 client_session_events 已存在，跳过")


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS client_session_events"))
    connection.execute(db.text("DROP TABLE IF EXISTS client_sessions"))
    print("🗑️  已删除 client_session_events / client_sessions 表")
