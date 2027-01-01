"""Migration: add_agent_auto_run_enabled
Description: 给 agents 表加 auto_run_enabled —— Agent「自动干活」意愿开关。
             默认 False（不抢单）；只有它和 runner_enabled（托管执行能力）同时为真，
             且任务项目落在 allowed_project_ids 内，新出现的 AI 任务才会被自动领取。
Created: 2027-01-01
"""

import os  # noqa: E402
import sys  # noqa: E402

sys.path.append(os.path.dirname(os.path.abspath(__file__)) + "/..")

from models import db  # noqa: E402

TABLE = 'agents'
COLUMN = 'auto_run_enabled'


def _column_exists(connection, table, column):
    dialect = connection.dialect.name
    if dialect == 'mysql':
        row = connection.execute(
            db.text(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t "
                "AND column_name = :c"
            ),
            {'t': table, 'c': column},
        ).first()
        return bool(row and row[0])
    rows = connection.execute(db.text(f"PRAGMA table_info({table})")).fetchall()
    return any(str(r[1]) == column for r in rows)


def upgrade(connection):
    if _column_exists(connection, TABLE, COLUMN):
        print(f"⏭️  {TABLE}.{COLUMN} 已存在，跳过")
        return
    print(f"➕ 为 {TABLE} 添加 {COLUMN} ...")
    # 已有数据全部按「不自动干活」对待，避免上线瞬间改变现有 Agent 的抢单行为。
    connection.execute(db.text(
        f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} BOOLEAN NOT NULL DEFAULT 0"))
    print(f"✅ {TABLE}.{COLUMN} 添加完成")


def downgrade(connection):
    if not _column_exists(connection, TABLE, COLUMN):
        print(f"⏭️  {TABLE}.{COLUMN} 不存在，跳过")
        return
    connection.execute(db.text(
        f"ALTER TABLE {TABLE} DROP COLUMN {COLUMN}"))
    print(f"🗑️  已删除 {TABLE}.{COLUMN}")
