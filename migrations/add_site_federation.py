"""Migration: add_site_federation

站点联邦（跨实例协作）四张表：

- federation_sites            本实例身份（单例行，site_id + 加密主密钥）
- federation_peers            已配对对端（出站凭据加密 + 我发给它的 inbound_key）
- federation_delegations      跨站委托账本（任务快照 + 状态机 + 结果载荷）
- federation_signature_nonces 验签防重放（(peer_site_id, nonce) 唯一）

幂等：每张表/索引都先探测再创建，可重复执行（SQLite / MySQL / PostgreSQL）。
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


def _create_sites(connection, dialect):
    connection.execute(db.text("""
        CREATE TABLE federation_sites (
            id INTEGER PRIMARY KEY,
            site_id VARCHAR(64) NOT NULL UNIQUE,
            site_name VARCHAR(255) NOT NULL DEFAULT '',
            site_url VARCHAR(500),
            site_key_encrypted TEXT,
            status VARCHAR(32) NOT NULL DEFAULT 'unprovisioned',
            meta TEXT,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100)
        )
    """ if dialect == "sqlite" else """
        CREATE TABLE federation_sites (
            id INT AUTO_INCREMENT PRIMARY KEY,
            site_id VARCHAR(64) NOT NULL UNIQUE,
            site_name VARCHAR(255) NOT NULL DEFAULT '',
            site_url VARCHAR(500),
            site_key_encrypted LONGTEXT,
            status VARCHAR(32) NOT NULL DEFAULT 'unprovisioned',
            meta JSON,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    connection.execute(db.text(
        "CREATE INDEX ix_federation_sites_site_id ON federation_sites (site_id)"))


def _create_peers(connection, dialect):
    connection.execute(db.text("""
        CREATE TABLE federation_peers (
            id INTEGER PRIMARY KEY,
            peer_site_id VARCHAR(64),
            peer_name VARCHAR(255) NOT NULL DEFAULT '',
            peer_url VARCHAR(500) NOT NULL,
            workspace_id INTEGER,
            peer_key VARCHAR(128),
            remote_inbound_key_encrypted TEXT,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            capabilities TEXT,
            labels TEXT,
            last_seen_at DATETIME,
            meta TEXT,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100),
            CONSTRAINT uq_federation_peer_site_id UNIQUE (peer_site_id)
        )
    """ if dialect == "sqlite" else """
        CREATE TABLE federation_peers (
            id INT AUTO_INCREMENT PRIMARY KEY,
            peer_site_id VARCHAR(64),
            peer_name VARCHAR(255) NOT NULL DEFAULT '',
            peer_url VARCHAR(500) NOT NULL,
            workspace_id INTEGER,
            peer_key VARCHAR(128),
            remote_inbound_key_encrypted LONGTEXT,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            capabilities JSON,
            labels JSON,
            last_seen_at DATETIME,
            meta JSON,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100),
            CONSTRAINT uq_federation_peer_site_id UNIQUE (peer_site_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    connection.execute(db.text(
        "CREATE INDEX ix_federation_peers_peer_site_id ON federation_peers (peer_site_id)"))


def _create_delegations(connection, dialect):
    connection.execute(db.text("""
        CREATE TABLE federation_delegations (
            id INTEGER PRIMARY KEY,
            delegation_id VARCHAR(64) NOT NULL UNIQUE,
            peer_id INTEGER NOT NULL,
            peer_site_id VARCHAR(64) NOT NULL,
            local_task_id INTEGER,
            workspace_id INTEGER,
            created_by_user_id INTEGER,
            title VARCHAR(500) NOT NULL,
            instructions TEXT,
            required_capabilities TEXT,
            placement TEXT,
            payload TEXT,
            dod TEXT,
            status VARCHAR(32) NOT NULL DEFAULT 'dispatched',
            outcome TEXT,
            dispatched_at DATETIME,
            accepted_at DATETIME,
            finished_at DATETIME,
            expires_at DATETIME,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100)
        )
    """ if dialect == "sqlite" else """
        CREATE TABLE federation_delegations (
            id INT AUTO_INCREMENT PRIMARY KEY,
            delegation_id VARCHAR(64) NOT NULL UNIQUE,
            peer_id INT NOT NULL,
            peer_site_id VARCHAR(64) NOT NULL,
            local_task_id BIGINT,
            workspace_id INT,
            created_by_user_id INT,
            title VARCHAR(500) NOT NULL,
            instructions LONGTEXT,
            required_capabilities JSON,
            placement JSON,
            payload JSON,
            dod JSON,
            status VARCHAR(32) NOT NULL DEFAULT 'dispatched',
            outcome JSON,
            dispatched_at DATETIME,
            accepted_at DATETIME,
            finished_at DATETIME,
            expires_at DATETIME,
            attempts INT NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    connection.execute(db.text(
        "CREATE INDEX ix_federation_delegations_delegation_id "
        "ON federation_delegations (delegation_id)"))
    connection.execute(db.text(
        "CREATE INDEX ix_federation_delegations_peer_id "
        "ON federation_delegations (peer_id)"))
    connection.execute(db.text(
        "CREATE INDEX ix_federation_delegations_peer_site_id "
        "ON federation_delegations (peer_site_id)"))
    connection.execute(db.text(
        "CREATE INDEX ix_federation_delegations_local_task_id "
        "ON federation_delegations (local_task_id)"))


def _create_nonces(connection, dialect):
    connection.execute(db.text("""
        CREATE TABLE federation_signature_nonces (
            id INTEGER PRIMARY KEY,
            peer_site_id VARCHAR(64) NOT NULL,
            nonce VARCHAR(64) NOT NULL,
            seen_at DATETIME NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100),
            CONSTRAINT uq_federation_nonce UNIQUE (peer_site_id, nonce)
        )
    """ if dialect == "sqlite" else """
        CREATE TABLE federation_signature_nonces (
            id INT AUTO_INCREMENT PRIMARY KEY,
            peer_site_id VARCHAR(64) NOT NULL,
            nonce VARCHAR(64) NOT NULL,
            seen_at DATETIME NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            created_by VARCHAR(100),
            CONSTRAINT uq_federation_nonce UNIQUE (peer_site_id, nonce)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    connection.execute(db.text(
        "CREATE INDEX ix_federation_signature_nonces_peer_site_id "
        "ON federation_signature_nonces (peer_site_id)"))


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


def _add_progress_columns(connection, dialect):
    """委托账本的执行进度列（可重复执行）。"""
    int_type = "INTEGER" if dialect == "sqlite" else "INT"
    cols = (
        ("progress_percent", f"{int_type} NOT NULL DEFAULT 0"),
        ("progress_note", "VARCHAR(500)"),
        ("progress_at", "DATETIME"),
        ("progress_count", f"{int_type} NOT NULL DEFAULT 0"),
    )
    for name, ddl in cols:
        if _column_exists(connection, "federation_delegations", name):
            print(f"⏭️  federation_delegations.{name} 已存在")
            continue
        print(f"➕ 添加列 federation_delegations.{name} ...")
        connection.execute(db.text(
            f"ALTER TABLE federation_delegations ADD COLUMN {name} {ddl}"))


def upgrade(connection):
    dialect = connection.dialect.name
    steps = (
        ("federation_sites", _create_sites),
        ("federation_peers", _create_peers),
        ("federation_delegations", _create_delegations),
        ("federation_signature_nonces", _create_nonces),
    )
    for table, create in steps:
        if _table_exists(connection, table):
            print(f"⏭️  表 {table} 已存在")
            continue
        print(f"➕ 创建表 {table} ...")
        create(connection, dialect)
    if _table_exists(connection, "federation_delegations"):
        _add_progress_columns(connection, dialect)
    print("✅ 站点联邦表迁移完成")


def downgrade(connection):
    for table in ("federation_signature_nonces", "federation_delegations",
                  "federation_peers", "federation_sites"):
        if _table_exists(connection, table):
            print(f"🗑️  删除表 {table} ...")
            connection.execute(db.text(f"DROP TABLE {table}"))
    print("✅ 站点联邦表已删除")
