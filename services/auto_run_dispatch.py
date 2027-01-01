"""自动干活的统一派发门面。

为什么需要这一层：`AgentRuntimeController.auto_assign_task` 是「谁该接手这个新 todo」
的唯一决策点，但它原本只在 REST 建任务、AI 拆分、人工委派、目标循环四处被调用。
经 connector（Linear/Jira/GitLab/飞书/企微/通用 Webhook）、联邦入站、GitHub App 等
**非 REST 路径**落库的任务从来不会派发，于是「开了自动干活」的 Agent 对这类来源的
to-do 一直沉默——这正是本层要补齐的部分。

设计约束：
- 决策逻辑一行都不搬：本模块只负责「什么时候调用 + 失败怎么办」，选中哪只 Agent、
  过哪些门（范围/窗口/预算/容量/离线/额度）仍由 auto_assign_task 决定。
- 派发失败不吞掉业务：任务已经落库且已提交，派发炸了只记日志返回 None，
  调用方继续返回成功。反过来（为了派发把整笔建任务回滚）会让 webhook 重投、
  外部系统看到 500，代价比「这次没自动派活」大得多。
- 只在任务「确实是新落地且当下可派」时调用：幂等命中的既有任务、已经是终态的任务
  不重复触发（否则外部系统每次同步都会把已完成任务重新派一遍）。
"""
import logging

logger = logging.getLogger(__name__)


def dispatch_auto_run(task, *, source: str, preferred_agent_id=None):
    """就新任务的自动派发做一次尝试；永不抛出。

    返回 True/False（是否建立了 attempt+lease），便于调用方在测试里断言，
    生产代码不需要关心返回值。
    """
    if task is None:
        return False
    if not getattr(task, 'is_ai_task', False):
        return False

    from models import TaskStatus

    status = task.status
    status_value = status.value if hasattr(status, 'value') else str(status or '')
    if str(status_value).lower() not in ('todo', 'in_progress', 'review'):
        # 终态（DONE/CANCELLED）不再派发；REVIEW 允许自愈重派是既有语义，
        # 由 auto_assign_task 内部的预算门兜底，这里不额外收紧。
        return False

    # 已经有活跃租约的任务不再派：auto_assign_task 本身不检查租约，重复进入
    # 会为同一任务再建一套 attempt+lease，出现「一任务双执行者」。
    if _active_lease_count(task.id) > 0:
        return False

    try:
        from services.agent_runtime_controller import AgentRuntimeController
        before = _active_lease_count(task.id)
        AgentRuntimeController.auto_assign_task(task, preferred_agent_id=preferred_agent_id)
        return _active_lease_count(task.id) > before
    except Exception:  # noqa: BLE001 — 派发失败不得影响任务创建
        logger.warning(
            "auto_run.dispatch_failed source=%s task_id=%s",
            source, getattr(task, 'id', None), exc_info=True,
        )
        try:
            from models import db
            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def dispatch_auto_run_by_id(task_id, *, source: str):
    """按 task_id 派发（connector 等 ingest 只回传 id 的场景）。

    幂等命中的既有任务同样走这里：外部系统重新打开 issue 会把任务改回 OPEN，
    那也算「新出现的待办」。终态/已有租约的任务由 dispatch_auto_run 内部跳过。
    """
    if not task_id:
        return False
    from models import Task, db

    task = db.session.get(Task, int(task_id))
    if task is None:
        return False
    return dispatch_auto_run(task, source=source)


def _active_lease_count(task_id):
    from models import AgentTaskLease
    return AgentTaskLease.query.filter_by(task_id=task_id, active=True).count()
