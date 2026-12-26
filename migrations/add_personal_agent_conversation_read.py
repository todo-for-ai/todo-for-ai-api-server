"""Migration: add_personal_agent_conversation_read
Description: 会话已读水位 —— personal_agent_conversations.last_read_message_id。
             主动推送/提醒落在 digest 会话后，聊天页靠这个水位算未读角标；
             列为可空，NULL = 从未读过（历史数据的未读按最新一条推算）。
Created: 2026-12-27
"""

import os  # noqa: E402
import sys  # noqa: E402

sys.path.append(os.path.dirname(os.path.abspath(__file__)) + "/..")

from models import db  # noqa: E402

TABLE = 'personal_agent_conversations'
COLUMN = 'last_read_message_id'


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
    connection.execute(db.text(
        f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} BIGINT NULL"))
    print(f"✅ {TABLE}.{COLUMN} 添加完成")


def downgrade(connection):
    if not _column_exists(connection, TABLE, COLUMN):
        print(f"⏭️  {TABLE}.{COLUMN} 不存在，跳过")
        return
    connection.execute(db.text(
        f"ALTER TABLE {TABLE} DROP COLUMN {COLUMN}"))
    print(f"🗑️  已删除 {TABLE}.{COLUMN}")
