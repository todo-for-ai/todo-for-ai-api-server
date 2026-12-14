"""Migration: 000039 add_task_budget_v2

迁移执行器（migrations/migrate.py）按 versions/ 下的模块名排序导入 upgrade/downgrade，
本模块只是登记薄；实际实现见 migrations/add_task_budget_v2.py。
"""

from migrations.add_task_budget_v2 import upgrade, downgrade  # noqa: F401
