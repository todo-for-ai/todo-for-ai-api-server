"""对端执行侧：接收委托建本地任务、跑完回传结果、手动补推。"""

import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from models import (
    db,
    FederationPeer,
    FederationPeerStatus,
    Task,
    TaskStatus,
)
from ._common import FederationError
from .delegations import record_delegation_result
from .transport import CalledSiteResponse, call_peer




def cancel_local_task_for_delegation(delegation_id: str, reason: str = '') -> Optional[dict]:
    """发起方撤回委托 → 对端把对应本地任务停掉。

    跨站委托撤回如果不传播，对端会继续把任务跑完（浪费算力，还会把结果回传
    给一个已经撤回的委托）。这里：
    - 找到标签里带 delegation_id 的本地任务；
    - 已终态的不动（幂等）；
    - 否则置 CANCELLED 并释放租约/分配，让它的 Agent 停下来。
    """
    task = _find_delegation_task(delegation_id)
    if not task:
        return None
    terminal = task.status in (TaskStatus.DONE, TaskStatus.CANCELLED)
    if not terminal:
        task.status = TaskStatus.CANCELLED
        task.feedback_content = f'对端撤回委托：{reason}' if reason else '对端撤回委托'
        # 释放仍在执行的 assignment，Agent 才不会继续跑
        try:
            from models import TaskAssignment, TaskAssignmentState
            for assignment in TaskAssignment.query.filter(
                    TaskAssignment.task_id == task.id,
                    TaskAssignment.state.in_((TaskAssignmentState.ASSIGNED,
                                              TaskAssignmentState.CLAIMED,
                                              TaskAssignmentState.IN_PROGRESS),
                    )).all():
                assignment.state = TaskAssignmentState.CANCELLED
                assignment.completed_at = datetime.utcnow()
        except Exception:  # noqa: BLE001 — 释放失败不影响撤销本身
            pass
    db.session.commit()
    return {'task_id': task.id, 'status': task.status.value, 'already_terminal': terminal}


def create_local_task_for_delegation(peer: FederationPeer, body: dict,
                                     workspace_id: Optional[int] = None) -> Tuple[Task, bool]:

    """对端接收委托后本地建任务（幂等：delegation_id 已建过则不重复）。

    任务条目带上 federation 标签与来源 site，供对端自己的调度、看板、
    审计使用；任务完成后由对端 Agent 正常 commit，结果经 federation 路由回传。
    返回 (task, created)。
    """
    delegation_id = str(body.get('delegation_id') or '').strip()
    if not delegation_id:
        raise FederationError('delegation_id is required')
    title = str(body.get('title') or 'Federated task')[:500]
    existing = _find_delegation_task(delegation_id)
    if existing:
        return existing, False

    project_id = body.get('project_id') or (workspace_id and _default_project_id(workspace_id))
    if not project_id:
        # tasks.project_id 是 NOT NULL：对端没有可用项目时直接建会 IntegrityError 500。
        # 明确拒绝并告诉发起方下一步该做什么（对方需要先建一个项目）。
        raise FederationError(
            'Receiver has no project to host the delegated task; '
            'create a project (or set FEDERATION_DEFAULT_WORKSPACE_ID to a workspace with one) '
            'on the receiving site before delegating', 409)
    task = Task(
        title=title,
        content=json.dumps({
            'prompt': body.get('instructions') or '',
            'federation': {
                'delegation_id': delegation_id,
                'from_site_id': body.get('from_site_id'),
                'payload': body.get('payload') or {},
            },
        }, ensure_ascii=False),
        project_id=project_id,
        owner_id=None,
        is_ai_task=True,
        status=TaskStatus.TODO,
        tags=_federation_tags(delegation_id, body.get('from_site_id') or ''),
        dod=body.get('dod') or [],
        placement=body.get('placement') or {},
        required_capabilities=body.get('required_capabilities') or [],
        created_by=f'federation:{body.get("from_site_id")}',
    )
    db.session.add(task)
    db.session.commit()
    return task, True


def _federation_tags(delegation_id: str, from_site_id: str = '') -> List[str]:
    """跨站任务的标签约定：``federation`` + 委托 ID (+ ``fed:<来源站点>``)。

    标签随任务全生命周期稳定（commit 只改 content 不改 tags），所以来源站点
    放在这里而不是只写进 content——否则 Agent 一提交、content 被重写为 Markdown
    文档，结果回传就找不到发起方站点（实测踩过）。
    """
    tags = ['federation', delegation_id]
    if from_site_id:
        tags.append(f'fed:{from_site_id}')
    return tags


def _find_delegation_task(delegation_id: str) -> Optional[Task]:
    # 先用 created_by 前缀收窄（所有跨站任务的 created_by 都是 federation:<site>），
    # 再在 Python 端按 tags 精确比对——SQLite 下 JSON contains 不可靠，且全表
    # 扫描会随任务量增长退化。
    rows = Task.query.filter(Task.created_by.like('federation:%')).all()
    for task in rows:
        raw_tags = task.tags or []
        if delegation_id in raw_tags:
            return task
    return None


def _default_project_id(workspace_id: int) -> Optional[int]:
    from models import Project
    project = Project.query.filter_by(organization_id=workspace_id).order_by(Project.id.asc()).first()
    return project.id if project else None


