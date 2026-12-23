"""Migration: add_project_profile_fields
Description: 项目表扩展字段（技术栈倾向 tech_stack / CLAUDE.md 配置 claude_md /
             飞书群关联 feishu_group_linked、feishu_chat_id、feishu_group_name）
             以及 project_urls 多环境多入口 URL 表（local/dev/test/pre/prod/other，
             同一环境支持多个 URL），并把旧 local_url / production_url 回填到新表。
Created: 2026-12-23
"""

import os  # noqa: E402
import sys  # noqa: E402
from datetime import datetime  # noqa: E402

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


def _add_columns(connection):
    dialect = connection.dialect.name
    columns = [
        (
            "tech_stack",
            "ALTER TABLE projects ADD COLUMN tech_stack JSON NULL COMMENT '技术栈倾向（JSON 标签列表）'",
            "ALTER TABLE projects ADD COLUMN tech_stack JSON NULL",
            "ALTER TABLE projects ADD COLUMN tech_stack JSON",
        ),
        (
            "claude_md",
            "ALTER TABLE projects ADD COLUMN claude_md TEXT NULL COMMENT '项目级 CLAUDE.md 配置内容'",
            "ALTER TABLE projects ADD COLUMN claude_md TEXT NULL",
            "ALTER TABLE projects ADD COLUMN claude_md TEXT",
        ),
        (
            "feishu_group_linked",
            "ALTER TABLE projects ADD COLUMN feishu_group_linked TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否关联飞书群'",
            "ALTER TABLE projects ADD COLUMN feishu_group_linked BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE projects ADD COLUMN feishu_group_linked BOOLEAN NOT NULL DEFAULT 0",
        ),
        (
            "feishu_chat_id",
            "ALTER TABLE projects ADD COLUMN feishu_chat_id VARCHAR(128) NULL COMMENT '关联飞书群 chat_id'",
            "ALTER TABLE projects ADD COLUMN feishu_chat_id VARCHAR(128) NULL",
            "ALTER TABLE projects ADD COLUMN feishu_chat_id VARCHAR(128)",
        ),
        (
            "feishu_group_name",
            "ALTER TABLE projects ADD COLUMN feishu_group_name VARCHAR(255) NULL COMMENT '关联飞书群名称'",
            "ALTER TABLE projects ADD COLUMN feishu_group_name VARCHAR(255) NULL",
            "ALTER TABLE projects ADD COLUMN feishu_group_name VARCHAR(255)",
        ),
    ]
    for column_name, mysql_ddl, pg_ddl, sqlite_ddl in columns:
        if _column_exists(connection, "projects", column_name):
            print(f"⏭️  列 projects.{column_name} 已存在，跳过")
            continue
        ddl = mysql_ddl if dialect == "mysql" else pg_ddl if dialect == "postgresql" else sqlite_ddl
        connection.execute(db.text(ddl))
        print(f"➕ 添加列 projects.{column_name}")


