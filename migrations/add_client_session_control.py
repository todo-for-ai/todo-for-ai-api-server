"""Migration: add_client_session_control
Description: 客户端会话预算与接管控制 —— client_sessions 增加时间/Token/费用预算
             与已用量列；新增 client_session_commands 指令队列表（平台下发
             message/interrupt/stop/resume/budget，本地客户端轮询消费并 ack）。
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


def _column_exists(connection, table_name, column_name):
    dialect = connection.dialect.name
    if dialect == "mysql":
        row = connection.execute(
            db.text(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"
            ),
            {"t": table_name, "c": column_name},
        ).first()
        return bool(row and row[0])
    rows = connection.execute(db.text(f'PRAGMA table_info({table_name})')).fetchall()
    return any(r[1] == column_name for r in rows)


def upgrade(connection):
    dialect = connection.dialect.name
    if not _table_exists(connection, "client_sessions"):
        raise RuntimeError("client_sessions table missing; run add_client_sessions first")

    int_type = "INT" if dialect == "mysql" else "INTEGER"
    big_type = "BIGINT" if dialect == "mysql" else "BIGINT"
    float_type = "DOUBLE" if dialect == "mysql" else "FLOAT"
    columns = (
        ("time_budget_seconds", f"{int_type} NULL"),
        ("token_budget", f"{big_type} NULL"),
        ("cost_budget_usd", f"{float_type} NULL"),
        ("used_tokens", f"{big_type} NOT NULL DEFAULT 0"),
        ("used_seconds", f"{int_type} NOT NULL DEFAULT 0"),
        ("used_cost_usd", f"{float_type} NOT NULL DEFAULT 0"),
        ("budget_policy", "VARCHAR(16) NOT NULL DEFAULT 'pause'"),
    )
    for name, ddl in columns:
        if _column_exists(connection, "client_sessions", name):
            continue
        print(f"➕ 添加列 client_sessions.{name} ...")
        connection.execute(db.text(f"ALTER TABLE client_sessions ADD COLUMN {name} {ddl}"))

    if not _table_exists(connection, "client_session_commands"):
        print("➕ 创建表 client_session_commands ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE client_session_commands (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    session_id INT NOT NULL,
                    session_key VARCHAR(128) NOT NULL,
                    user_id INT NOT NULL,
                    kind VARCHAR(32) NOT NULL,
                    payload JSON NULL,
                    status VARCHAR(16) NOT NULL DEFAULT 'pending',
                    result TEXT NULL,
                    delivered_at DATETIME NULL,
                    completed_at DATETIME NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    KEY ix_client_session_commands_session_key (session_key),
                    KEY ix_client_session_commands_session_id (session_id, id),
                    KEY ix_client_session_commands_user_id (user_id, id),
                    KEY ix_client_session_commands_status (session_id, status),
                    CONSTRAINT fk_csc_session FOREIGN KEY (session_id)
                        REFERENCES client_sessions(id) ON DELETE CASCADE,
                    CONSTRAINT fk_csc_user FOREIGN KEY (user_id) REFERENCES users(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE client_session_commands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL REFERENCES client_sessions(id),
                    session_key VARCHAR(128) NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    kind VARCHAR(32) NOT NULL,
                    payload JSON,
                    status VARCHAR(16) NOT NULL DEFAULT 'pending',
                    result TEXT,
                    delivered_at DATETIME,
                    completed_at DATETIME,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            for ddl in (
                "CREATE INDEX ix_client_session_commands_session_key "
                "ON client_session_commands (session_key)",
                "CREATE INDEX ix_client_session_commands_session_id "
                "ON client_session_commands (session_id, id)",
                "CREATE INDEX ix_client_session_commands_user_id "
                "ON client_session_commands (user_id, id)",
                "CREATE INDEX ix_client_session_commands_status "
                "ON client_session_commands (session_id, status)",
            ):
                connection.execute(db.text(ddl))
    else:
        print("⏭️  表 client_session_commands 已存在，跳过")


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS client_session_commands"))
    # SQLite 旧版本不支持 DROP COLUMN，尽力而为
    for name in (
        "budget_policy", "used_cost_usd", "used_seconds", "used_tokens",
        "cost_budget_usd", "token_budget", "time_budget_seconds",
    ):
        try:
            if _column_exists(connection, "client_sessions", name):
                connection.execute(db.text(f"ALTER TABLE client_sessions DROP COLUMN {name}"))
        except Exception:
            pass
    print("🗑️  已删除 client_session_commands 表及预算列")
