"""Migration: add_task_budget_v2

预算控制器 v2（docs/BUDGET_CONTROL_DESIGN.md §2.3）：
- tasks.budget            统一预算结构（max/min + 策略），与旧三列双向映射
- tasks.budget_enforcement 强制等级 metered|enforced|observed|unverified
- tasks.budget_used_cost_usd / budget_used_turns  成本与回合用量

幂等：列已存在则跳过；SQLite 不支持 DROP COLUMN，降级跳过。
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
        ("budget", "JSON" if dialect == "mysql" else "TEXT"),
        ("budget_enforcement", "VARCHAR(20)" if dialect == "mysql" else "VARCHAR(20)"),
        ("budget_used_cost_usd", "DOUBLE" if dialect == "mysql" else "REAL"),
        ("budget_used_turns", "INT" if dialect == "mysql" else "INTEGER"),
    ]
    for name, ddl in columns:
        if _column_exists(connection, "tasks", name):
            print(f"⏭️  tasks.{name} 已存在")
            continue
        print(f"➕ 添加列 tasks.{name} ...")
        connection.execute(db.text(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}"))

    # 存量数据回填：旧三列 → budget 结构（幂等，只在 budget 为空时写）
    rows = connection.execute(db.text(
        "SELECT id, token_budget, time_budget_seconds, budget_policy FROM tasks "
        "WHERE budget IS NULL AND (token_budget IS NOT NULL OR time_budget_seconds IS NOT NULL)"
    )).fetchall()
    import json as _json
    for task_id, token_budget, time_budget, policy in rows:
        try:
            parsed = _json.loads(policy) if isinstance(policy, str) and policy else (policy or {})
        except (ValueError, TypeError):
            parsed = {}
        budget = {
            'tokens_max': int(token_budget) if token_budget else None,
            'time_seconds_max': int(time_budget) if time_budget else None,
            'on_overrun': str((parsed or {}).get('on_overrun') or 'report'),
        }
        if (parsed or {}).get('note'):
            budget['note'] = str(parsed['note'])[:500]
        connection.execute(
            db.text("UPDATE tasks SET budget = :b WHERE id = :i"),
            {"b": _json.dumps(budget), "i": task_id},
        )
    if rows:
        print(f"🔁 回填 {len(rows)} 条任务预算")

    # 有任一预算的任务默认强制等级：runtime 托管视为 enforced（旧行为=软提示，
    # 这里标记为 enforced 让前端与治理看板能看见「有预算但未真正强制」的存量任务）
    connection.execute(db.text(
        "UPDATE tasks SET budget_enforcement = 'enforced' "
        "WHERE budget_enforcement IS NULL AND budget IS NOT NULL"
    ))
    print("✅ 预算控制器 v2 列迁移完成")


def downgrade(connection):
    dialect = connection.dialect.name
    for name in ("budget", "budget_enforcement", "budget_used_cost_usd", "budget_used_turns"):
        if not _column_exists(connection, "tasks", name):
            continue
        if dialect == "sqlite":
            print(f"⏭️  SQLite 不支持 DROP COLUMN，跳过 tasks.{name}")
            continue
        connection.execute(db.text(f"ALTER TABLE tasks DROP COLUMN {name}"))
    print("✅ 预算控制器 v2 列已移除")
