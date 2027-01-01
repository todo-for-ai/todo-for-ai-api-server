"""migrations/add_agent_auto_run_enabled.py 的幂等测试。

思路：在一个 scratch sqlite 连接上建出只有最小列的 `agents` 表，直接调用
迁移的 upgrade()/downgrade() 各两次，验证：
1. 首次 upgrade 真的加列，且已有行默认 0（不自动干活）；
2. 第二次 upgrade 命中 `_column_exists` 守卫、不抛错（可安全重跑）；
3. downgrade 能删列，再跑一次同样安全。

不碰真实 DB：自建独立 DDL 表，与 app 的测试库无关。
"""

import importlib.util
import pathlib

import pytest


MIGRATION_PATH = (pathlib.Path(__file__).resolve().parents[3]
                  / "migrations" / "add_agent_auto_run_enabled.py")


@pytest.fixture
def migration():
    spec = importlib.util.spec_from_file_location("mig_auto_run", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scratch_conn():
    """独立的 sqlite 连接 + 最小 agents 表（带一行既有数据）。"""
    from sqlalchemy import create_engine

    engine = create_engine("sqlite:///:memory:")
    conn = engine.connect()
    conn.exec_driver_sql(
        "CREATE TABLE agents (id INTEGER PRIMARY KEY, name VARCHAR(100), runner_enabled BOOLEAN)")
    conn.exec_driver_sql("INSERT INTO agents (id, name, runner_enabled) VALUES (1, 'legacy', 1)")
    conn.commit()
    yield conn
    conn.close()
    engine.dispose()


def _columns(conn, table):
    rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
    return [r[1] for r in rows]


def test_upgrade_adds_column_with_false_default(scratch_conn, migration):
    assert migration.COLUMN not in _columns(scratch_conn, migration.TABLE)

    migration.upgrade(scratch_conn)
    scratch_conn.commit()

    assert migration.COLUMN in _columns(scratch_conn, migration.TABLE)
    # 已有数据按「不自动干活」对待，避免上线瞬间改变抢单行为
    rows = scratch_conn.exec_driver_sql(
        "SELECT id, auto_run_enabled FROM agents").fetchall()
    assert rows == [(1, 0)]


def test_upgrade_is_idempotent(scratch_conn, migration):
    migration.upgrade(scratch_conn)
    scratch_conn.commit()
    # 再跑一次：命中 _column_exists 守卫，不抛「duplicate column」之类
    migration.upgrade(scratch_conn)
    scratch_conn.commit()
    assert _columns(scratch_conn, migration.TABLE).count(migration.COLUMN) == 1


def test_downgrade_removes_column_and_is_idempotent(scratch_conn, migration):
    migration.upgrade(scratch_conn)
    scratch_conn.commit()

    migration.downgrade(scratch_conn)
    scratch_conn.commit()
    assert migration.COLUMN not in _columns(scratch_conn, migration.TABLE)

    # 已经是「没有该列」的状态，再降级一次也不能抛错
    migration.downgrade(scratch_conn)
    scratch_conn.commit()
    assert migration.COLUMN not in _columns(scratch_conn, migration.TABLE)


def test_column_exists_guard_detects_absence(scratch_conn, migration):
    assert migration._column_exists(scratch_conn, migration.TABLE, migration.COLUMN) is False
    migration.upgrade(scratch_conn)
    scratch_conn.commit()
    assert migration._column_exists(scratch_conn, migration.TABLE, migration.COLUMN) is True
