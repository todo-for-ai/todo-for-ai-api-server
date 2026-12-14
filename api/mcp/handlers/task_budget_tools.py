"""MCP 任务预算工具：查询、回报与超支确认（BUDGET_CONTROL_DESIGN §2.4 / §3.3）。

``ack_task_overrun`` 是 done 门的一部分：超支且策略为 ask 时，Agent 必须先显式
确认（可附说明），平台才放行完成——把「超支了但没人知道」变成「超支了且有人签字」。
"""

from datetime import datetime

from flask import g

from models import AgentTaskEvent, Task, db

from ..shared import validate_integer
from .task_tools import _task_access_error

BUDGET_ACK_INTERACTION = 'budget_overrun_ack'


def get_task_budget(arguments):
    """查询任务级预算现状（目标额度 + 已用/剩余/是否超支）。"""
    task_id = arguments.get('task_id')
    if not task_id:
        return {'error': 'task_id is required'}
    try:
        task_id = validate_integer(task_id, 'task_id')
    except ValueError as e:
        return {'error': str(e)}

    task = Task.query.get(task_id)
    if not task:
        return {'error': f'Task with ID {task_id} not found'}
    access_error = _task_access_error(task)
    if access_error:
        return access_error

    from services.task_budget_service import get_task_budget_status
    status = get_task_budget_status(task)
    status['task_id'] = task.id
    return status


def report_task_budget(arguments):
    """回报本次执行的预算用量（累计到任务；超支会被标记）。

    tokens_used / seconds_used 是**本次**消耗，平台负责累加；
    cost_usd / turns_used 可选，供引擎能给出真实成本/回合数时上报。
    """
    task_id = arguments.get('task_id')
    tokens_used = arguments.get('tokens_used')
    seconds_used = arguments.get('seconds_used')
    note = arguments.get('note')

    if not task_id:
        return {'error': 'task_id is required'}
    try:
        task_id = validate_integer(task_id, 'task_id')
    except ValueError as e:
        return {'error': str(e)}
    try:
        tokens_used = int(tokens_used or 0)
        seconds_used = int(seconds_used or 0)
        turns_used = int(arguments.get('turns_used') or 0)
    except (TypeError, ValueError):
        return {'error': 'tokens_used, seconds_used and turns_used must be integers'}
    if tokens_used < 0 or seconds_used < 0 or turns_used < 0:
        return {'error': 'tokens_used, seconds_used and turns_used must be non-negative'}

    cost_usd = arguments.get('cost_usd')
    if cost_usd is not None:
        try:
            cost_usd = float(cost_usd)
        except (TypeError, ValueError):
            return {'error': 'cost_usd must be a number'}
        if cost_usd < 0:
            return {'error': 'cost_usd must be non-negative'}

    task = Task.query.get(task_id)
    if not task:
        return {'error': f'Task with ID {task_id} not found'}
    access_error = _task_access_error(task)
    if access_error:
        return access_error

    from services.task_budget_service import record_budget_report
    from ...agent_common import write_agent_audit
    status = record_budget_report(
        task, g.current_user, tokens_used, seconds_used,
        note=(str(note)[:500] if note else None),
        cost_usd=cost_usd or 0.0, turns=turns_used,
    )
    audit = status.pop('audit', None)
    if audit:
        write_agent_audit(**audit)
    db.session.commit()
    status['task_id'] = task.id
    return status


def ack_task_overrun(arguments):
    """超支确认：把「已超支且我已知情」写进任务时间线，供 done 门放行。

    只对确实超支的任务有意义；未超支时返回 no-op（幂等，不打扰）。
    """
    task_id = arguments.get('task_id')
    note = arguments.get('note')
    if not task_id:
        return {'error': 'task_id is required'}
    try:
        task_id = validate_integer(task_id, 'task_id')
    except ValueError as e:
        return {'error': str(e)}

    task = Task.query.get(task_id)
    if not task:
        return {'error': f'Task with ID {task_id} not found'}
    access_error = _task_access_error(task)
    if access_error:
        return access_error

    from services.task_budget_service import get_task_budget_status
    status = get_task_budget_status(task)
    if not status.get('overrun'):
        return {'task_id': task.id, 'acknowledged': False,
                'reason': 'task is not over budget', 'budget': status}

    project = task.project
    workspace_id = getattr(project, 'organization_id', None)
    now = datetime.utcnow()
    payload = {
        'interaction_type': BUDGET_ACK_INTERACTION,
        'status': 'acknowledged',
        'task_id': task.id,
        'budget': {
            'limits': status.get('limits'),
            'used': status.get('used'),
            'overrun_dimensions': status.get('overrun_dimensions'),
            'enforcement': status.get('enforcement'),
        },
        'note': (str(note)[:500] if note else None),
        'acknowledged_by_user_id': g.current_user.id,
        'requested_at': now.isoformat(),
    }
    db.session.add(AgentTaskEvent(
        task_id=task.id,
        attempt_id='',
        agent_id=None,
        workspace_id=workspace_id,
        event_type='interaction_approval',
        seq=1,
        event_timestamp=now,
        payload=payload,
        message=f"budget overrun acknowledged by user {g.current_user.id}",
        created_by=f'user:{g.current_user.id}',
    ))
    db.session.commit()
    return {'task_id': task.id, 'acknowledged': True, 'budget': status}
