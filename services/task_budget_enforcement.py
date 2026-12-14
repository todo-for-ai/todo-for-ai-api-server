"""任务预算的平台兜底（BUDGET_CONTROL_DESIGN §3.3）

第一层 prompt、第二层本地硬闸都会失效或被绕过，平台必须有一层**与引擎无关**的
最终判定。本模块提供三件事：

1. ``evaluate(task)``：按编译预算判定是否超支/未达下限（读 DB 聚合，幂等纯读）；
2. ``raise_task_budget_exceeded(...)``：超支时写 ``interaction_request`` 审批事件
   （复用 quota_guard 的队列模式），同任务同维度幂等一次；
3. ``lease_signal(task)``：租约续约响应里下发给 daemon 的停机信号，
   daemon 看到后置 cancel_event（复用已验证的取消链路），不依赖 WS 在线。

口径与 task_budget_service 一致：``billable = input+output``（不含 cache_read）。
"""

import uuid
from datetime import datetime
from typing import Any, Dict, Optional

from models import AgentTaskEvent, db

INTERACTION_REQUEST_EVENT_TYPE = 'interaction_request'
BUDGET_EXCEEDED_INTERACTION = 'budget_exceeded'


def evaluate(task, *, now=None) -> Dict[str, Any]:
    """读库聚合后编译任务预算（纯读，不写事件）。"""
    from .task_budget_compiler import compile_for_task
    return compile_for_task(task, now=now)


def _has_pending_event(task_id: int) -> bool:
    """同任务是否已有未决的超支事件（幂等：一次超支只打扰人一次）。"""
    rows = (
        AgentTaskEvent.query
        .filter(
            AgentTaskEvent.task_id == int(task_id),
            AgentTaskEvent.event_type == INTERACTION_REQUEST_EVENT_TYPE,
        )
        .order_by(AgentTaskEvent.id.desc())
        .limit(50)
        .all()
    )
    for row in rows:
        payload = row.payload or {}
        if payload.get('interaction_type') == BUDGET_EXCEEDED_INTERACTION \
                and payload.get('status') == 'pending_approval':
            return True
    return False


def raise_task_budget_exceeded(task, agent=None, *, compiled=None,
                               reason: str = '') -> Optional[Dict[str, Any]]:
    """写超支审批事件（幂等）。返回事件载荷或 None（已报过/无需报）。

    与作用域预算 ``raise_budget_exceeded`` 的区别：那个决定「停止派发」，
    这个决定「本任务这次执行已经超支，要不要追加额度/收尾」。
    """
    compiled = compiled or evaluate(task)
    if not compiled.get('overrun'):
        return None
    task_id = int(task.id)
    if _has_pending_event(task_id):
        return None
    workspace_id = None
    project = getattr(task, 'project', None)
    if project is not None:
        workspace_id = getattr(project, 'organization_id', None)
    if workspace_id is None:
        return None

    interaction_id = f"tbgt-{uuid.uuid4().hex[:12]}"
    now = datetime.utcnow()
    over = [dim for dim in compiled.get('overrun_dimensions') or []]
    payload = {
        'interaction_id': interaction_id,
        'interaction_type': BUDGET_EXCEEDED_INTERACTION,
        'status': 'pending_approval',
        'task_id': task_id,
        'governance': {'requires_approval': True, 'risk_tier': 'high'},
        'budget': {
            'limits': compiled.get('limits'),
            'used': compiled.get('used'),
            'overrun_dimensions': over,
            'on_overrun': compiled.get('on_overrun'),
            'enforcement': compiled.get('enforcement'),
        },
        'context': {
            'agent_id': getattr(agent, 'id', None),
            'attempt_id': getattr(agent, '_attempt_id', None),
            'reason': (reason or '')[:500],
        },
        'requested_at': now.isoformat(),
    }
    db.session.add(AgentTaskEvent(
        task_id=task_id,
        attempt_id='',
        agent_id=getattr(agent, 'id', None),
        workspace_id=int(workspace_id),
        event_type=INTERACTION_REQUEST_EVENT_TYPE,
        seq=1,
        event_timestamp=now,
        payload=payload,
        message=(f"task budget exceeded {interaction_id} "
                 f"{'/'.join(over) or 'unknown'} used={compiled.get('used')}"),
        created_by='system:task-budget',
    ))
    return {'interaction_id': interaction_id, 'payload': payload}


