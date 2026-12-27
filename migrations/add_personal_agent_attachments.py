"""Migration: add_personal_agent_attachments
Description: 个人代理附件表 —— 记录用户上传给助手的文件元数据与抽取正文。
             二进制落在 uploads/personal/<user>/<yyyymm>/，本表只存引用。
Created: 2026-12-27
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

    if _table_exists(connection, "personal_agent_attachments"):
        print("⏭️  表 personal_agent_attachments 已存在，跳过")
        return

    print("➕ 创建表 personal_agent_attachments ...")
    if dialect == "mysql":
        connection.execute(db.text("""
            CREATE TABLE personal_agent_attachments (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT NOT NULL,
                kind VARCHAR(20) NOT NULL,
                original_name VARCHAR(255) NULL,
                stored_name VARCHAR(255) NOT NULL,
                file_path VARCHAR(512) NOT NULL,
                size BIGINT NOT NULL DEFAULT 0,
                mime VARCHAR(128) NULL,
                text_excerpt TEXT NULL,
                excerpt_chars INT NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                created_by VARCHAR(100) NULL,
                KEY ix_personal_agent_attachments_user (user_id, id),
                CONSTRAINT fk_paa_user FOREIGN KEY (user_id) REFERENCES users(id)
            )
        """))
    else:
        connection.execute(db.text("""
            CREATE TABLE personal_agent_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind VARCHAR(20) NOT NULL,
                original_name VARCHAR(255) NULL,
                stored_name VARCHAR(255) NOT NULL,
                file_path VARCHAR(512) NOT NULL,
                size BIGINT NOT NULL DEFAULT 0,
                mime VARCHAR(128) NULL,
                text_excerpt TEXT NULL,
                excerpt_chars INTEGER NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                created_by VARCHAR(100) NULL,
                FOREIGN KEY (user_id) REFERENCES users(id)
            )
        """))

    try:
        connection.execute(db.text(
            "CREATE INDEX ix_personal_agent_attachments_user "
            "ON personal_agent_attachments (user_id, id)"))
    except Exception:  # noqa: BLE001 — MySQL 已在建表语句里带上索引
        pass
    print("✅ personal_agent_attachments 创建完成")


def downgrade(connection):
    connection.execute(db.text("DROP TABLE IF EXISTS personal_agent_attachments"))
    print("🗑️  已删除 personal_agent_attachments 表")