def _create_project_urls_table(connection):
    if _table_exists(connection, "project_urls"):
        print("⏭️  表 project_urls 已存在，跳过")
        return
    dialect = connection.dialect.name
    if dialect == "mysql":
        connection.execute(db.text("""
            CREATE TABLE project_urls (
                id INT NOT NULL AUTO_INCREMENT,
                project_id INT NOT NULL,
                environment VARCHAR(20) NOT NULL DEFAULT 'other',
                label VARCHAR(100) NOT NULL DEFAULT '',
                url VARCHAR(1000) NOT NULL,
                description TEXT NULL,
                is_primary TINYINT(1) NOT NULL DEFAULT 0,
                sort_order INT NOT NULL DEFAULT 0,
                created_by VARCHAR(100) NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                KEY ix_project_urls_project_id (project_id),
                KEY ix_project_urls_environment (environment),
                KEY ix_project_urls_project_env (project_id, environment),
                CONSTRAINT fk_project_urls_project FOREIGN KEY (project_id)
                    REFERENCES projects (id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))
    elif dialect == "postgresql":
        connection.execute(db.text("""
            CREATE TABLE project_urls (
                id SERIAL PRIMARY KEY,
                project_id INTEGER NOT NULL REFERENCES projects (id),
                environment VARCHAR(20) NOT NULL DEFAULT 'other',
                label VARCHAR(100) NOT NULL DEFAULT '',
                url VARCHAR(1000) NOT NULL,
                description TEXT,
                is_primary BOOLEAN NOT NULL DEFAULT FALSE,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_by VARCHAR(100),
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
        """))
        for ddl in (
            "CREATE INDEX ix_project_urls_project_id ON project_urls (project_id)",
            "CREATE INDEX ix_project_urls_environment ON project_urls (environment)",
            "CREATE INDEX ix_project_urls_project_env ON project_urls (project_id, environment)",
        ):
            connection.execute(db.text(ddl))
    else:
        connection.execute(db.text("""
            CREATE TABLE project_urls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects (id),
                environment VARCHAR(20) NOT NULL DEFAULT 'other',
                label VARCHAR(100) NOT NULL DEFAULT '',
                url VARCHAR(1000) NOT NULL,
                description TEXT,
                is_primary BOOLEAN NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_by VARCHAR(100),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """))
        for ddl in (
            "CREATE INDEX ix_project_urls_project_id ON project_urls (project_id)",
            "CREATE INDEX ix_project_urls_environment ON project_urls (environment)",
            "CREATE INDEX ix_project_urls_project_env ON project_urls (project_id, environment)",
        ):
            connection.execute(db.text(ddl))
    print("➕ 创建表 project_urls")


def _backfill_legacy_urls(connection):
    """把旧 projects.local_url / production_url 回填成 project_urls 主入口。"""
    if not _table_exists(connection, "project_urls") or not _table_exists(connection, "projects"):
        return
    rows = connection.execute(db.text(
        "SELECT id, local_url, production_url FROM projects"
    )).fetchall()
    now = datetime.utcnow()
    inserted = 0
    for row in rows:
        project_id, local_url, production_url = row
        for environment, legacy_url in (("local", local_url), ("prod", production_url)):
            url = str(legacy_url or "").strip()
            if not url:
                continue
            existing = connection.execute(
                db.text(
                    "SELECT id FROM project_urls "
                    "WHERE project_id = :pid AND environment = :env AND url = :url LIMIT 1"
                ),
                {"pid": project_id, "env": environment, "url": url},
            ).first()
            if existing:
                continue
            connection.execute(
                db.text(
                    "INSERT INTO project_urls "
                    "(project_id, environment, label, url, description, is_primary, "
                    " sort_order, created_by, created_at, updated_at) "
                    "VALUES (:pid, :env, '', :url, '', 1, 0, NULL, :created_at, :updated_at)"
                ),
                {
                    "pid": project_id,
                    "env": environment,
                    "url": url,
                    "created_at": now,
                    "updated_at": now,
                },
            )
            inserted += 1
    if inserted:
        print(f"🔄 回填旧项目 URL 到 project_urls: {inserted} 条")


def upgrade(connection):
    if _table_exists(connection, "projects"):
        _add_columns(connection)
    else:
        print("⏭️  表 projects 不存在，跳过加列")
    _create_project_urls_table(connection)
    _backfill_legacy_urls(connection)


def downgrade(connection):
    if _table_exists(connection, "project_urls"):
        connection.execute(db.text("DROP TABLE project_urls"))
        print("🗑️  删除表 project_urls")
    for column_name in (
        "feishu_group_name",
        "feishu_chat_id",
        "feishu_group_linked",
        "claude_md",
        "tech_stack",
    ):
        if _column_exists(connection, "projects", column_name):
            try:
                connection.execute(db.text(f"ALTER TABLE projects DROP COLUMN {column_name}"))
                print(f"🗑️  删除列 projects.{column_name}")
            except Exception as exc:  # SQLite 旧版本可能不支持 DROP COLUMN
                print(f"⚠️  删除列 projects.{column_name} 失败: {exc}")
