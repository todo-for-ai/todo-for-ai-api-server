"""过期租约回收：把「抢到但没人干」的任务放回 TODO。

为什么需要：`auto_assign_task` 在创建任务时就同步建 `AgentTaskAttempt + AgentTaskLease`
并把任务推进到 `IN_PROGRESS`。如果执行它的 Agent 之后掉线/崩溃/根本没在拉，
租约会一直挂到 `expires_at`，期间任务在看板上显示「在干」、实际无人推进；
而 pull 侧只有在「有新任务被拉」时才会顺手把过期租约标 inactive，于是没人拉就没人清。

reclaim_expired_leases() 做三件事（幂等、可重复调用）：
1. 把过期的 active 租约置 inactive（unique(task_id, active) 约束要求先清 inactive 行）；
2. 对应的 attempt 标 ABORTED + 结束时间；
3. 任务若已无任何活跃租约、且仍是 IN_PROGRESS，退回 TODO 并记录 TaskHistory，
   让看板与真实状态一致、也让下一次派发/pull 能准确挑到它。

由 scripts/run_agent_lease_reclaimer.py（独立进程薄壳）与 HTTP maintenance 入口共同驱动。
"""
import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def _db():
    from models import db
    return db


def _release_lease_pair(lease):
    """把一个过期 active 租约改成 inactive；已有 inactive 行则删掉它。"""
    from models import AgentTaskLease, db

    inactive_exists = AgentTaskLease.query.filter(
        AgentTaskLease.task_id == lease.task_id,
        AgentTaskLease.active.is_(False),
    ).first()
    task_id = lease.task_id
    if inactive_exists:
        db.session.delete(lease)
    else:
        lease.active = False
    db.session.flush()
    return task_id


def _abort_attempt(attempt_id, now):
    from models import AgentTaskAttempt, AgentTaskAttemptState

    attempt = AgentTaskAttempt.query.filter_by(attempt_id=attempt_id).first()
    if attempt is None:
        return False
    if attempt.state == AgentTaskAttemptState.ACTIVE:
        attempt.state = AgentTaskAttemptState.ABORTED
        attempt.ended_at = now
        attempt.failure_code = 'LEASE_EXPIRED'
        attempt.failure_reason = '租约到期且执行者未推进任务，任务已放回 TODO'
        return True
    return False


def _has_active_lease(task_id, now):
    from models import AgentTaskLease

    return AgentTaskLease.query.filter(
        AgentTaskLease.task_id == task_id,
        AgentTaskLease.active.is_(True),
        AgentTaskLease.expires_at > now,
    ).count() > 0


def reclaim_expired_leases(workspace_id=None, project_ids=None, limit=500, now=None):
    """回收过期租约并把无租约的 IN_PROGRESS 任务放回 TODO。

    - `workspace_id`：只处理该组织的租约（单组织运维/调试用）；
    - `project_ids`：只处理这些项目下的任务租约（HTTP maintenance 按调用者
      可见范围传入，避免普通用户触发时回收了别人组织的任务）；
    - 两者都不传 = 全局系统级回收（独立 reaper 进程用）。

    返回 {'expired_leases': n, 'aborted_attempts': n, 'released_tasks': [task_id, ...]}。
    """
    from models import AgentTaskLease, Task, TaskStatus, db

    now = now or datetime.utcnow()
    query = AgentTaskLease.query.filter(
        AgentTaskLease.active.is_(True),
        AgentTaskLease.expires_at <= now,
    )
    if workspace_id is not None:
        query = query.filter(AgentTaskLease.workspace_id == int(workspace_id))
    if project_ids is not None:
        project_ids = [int(pid) for pid in project_ids]
        if not project_ids:
            # 空范围 = 什么都不该动（不能退化成「全量回收」）
            return {'expired_leases': 0, 'aborted_attempts': 0, 'released_tasks': []}
        query = query.filter(AgentTaskLease.task_id.in_(
            db.session.query(Task.id).filter(Task.project_id.in_(project_ids))))
    leases = query.order_by(AgentTaskLease.expires_at.asc()).limit(limit).all()

    expired = 0
    aborted = 0
    touched_tasks = []
    for lease in leases:
        task_id = _release_lease_pair(lease)
        expired += 1
        if task_id not in touched_tasks:
            touched_tasks.append(task_id)
        if _abort_attempt(lease.attempt_id, now):
            aborted += 1

    released = []
    for task_id in touched_tasks:
        if _has_active_lease(task_id, now):
            continue
        task = db.session.get(Task, task_id)
        if task is None or task.status != TaskStatus.IN_PROGRESS:
            continue
        task.status = TaskStatus.TODO
        released.append(task_id)

    if expired or released:
        # 历史行与状态变更放在同一个 commit 里：先 commit 再补历史，
        # 会出现「任务已回 TODO 但历史写入失败」的不可追溯窗口。
        _log_history(released, now)
        db.session.commit()
        logger.info(
            "[LEASE_RECLAIM] expired=%s aborted_attempts=%s released_tasks=%s",
            expired, aborted, len(released),
        )
    else:
        db.session.rollback()

    return {
        'expired_leases': expired,
        'aborted_attempts': aborted,
        'released_tasks': released,
    }


def _log_history(released_task_ids, now):
    """给放回 TODO 的任务记一条历史，便于看板追溯。

    只 add 不 commit —— 由调用方与状态变更放进同一个事务提交。
    """
    if not released_task_ids:
        return
    try:
        from models import ActionType, TaskHistory
    except ImportError:  # pragma: no cover — 历史模型改名时的兜底
        return
    for task_id in released_task_ids:
        try:
            db = _db()
            db.session.add(TaskHistory(
                task_id=task_id,
                action=ActionType.STATUS_CHANGED,
                field_name='status',
                old_value='IN_PROGRESS',
                new_value='TODO',
                changed_by='system',
                comment='租约到期，任务已放回 TODO',
            ))
        except Exception:  # noqa: BLE001 — 单条历史失败不致命
            logger.exception("[LEASE_RECLAIM] history failed task=%s", task_id)

