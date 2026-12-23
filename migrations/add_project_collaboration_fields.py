"""Migration: add_project_collaboration_fields
Description: 项目协作相关字段：tags（项目标签 JSON 列表）与 default_branch
             （Git 默认分支，默认 main）。支持 MySQL / PostgreSQL / SQLite。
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
    if dialect == "postgresql":
        row = connection.execute(
            db.text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table_name},
        ).first()
        return bool(row and row[0])
    row = connection.execute(
        db.text("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name = :t"),
        {"t": table_name},
    ).first()
    return bool(row and row[0])


def _column_exists(connection, table_name, column_name):
    dialect = connection.dialect.name
    if dialect == "mysql":
        row = connection.execute(
            db.text(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t "
                "AND column_name = :c"
            ),
            {"t": table_name, "c": column_name},
        ).first()
        return bool(row and row[0])
    if dialect == "postgresql":
        row = connection.execute(
            db.text(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :t "
                "AND column_name = :c"
            ),
            {"t": table_name, "c": column_name},
        ).first()
        return bool(row and row[0])
    rows = connection.execute(db.text(f"PRAGMA table_info({table_name})")).fetchall()
    return any(r[1] == column_name for r in rows)


def upgrade(connection):
    if not _table_exists(connection, "projects"):
        print("⏭️  表 projects 不存在，跳过加列")
        return
    dialect = connection.dialect.name
    columns = [
        (
            "tags",
            "ALTER TABLE projects ADD COLUMN tags JSON NULL COMMENT '项目标签（JSON 标签列表）'",
            "ALTER TABLE projects ADD COLUMN tags JSON NULL",
            "ALTER TABLE projects ADD COLUMN tags JSON",
        ),
        (
            "default_branch",
            "ALTER TABLE projects ADD COLUMN default_branch VARCHAR(100) NOT NULL DEFAULT 'main' COMMENT 'Git 默认分支'",
            "ALTER TABLE projects ADD COLUMN default_branch VARCHAR(100) NOT NULL DEFAULT 'main'",
            "ALTER TABLE projects ADD COLUMN default_branch VARCHAR(100) NOT NULL DEFAULT 'main'",
        ),
    ]
    for column_name, mysql_ddl, pg_ddl, sqlite_ddl in columns:
        if _column_exists(connection, "projects", column_name):
            print(f"⏭️  列 projects.{column_name} 已存在，跳过")
            continue
        ddl = mysql_ddl if dialect == "mysql" else pg_ddl if dialect == "postgresql" else sqlite_ddl
        connection.execute(db.text(ddl))
        print(f"➕ 添加列 projects.{column_name}")


def downgrade(connection):
    if not _table_exists(connection, "projects"):
        return
    for column_name in ("default_branch", "tags"):
        if _column_exists(connection, "projects", column_name):
            try:
                connection.execute(db.text(f"ALTER TABLE projects DROP COLUMN {column_name}"))
                print(f"🗑️  删除列 projects.{column_name}")
            except Exception as exc:  # SQLite 旧版本可能不支持 DROP COLUMN
                print(f"⚠️  删除列 projects.{column_name} 失败: {exc}")
