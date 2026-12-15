"""Migration: add_llm_gateway_tokens

LLM 网关访问凭据表（metered 等级，BUDGET_CONTROL_DESIGN §3.5.1）。
幂等：表已存在则跳过。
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
    rows = connection.execute(
        db.text("SELECT name FROM sqlite_master WHERE type='table' AND name=:t"),
        {"t": table_name},
    ).fetchall()
    return bool(rows)


def upgrade(connection):
    if _table_exists(connection, "llm_gateway_tokens"):
        print("⏭️  llm_gateway_tokens 已存在")
        return
    dialect = connection.dialect.name
    if dialect == "mysql":
        connection.execute(db.text("""
            CREATE TABLE llm_gateway_tokens (
                id INT AUTO_INCREMENT PRIMARY KEY,
                token_hash VARCHAR(64) NOT NULL,
                token_prefix VARCHAR(16) NOT NULL DEFAULT '',
                workspace_id INT NOT NULL,
                task_id BIGINT NOT NULL,
                attempt_id VARCHAR(64) NOT NULL DEFAULT '',
                agent_id INT NULL,
                expires_at DATETIME NOT NULL,
                revoked_at DATETIME NULL,
                is_active TINYINT(1) NOT NULL DEFAULT 1,
                last_used_at DATETIME NULL,
                created_by VARCHAR(100) NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                UNIQUE KEY uq_llm_gateway_tokens_hash (token_hash),
                KEY idx_llm_gateway_tokens_ws (workspace_id),
                KEY idx_llm_gateway_tokens_task (task_id),
                KEY idx_llm_gateway_tokens_agent (agent_id),
                KEY idx_llm_gateway_tokens_expires (expires_at, is_active)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))
    else:
        connection.execute(db.text("""
            CREATE TABLE llm_gateway_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash VARCHAR(64) NOT NULL UNIQUE,
                token_prefix VARCHAR(16) NOT NULL DEFAULT '',
                workspace_id INTEGER NOT NULL,
                task_id BIGINT NOT NULL,
                attempt_id VARCHAR(64) NOT NULL DEFAULT '',
                agent_id INTEGER,
                expires_at DATETIME NOT NULL,
                revoked_at DATETIME,
                is_active INTEGER NOT NULL DEFAULT 1,
                last_used_at DATETIME,
                created_by VARCHAR(100),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        for ddl in (
            "CREATE INDEX idx_llm_gateway_tokens_ws ON llm_gateway_tokens (workspace_id)",
            "CREATE INDEX idx_llm_gateway_tokens_task ON llm_gateway_tokens (task_id)",
            "CREATE INDEX idx_llm_gateway_tokens_agent ON llm_gateway_tokens (agent_id)",
            "CREATE INDEX idx_llm_gateway_tokens_expires ON llm_gateway_tokens (expires_at, is_active)",
        ):
            connection.execute(db.text(ddl))
    print("✅ llm_gateway_tokens 表就绪")


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS llm_gateway_tokens"))
