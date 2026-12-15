"""Migration: add_task_budget

任务级预算（token / 时长）——随派发下发给执行 Agent 的软目标额度。

与 budgets 表（agent/project/workspace 作用域硬上限）互补：budgets 决定
「停止派发」，这里决定「这个任务大概能用多少」，让 Agent 在执行时自我约束。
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
        ("token_budget", "BIGINT" if dialect == "mysql" else "INTEGER"),
        ("time_budget_seconds", "INT" if dialect == "mysql" else "INTEGER"),
        ("budget_policy", "JSON" if dialect == "mysql" else "TEXT"),
    ]
    for name, ddl in columns:
        if _column_exists(connection, "tasks", name):
            print(f"⏭️  tasks.{name} 已存在")
            continue
        print(f"➕ 添加列 tasks.{name} ...")
        connection.execute(db.text(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}"))
    print("✅ 任务级预算列迁移完成")


def downgrade(connection):
    dialect = connection.dialect.name
    for name in ("token_budget", "time_budget_seconds", "budget_policy"):
        if not _column_exists(connection, "tasks", name):
            continue
        if dialect == "sqlite":
            print(f"⏭️  SQLite 不支持 DROP COLUMN，跳过 tasks.{name}")
            continue
        connection.execute(db.text(f"ALTER TABLE tasks DROP COLUMN {name}"))
    print("✅ 任务级预算列已移除")
