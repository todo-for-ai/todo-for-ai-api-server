"""Migration: add_inbox_messages
Description: 统一站内信表 inbox_messages —— 支持真实用户与 Agent 之间的
             四类通信组合（用户↔用户 / 用户↔Agent / Agent↔Agent /
             Agent↔用户），含线程键、幂等键、接收方已读/归档状态与任务关联。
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

    if _table_exists(connection, "inbox_messages"):
        print("⏭️  表 inbox_messages 已存在，跳过")
        return

    print("➕ 创建表 inbox_messages ...")
    if dialect == "mysql":
        connection.execute(db.text("""
            CREATE TABLE inbox_messages (
                id INT AUTO_INCREMENT PRIMARY KEY,
                sender_type VARCHAR(16) NOT NULL,
                sender_user_id INT NULL,
                sender_agent_id INT NULL,
                recipient_type VARCHAR(16) NOT NULL,
                recipient_user_id INT NULL,
                recipient_agent_id INT NULL,
                thread_key VARCHAR(80) NOT NULL,
                content TEXT NOT NULL,
                task_id BIGINT NULL,
                extra_payload JSON NULL,
                client_message_id VARCHAR(128) NULL,
                idempotency_key VARCHAR(255) NULL,
                recipient_read_at DATETIME NULL,
                recipient_archived_at DATETIME NULL,
                created_by VARCHAR(100) NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                UNIQUE KEY uq_inbox_messages_idempotency_key (idempotency_key),
                KEY ix_inbox_messages_sender_type (sender_type),
                KEY ix_inbox_messages_sender_user (sender_user_id),
                KEY ix_inbox_messages_sender_agent (sender_agent_id),
                KEY ix_inbox_messages_recipient_type (recipient_type),
                KEY ix_inbox_messages_recipient_user (recipient_user_id),
                KEY ix_inbox_messages_recipient_agent (recipient_agent_id),
                KEY ix_inbox_messages_thread_key (thread_key),
                KEY ix_inbox_messages_thread_id (thread_key, id),
                KEY ix_inbox_messages_task (task_id),
                KEY ix_inbox_messages_read (recipient_read_at),
                KEY ix_inbox_messages_archived (recipient_archived_at),
                KEY ix_inbox_messages_recipient_user_read (recipient_user_id, recipient_read_at),
                KEY ix_inbox_messages_recipient_agent_read (recipient_agent_id, recipient_read_at),
                CONSTRAINT fk_im_sender_user FOREIGN KEY (sender_user_id) REFERENCES users(id),
                CONSTRAINT fk_im_sender_agent FOREIGN KEY (sender_agent_id) REFERENCES agents(id),
                CONSTRAINT fk_im_recipient_user FOREIGN KEY (recipient_user_id) REFERENCES users(id),
                CONSTRAINT fk_im_recipient_agent FOREIGN KEY (recipient_agent_id) REFERENCES agents(id),
                CONSTRAINT fk_im_task FOREIGN KEY (task_id) REFERENCES tasks(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))
    else:
        connection.execute(db.text("""
            CREATE TABLE inbox_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_type VARCHAR(16) NOT NULL,
                sender_user_id INTEGER REFERENCES users(id),
                sender_agent_id INTEGER REFERENCES agents(id),
                recipient_type VARCHAR(16) NOT NULL,
                recipient_user_id INTEGER REFERENCES users(id),
                recipient_agent_id INTEGER REFERENCES agents(id),
                thread_key VARCHAR(80) NOT NULL,
                content TEXT NOT NULL,
                task_id BIGINT REFERENCES tasks(id),
                extra_payload JSON,
                client_message_id VARCHAR(128),
                idempotency_key VARCHAR(255) UNIQUE,
                recipient_read_at DATETIME,
                recipient_archived_at DATETIME,
                created_by VARCHAR(100),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        for ddl in (
            "CREATE INDEX ix_inbox_messages_sender_type ON inbox_messages (sender_type)",
            "CREATE INDEX ix_inbox_messages_sender_user ON inbox_messages (sender_user_id)",
            "CREATE INDEX ix_inbox_messages_sender_agent ON inbox_messages (sender_agent_id)",
            "CREATE INDEX ix_inbox_messages_recipient_type ON inbox_messages (recipient_type)",
            "CREATE INDEX ix_inbox_messages_recipient_user ON inbox_messages (recipient_user_id)",
            "CREATE INDEX ix_inbox_messages_recipient_agent ON inbox_messages (recipient_agent_id)",
            "CREATE INDEX ix_inbox_messages_thread_key ON inbox_messages (thread_key)",
            "CREATE INDEX ix_inbox_messages_thread_id ON inbox_messages (thread_key, id)",
            "CREATE INDEX ix_inbox_messages_task ON inbox_messages (task_id)",
            "CREATE INDEX ix_inbox_messages_read ON inbox_messages (recipient_read_at)",
            "CREATE INDEX ix_inbox_messages_archived ON inbox_messages (recipient_archived_at)",
            "CREATE INDEX ix_inbox_messages_recipient_user_read "
            "ON inbox_messages (recipient_user_id, recipient_read_at)",
            "CREATE INDEX ix_inbox_messages_recipient_agent_read "
            "ON inbox_messages (recipient_agent_id, recipient_read_at)",
        ):
            connection.execute(db.text(ddl))


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS inbox_messages"))
    print("🗑️  已删除 inbox_messages 表")