def callback_delegation_result(peer: FederationPeer, delegation_id: str, status: str,
                               outcome: dict, local_task_id: Optional[int] = None) -> CalledSiteResponse:
    """对端跑完把结果送回发起方（签名出站）。"""
    body = {
        'delegation_id': delegation_id,
        'status': status,
        'outcome': outcome or {},
    }
    if local_task_id:
        body['local_task_id'] = int(local_task_id)
    return call_peer(peer, 'POST',
                     f'/todo-for-ai/api/v1/federation/delegations/{delegation_id}/result',
                     body)


def report_progress_to_origin(task, percent: int, note: str = '') -> Optional[Dict[str, Any]]:
    """对端：把跨站任务的执行进度签名送回发起方（非终态）。"""
    origin = federation_origin_for_task(task)
    if not origin or not origin.get('from_site_id'):
        return None
    peer = FederationPeer.query.filter_by(peer_site_id=origin['from_site_id']).first()
    if not peer or peer.status != FederationPeerStatus.ACTIVE:
        return None
    try:
        result = call_peer(
            peer, 'POST',
            f"/todo-for-ai/api/v1/federation/delegations/{origin['delegation_id']}/progress",
            {'percent': int(percent), 'note': note})
    except Exception:  # noqa: BLE001 — 进度回传失败不影响本地执行
        return None
    return {'reported': bool(result.ok), 'delegation_id': origin['delegation_id'],
            'percent': int(percent)}


def federation_origin_for_task(task) -> Optional[Dict[str, str]]:
    """取出跨站来源（delegation_id + from_site_id）；非跨站任务返回 None。

    标签约定 ``['federation', <delegation_id>, 'fed:<from_site_id>']``；
    旧任务没有第三段时回退到 content JSON 的 federation.from_site_id。
    """
    tags = task.tags if isinstance(task.tags, list) else []
    if 'federation' not in tags:
        return None
    delegation_id = next(
        (t for t in tags if isinstance(t, str) and t not in ('federation',)
         and not t.startswith('fed:')), None)
    from_site_id = next(
        (t[len('fed:'):] for t in tags
         if isinstance(t, str) and t.startswith('fed:')), None)
    if not from_site_id:
        try:
            content = json.loads(task.content) if task.content else {}
            if isinstance(content, dict):
                from_site_id = (content.get('federation') or {}).get('from_site_id')
        except Exception:  # noqa: BLE001 — content 已被 commit 重写为 Markdown 时回退失败
            from_site_id = None
    if not delegation_id:
        return None
    return {'delegation_id': delegation_id, 'from_site_id': from_site_id or ''}


def notify_origin_after_commit(task, status: str, outcome: Dict[str, Any],
                               agent=None) -> Optional[Dict[str, Any]]:
    """跨站任务提交终态后把结果签名送回发起方；非跨站任务零开销返回 None。

    失败不阻断本地提交：结果保留在本任务内容里，发起方可经 retry/人工兜底。
    """
    origin = federation_origin_for_task(task)
    if not origin:
        return None
    from_site_id = origin.get('from_site_id')
    if not from_site_id:
        return {'notified': False, 'reason': 'ORIGIN_SITE_UNKNOWN',
                'delegation_id': origin['delegation_id']}

    peer = FederationPeer.query.filter_by(peer_site_id=from_site_id).first()
    if not peer:
        return {'notified': False, 'reason': 'ORIGIN_PEER_NOT_PAIRED',
                'delegation_id': origin['delegation_id']}

    payload = dict(outcome or {})
    if agent is not None:
        payload.setdefault('agent_name', getattr(agent, 'name', None))
        payload.setdefault('agent_id', getattr(agent, 'id', None))
    try:
        result = callback_delegation_result(peer, origin['delegation_id'], status, payload,
                                            local_task_id=task.id)
    except FederationError as e:
        return {'notified': False, 'reason': 'CALLBACK_FAILED', 'error': e.message,
                'delegation_id': origin['delegation_id']}
    return {
        'notified': bool(result.ok),
        'delegation_id': origin['delegation_id'],
        'origin_site_id': from_site_id,
        'status': status,
        **({} if result.ok else {'reason': 'CALLBACK_FAILED',
                                 'error': result.error or result.status}),
    }


def resend_origin_result(peer_site_id: str, delegation_id: str,
                         status: str = 'succeeded',
                         outcome: Optional[Dict[str, Any]] = None,
                         local_task_id: Optional[int] = None) -> Dict[str, Any]:
    """对端手动补推结果（发起方侧处理）。

    两端网络短暂中断时，本机任务已完成、自动回调却失败，发起方账本一直停在
    dispatched/accepted。对端可经 `/federation/inbound/resend` 再送一次——
    发起方这里收到后按与自动回调**完全一致**的语义落账本（幂等，
    终态已到则原样返回）。

    注意方向：这是「入站」入口，发起方只在本机落账，不向外发请求。
    """
    row = record_delegation_result(
        peer_site_id=peer_site_id,
        delegation_id=delegation_id,
        status=status,
        outcome=outcome,
    )
    return {
        'delivered': True,
        'delegation_id': delegation_id,
        'status': row.status,
        'origin_site_id': peer_site_id,
        'local_task_id': local_task_id,
    }


