"""Migration: add_personal_agent_messages
Description: Personal Agent 间私信持久化表 —— 支撑收件箱、未读状态、
             按对端/任务过滤与分页回溯（Notification 只负责提醒）。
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


def upgrade(connection):
    dialect = connection.dialect.name

    if _table_exists(connection, "personal_agent_messages"):
        print("⏭️  表 personal_agent_messages 已存在，跳过")
        return

    print("➕ 创建表 personal_agent_messages ...")
    if dialect == "mysql":
        connection.execute(db.text("""
            CREATE TABLE personal_agent_messages (
                id INT AUTO_INCREMENT PRIMARY KEY,
                from_user_id INT NOT NULL,
                from_agent_id INT NOT NULL,
                to_user_id INT NOT NULL,
                to_agent_id INT NOT NULL,
                task_id BIGINT NULL,
                content TEXT NOT NULL,
                payload JSON NULL,
                read_at DATETIME NULL,
                created_by VARCHAR(100) NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                KEY ix_personal_agent_messages_from_user (from_user_id),
                KEY ix_personal_agent_messages_from_agent (from_agent_id),
                KEY ix_personal_agent_messages_to_user (to_user_id),
                KEY ix_personal_agent_messages_to_agent (to_agent_id),
                KEY ix_personal_agent_messages_task (task_id),
                KEY ix_personal_agent_messages_to_read (to_user_id, read_at),
                KEY ix_personal_agent_messages_pair (from_user_id, to_user_id, id),
                CONSTRAINT fk_pam_from_user FOREIGN KEY (from_user_id) REFERENCES users(id),
                CONSTRAINT fk_pam_from_agent FOREIGN KEY (from_agent_id) REFERENCES agents(id),
                CONSTRAINT fk_pam_to_user FOREIGN KEY (to_user_id) REFERENCES users(id),
                CONSTRAINT fk_pam_to_agent FOREIGN KEY (to_agent_id) REFERENCES agents(id),
                CONSTRAINT fk_pam_task FOREIGN KEY (task_id) REFERENCES tasks(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))
    else:
        connection.execute(db.text("""
            CREATE TABLE personal_agent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_user_id INTEGER NOT NULL REFERENCES users(id),
                from_agent_id INTEGER NOT NULL REFERENCES agents(id),
                to_user_id INTEGER NOT NULL REFERENCES users(id),
                to_agent_id INTEGER NOT NULL REFERENCES agents(id),
                task_id BIGINT REFERENCES tasks(id),
                content TEXT NOT NULL,
                payload JSON,
                read_at DATETIME,
                created_by VARCHAR(100),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        for ddl in (
            "CREATE INDEX ix_personal_agent_messages_from_user "
            "ON personal_agent_messages (from_user_id)",
            "CREATE INDEX ix_personal_agent_messages_from_agent "
            "ON personal_agent_messages (from_agent_id)",
            "CREATE INDEX ix_personal_agent_messages_to_user "
            "ON personal_agent_messages (to_user_id)",
            "CREATE INDEX ix_personal_agent_messages_to_agent "
            "ON personal_agent_messages (to_agent_id)",
            "CREATE INDEX ix_personal_agent_messages_task "
            "ON personal_agent_messages (task_id)",
            "CREATE INDEX ix_personal_agent_messages_to_read "
            "ON personal_agent_messages (to_user_id, read_at)",
            "CREATE INDEX ix_personal_agent_messages_pair "
            "ON personal_agent_messages (from_user_id, to_user_id, id)",
        ):
            connection.execute(db.text(ddl))


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS personal_agent_messages"))
    print("🗑️  已删除 personal_agent_messages 表")
