"""Migration: add_task_budget_usage

任务级预算用量回退列——Agent 经 budget-report 回报的累计消耗。

正常用量口径优先取 llm_call_metrics / agent_task_attempts 聚合；
这两列是 CLI 引擎没有上报 usage 时 Agent 自报的唯一来源。
幂等：列已存在则跳过。
"""

import os  # noqa: E402
import sys  # noqa: E402

sys.path.append(os.path.dirname(os.path.abspath(__file__)) + "/..")

from models import db  # noqa: E402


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
    rows = connection.execute(db.text(f"PRAGMA table_info({table_name})")).fetchall()
    return any(row[1] == column_name for row in rows)


def upgrade(connection):
    dialect = connection.dialect.name
    columns = [
        ("budget_used_tokens", "BIGINT" if dialect == "mysql" else "INTEGER"),
        ("budget_used_seconds", "INT" if dialect == "mysql" else "INTEGER"),
    ]
    for name, ddl in columns:
        if _column_exists(connection, "tasks", name):
            print(f"⏭️  tasks.{name} 已存在")
            continue
        print(f"➕ 添加列 tasks.{name} ...")
        connection.execute(db.text(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}"))
    print("✅ 任务预算用量列迁移完成")


def downgrade(connection):
    dialect = connection.dialect.name
    for name in ("budget_used_tokens", "budget_used_seconds"):
        if not _column_exists(connection, "tasks", name):
            continue
        if dialect == "sqlite":
            print(f"⏭️  SQLite 不支持 DROP COLUMN，跳过 tasks.{name}")
            continue
        connection.execute(db.text(f"ALTER TABLE tasks DROP COLUMN {name}"))
    print("✅ 任务预算用量列已移除")
