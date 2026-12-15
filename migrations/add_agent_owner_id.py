"""Migration: add_agent_owner_id

把工作区/组织侧创建的 Agent 补上 owner_id（用户归属）。

背景：协作面的几乎所有查询都按 `Agent.owner_id == user.id` 过滤（Agent 列表、
能力匹配、仪表盘、经验/知识等），但 `POST /workspaces/<id>/agents`、
组织 Agent 创建、角色模板实例化三条路径只写了 creator_user_id，导致这些
Agent 创建后在自己的列表/指标里「看不见」。模型层已改为同时写 owner_id，
本迁移对存量行做一次回填：owner_id 为空时取 creator_user_id。

幂等：只更新 owner_id IS NULL 的行，可重复执行。
"""

import os  # noqa: E402
import sys  # noqa: E402

sys.path.append(os.path.dirname(os.path.abspath(__file__)) + "/..")

from models import db  # noqa: E402


def upgrade(connection):
    row = connection.execute(db.text(
        "SELECT COUNT(*) FROM agents WHERE owner_id IS NULL AND creator_user_id IS NOT NULL"
    )).first()
    pending = int(row[0]) if row else 0
    if pending == 0:
        print("⏭️  agents 无待回填 owner_id 的行")
        return

    print(f"🔄 回填 {pending} 个 Agent 的 owner_id = creator_user_id ...")
    connection.execute(db.text(
        "UPDATE agents SET owner_id = creator_user_id "
        "WHERE owner_id IS NULL AND creator_user_id IS NOT NULL"
    ))
    print("✅ agents.owner_id 回填完成")


def downgrade(connection):
    # 数据回填不做自动回滚（无法区分哪些是回填出来的）
    print("⏭️  add_agent_owner_id 为数据回填迁移，跳过回滚")
