"""Migration: add_llm_metric_num_turns

llm_call_metrics.num_turns —— 回合数（引擎上报的 num_turns / 转录兜底）。
预算 turns 维度与 Agent 用量视图的数据源；幂等：列已存在则跳过。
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
    if _column_exists(connection, "llm_call_metrics", "num_turns"):
        print("⏭️  llm_call_metrics.num_turns 已存在")
        return
    ddl = "INT NULL" if dialect == "mysql" else "INTEGER"
    print("➕ 添加列 llm_call_metrics.num_turns ...")
    connection.execute(db.text(f"ALTER TABLE llm_call_metrics ADD COLUMN num_turns {ddl}"))
    print("✅ num_turns 列就绪")


def downgrade(connection):
    if connection.dialect.name == "sqlite":
        print("⏭️  SQLite 不支持 DROP COLUMN，跳过 llm_call_metrics.num_turns")
        return
    connection.execute(db.text("ALTER TABLE llm_call_metrics DROP COLUMN num_turns"))
