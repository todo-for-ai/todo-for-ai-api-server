"""Migration: add_personal_agent_chat
Description: Personal Agent 与 owner 的对话表 ——
             personal_agent_conversations（会话线程：chat/task/digest）
             personal_agent_chat_messages（消息：user/assistant/tool，
             含助手工具调用轨迹与 token 计量）。
Created: 2026-12-18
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

    if not _table_exists(connection, "personal_agent_reminders"):
        print("➕ 创建表 personal_agent_reminders ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE personal_agent_reminders (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    agent_id INT NOT NULL,
                    conversation_id INT NULL,
                    task_id BIGINT NULL,
                    content TEXT NOT NULL,
                    fire_at DATETIME NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',
                    fired_at DATETIME NULL,
                    `repeat` VARCHAR(20) NOT NULL DEFAULT 'none',
                    payload JSON NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    KEY ix_personal_agent_reminders_user (user_id),
                    KEY ix_personal_agent_reminders_fire (fire_at),
                    KEY ix_personal_agent_reminders_status (status),
                    KEY ix_personal_agent_reminders_user_fire (user_id, fire_at),
                    CONSTRAINT fk_par_user FOREIGN KEY (user_id) REFERENCES users(id),
                    CONSTRAINT fk_par_agent FOREIGN KEY (agent_id) REFERENCES agents(id),
                    CONSTRAINT fk_par_conv FOREIGN KEY (conversation_id)
                        REFERENCES personal_agent_conversations(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE personal_agent_reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    agent_id INTEGER NOT NULL REFERENCES agents(id),
                    conversation_id INTEGER REFERENCES personal_agent_conversations(id),
                    task_id BIGINT REFERENCES tasks(id),
                    content TEXT NOT NULL,
                    fire_at DATETIME NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',
                    fired_at DATETIME,
                    "repeat" VARCHAR(20) NOT NULL DEFAULT 'none',
                    payload JSON,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            for ddl in (
                "CREATE INDEX ix_personal_agent_reminders_user "
                "ON personal_agent_reminders (user_id)",
                "CREATE INDEX ix_personal_agent_reminders_fire "
                "ON personal_agent_reminders (fire_at)",
                "CREATE INDEX ix_personal_agent_reminders_status "
                "ON personal_agent_reminders (status)",
                "CREATE INDEX ix_personal_agent_reminders_user_fire "
                "ON personal_agent_reminders (user_id, fire_at)",
            ):
                connection.execute(db.text(ddl))
    else:
        print("⏭️  表 personal_agent_reminders 已存在，跳过")

    if not _table_exists(connection, "personal_agent_conversations"):
        print("➕ 创建表 personal_agent_conversations ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE personal_agent_conversations (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL,
                    agent_id INT NOT NULL,
                    workspace_id INT NULL,
                    title VARCHAR(255) NULL,
                    kind VARCHAR(20) NOT NULL DEFAULT 'chat',
                    task_id BIGINT NULL,
                    project_id INT NULL,
                    last_message_at DATETIME NULL,
                    payload JSON NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    KEY ix_personal_agent_conversations_user (user_id),
                    KEY ix_personal_agent_conversations_agent (agent_id),
                    KEY ix_personal_agent_conversations_user_kind (user_id, kind),
                    KEY ix_personal_agent_conversations_task (task_id),
                    CONSTRAINT fk_pac_user FOREIGN KEY (user_id) REFERENCES users(id),
                    CONSTRAINT fk_pac_agent FOREIGN KEY (agent_id) REFERENCES agents(id),
                    CONSTRAINT fk_pac_task FOREIGN KEY (task_id) REFERENCES tasks(id),
                    CONSTRAINT fk_pac_project FOREIGN KEY (project_id) REFERENCES projects(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE personal_agent_conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    agent_id INTEGER NOT NULL REFERENCES agents(id),
                    workspace_id INTEGER,
                    title VARCHAR(255),
                    kind VARCHAR(20) NOT NULL DEFAULT 'chat',
                    task_id BIGINT REFERENCES tasks(id),
                    project_id INTEGER REFERENCES projects(id),
                    last_message_at DATETIME,
                    payload JSON,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            for ddl in (
                "CREATE INDEX ix_personal_agent_conversations_user "
                "ON personal_agent_conversations (user_id)",
                "CREATE INDEX ix_personal_agent_conversations_agent "
                "ON personal_agent_conversations (agent_id)",
                "CREATE INDEX ix_personal_agent_conversations_user_kind "
                "ON personal_agent_conversations (user_id, kind)",
                "CREATE INDEX ix_personal_agent_conversations_task "
                "ON personal_agent_conversations (task_id)",
            ):
                connection.execute(db.text(ddl))
    else:
        print("⏭️  表 personal_agent_conversations 已存在，跳过")

    if not _table_exists(connection, "personal_agent_chat_messages"):
        print("➕ 创建表 personal_agent_chat_messages ...")
        if dialect == "mysql":
            connection.execute(db.text("""
                CREATE TABLE personal_agent_chat_messages (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    conversation_id INT NULL,
                    user_id INT NOT NULL,
                    agent_id INT NOT NULL,
                    role VARCHAR(20) NOT NULL,
                    content TEXT NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'done',
                    tool_calls JSON NULL,
                    tokens_in INT NULL,
                    tokens_out INT NULL,
                    model VARCHAR(128) NULL,
                    payload JSON NULL,
                    created_by VARCHAR(100) NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    KEY ix_personal_agent_chat_messages_conv (conversation_id, id),
                    KEY ix_personal_agent_chat_messages_user (user_id, id),
                    CONSTRAINT fk_pacm_conv FOREIGN KEY (conversation_id)
                        REFERENCES personal_agent_conversations(id),
                    CONSTRAINT fk_pacm_user FOREIGN KEY (user_id) REFERENCES users(id),
                    CONSTRAINT fk_pacm_agent FOREIGN KEY (agent_id) REFERENCES agents(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
        else:
            connection.execute(db.text("""
                CREATE TABLE personal_agent_chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id INTEGER
                        REFERENCES personal_agent_conversations(id),
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    agent_id INTEGER NOT NULL REFERENCES agents(id),
                    role VARCHAR(20) NOT NULL,
                    content TEXT NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'done',
                    tool_calls JSON,
                    tokens_in INTEGER,
                    tokens_out INTEGER,
                    model VARCHAR(128),
                    payload JSON,
                    created_by VARCHAR(100),
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
            """))
            for ddl in (
                "CREATE INDEX ix_personal_agent_chat_messages_conv "
                "ON personal_agent_chat_messages (conversation_id, id)",
                "CREATE INDEX ix_personal_agent_chat_messages_user "
                "ON personal_agent_chat_messages (user_id, id)",
            ):
                connection.execute(db.text(ddl))
    else:
        print("⏭️  表 personal_agent_chat_messages 已存在，跳过")


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS personal_agent_reminders"))
    connection.execute(db.text("DROP TABLE IF EXISTS personal_agent_chat_messages"))
    connection.execute(db.text("DROP TABLE IF EXISTS personal_agent_conversations"))
    print("🗑️  已删除 personal_agent_chat_messages / personal_agent_conversations 表")