def ack_recorded(task) -> bool:
    """该任务是否已有超支确认（ack_task_overrun 落的事件）。"""
    rows = (
        AgentTaskEvent.query
        .filter(
            AgentTaskEvent.task_id == int(task.id),
            AgentTaskEvent.event_type == 'interaction_approval',
        )
        .order_by(AgentTaskEvent.id.desc())
        .limit(20)
        .all()
    )
    for row in rows:
        payload = row.payload or {}
        if payload.get('interaction_type') == 'budget_overrun_ack' \
                and payload.get('status') == 'acknowledged':
            return True
    return False


def done_gate(task) -> Optional[Dict[str, Any]]:
    """完成门（BUDGET_CONTROL_DESIGN §3.3 c）：超支且策略 ask 时必须先 ack。

    为什么必须有：本地硬闸按「工具调用」判定，单次推理本身的开销（超长 prompt /
    大上下文）它看不到；续约信号 30 秒一轮，极短任务也赶不上。LIVE 实测出现过
    「token 上限 300、实际 19,243 tokens 却标记 DONE」——这就是设计里明令禁止的
    「静默超支」。完成门是最后一道，保证超支至少被人看见。

    返回 None 表示放行；否则返回 ``{'requires_ack': True, 'budget': {...}}``。
    策略为 report 时只写审批事件（幂等）不阻断；stop/ask 时要求 ack。
    """
    compiled = evaluate(task)
    if not compiled.get('overrun'):
        return None
    if str(compiled.get('on_overrun') or 'report') == 'report':
        raise_task_budget_exceeded(task, compiled=compiled,
                                   reason='task completed over budget')
        return None
    if ack_recorded(task):
        return None
    # 阻断的同时把「超出预算」落进审批队列：只返回 409 而不留事件，
    # 人那边看不到任何东西，等于把超支变成了一个新的静默。
    raise_task_budget_exceeded(task, compiled=compiled,
                               reason='task reached done while over budget')
    return {
        'requires_ack': True,
        'code': 'BUDGET_ACK_REQUIRED',
        'on_overrun': compiled.get('on_overrun'),
        'budget': {
            'limits': compiled.get('limits'),
            'used': compiled.get('used'),
            'overrun_dimensions': compiled.get('overrun_dimensions'),
            'enforcement': compiled.get('enforcement'),
        },
        'hint': '任务已超出预算且策略为 stop/ask：先调用 ack_task_overrun 确认知悉，'
                '再标记完成；或由人追加额度。',
    }


def lease_signal(task) -> Optional[Dict[str, Any]]:
    """租约续约时下发给 daemon 的预算信号（daemon 据此停子进程）。

    只在超支且策略为 stop/ask 时下发；report 策略只报不拦（平台不替人做取消
    决定，但 hook/CLI 参数已经按上限停过一遍）。
    """
    try:
        compiled = evaluate(task)
    except Exception:  # noqa: BLE001 - 续约不应因预算聚合失败而失败
        return None
    if not compiled.get('overrun'):
        return None
    if compiled.get('on_overrun') not in ('stop', 'ask'):
        return None
    return {
        'overrun': True,
        'on_overrun': compiled.get('on_overrun'),
        'dimensions': compiled.get('overrun_dimensions'),
        'used': compiled.get('used'),
        'limits': compiled.get('limits'),
        'enforcement': compiled.get('enforcement'),
    }
