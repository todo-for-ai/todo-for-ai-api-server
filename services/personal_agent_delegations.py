"""Personal Agent 任务委托：访问校验、策略执行、接受/拒绝生命周期。

委托是跨用户协作的显式同意通道：pending 只有目标用户可决策，接受时才
创建 TaskAssignment + AgentRun，并按需补建 CrossProjectAgent 授权。
"""

from datetime import datetime, timedelta

from models import (
    Agent,
    AgentRun,
    AgentRunStatus,
    AgentStatus,
    CrossProjectAgent,
    DelegationStatus,
    Notification,
    PersonalAgentDelegation,
    Project,
    ProjectMember,
    ProjectMemberStatus,
    Task,
    TaskAssignment,
    TaskAssignmentState,
    TaskEvent,
    TaskStatus,
    User,
    db,
)
from services.personal_agent_errors import (
    PersonalAgentAccessError,
    PersonalAgentError,
)

ACTIVE_ASSIGNMENT_STATES = (
    TaskAssignmentState.ASSIGNED,
    TaskAssignmentState.CLAIMED,
    TaskAssignmentState.RUNNING,
    TaskAssignmentState.WAITING_HUMAN,
    TaskAssignmentState.REVIEW,
)

DEFAULT_DELEGATION_LEASE_SECONDS = 1800

DELEGATION_POLICY_KEYS = {
    'allowed_user_ids': 'int_list',
    'blocked_user_ids': 'int_list',
    'allowed_workspace_ids': 'int_list',
    'max_pending_delegations': 'non_negative_int',
    'max_active_assignments': 'non_negative_int',
    'require_note': 'bool',
}


def _int_list(value, key):
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise PersonalAgentError(f'delegation_policy.{key} must be an array of integers')
    result = []
    for item in value:
        if isinstance(item, bool):
            raise PersonalAgentError(f'delegation_policy.{key} must contain integers')
        try:
            number = int(item)
        except (TypeError, ValueError):
            raise PersonalAgentError(f'delegation_policy.{key} must contain integers')
        if number not in result:
            result.append(number)
    return result


def normalize_delegation_policy(policy):
    """校验并规范化委托策略；未知键原样保留（向前兼容）。"""
    if policy is None:
        return None
    if not isinstance(policy, dict):
        raise PersonalAgentError('delegation_policy must be an object')

    normalized = dict(policy)
    for key, kind in DELEGATION_POLICY_KEYS.items():
        if key not in normalized:
            continue
        value = normalized[key]
        if value is None:
            normalized.pop(key)
            continue
        if kind == 'int_list':
            normalized[key] = _int_list(value, key)
        elif kind == 'non_negative_int':
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise PersonalAgentError(
                    f'delegation_policy.{key} must be a non-negative integer')
        elif kind == 'bool':
            if not isinstance(value, bool):
                raise PersonalAgentError(f'delegation_policy.{key} must be a boolean')
    return normalized


def _enforce_delegation_policy(from_profile, to_profile, note=None):
    """在创建委托前执行目标 Personal Agent 的策略。"""
    policy = to_profile.delegation_policy or {}
    if not policy:
        return

    source_user_id = int(from_profile.user_id)
    blocked = set(policy.get('blocked_user_ids') or [])
    if source_user_id in blocked:
        raise PersonalAgentAccessError('source user is blocked by the target delegation policy')

    allowed = policy.get('allowed_user_ids')
    if allowed and source_user_id not in set(allowed):
        raise PersonalAgentAccessError('source user is not in the allowed list of the target delegation policy')

    allowed_workspaces = policy.get('allowed_workspace_ids')
    if allowed_workspaces and from_profile.workspace_id not in set(allowed_workspaces):
        raise PersonalAgentAccessError('source workspace is not allowed by the target delegation policy')

    if policy.get('require_note') and not (note or '').strip():
        raise PersonalAgentError('a note is required by the target delegation policy')

    max_pending = policy.get('max_pending_delegations')
    if max_pending is not None:
        pending = PersonalAgentDelegation.query.filter_by(
            to_user_id=to_profile.user_id,
            status=DelegationStatus.PENDING,
        ).count()
        if pending >= max_pending:
            raise PersonalAgentError(
                f'target has reached max_pending_delegations ({max_pending})')

    max_active = policy.get('max_active_assignments')
    if max_active is not None:
        active = TaskAssignment.query.filter(
            TaskAssignment.agent_id == to_profile.agent_id,
            TaskAssignment.state.in_(ACTIVE_ASSIGNMENT_STATES),
        ).count()
        if active >= max_active:
            raise PersonalAgentError(
                f'target has reached max_active_assignments ({max_active})')


# ---------------------------------------------------------------------------
# 任务访问与委托
# ---------------------------------------------------------------------------

def user_accessible_task(user, task_id):
    """任务可被用户委托的前提：本人拥有项目，或是项目活跃成员。"""
    task = Task.query.filter_by(id=int(task_id)).first()
    if not task:
        return None
    project = db.session.get(Project, task.project_id) if task.project_id else None
    if project is not None:
        if project.owner_id == user.id:
            return task
        member = ProjectMember.query.filter_by(
            project_id=project.id, user_id=user.id,
            status=ProjectMemberStatus.ACTIVE,
        ).first()
        if member:
            return task
        return None
    # 无项目归属的私有任务：仅所有者可委托
    if task.owner_id == user.id:
        return task
    return None


def create_delegation(task, from_profile, to_profile, note=None) -> tuple[PersonalAgentDelegation, bool]:
    if from_profile.user_id == to_profile.user_id:
        raise PersonalAgentError('cannot delegate to your own Personal Agent')

    existing = PersonalAgentDelegation.query.filter_by(
        task_id=task.id,
        from_user_id=from_profile.user_id,
        to_user_id=to_profile.user_id,
        status=DelegationStatus.PENDING,
    ).first()
    if existing:
        return existing, False

    _enforce_delegation_policy(from_profile, to_profile, note=note)

    row = PersonalAgentDelegation(
        task_id=task.id,
        from_user_id=from_profile.user_id,
        from_agent_id=from_profile.agent_id,
        to_user_id=to_profile.user_id,
        to_agent_id=to_profile.agent_id,
        status=DelegationStatus.PENDING,
        note=(note or '').strip() or None,
        created_by=f'user:{from_profile.user_id}',
    )
    db.session.add(row)
    db.session.flush()

    # 对方显式开启自动接受：直接进入 accepted（仍需下面的项目授权逻辑），
    # 不再发“待处理”请求通知。
    if to_profile.auto_accept_delegations:
        target_user = db.session.get(User, to_profile.user_id)
        decide_delegation(row, target_user, accept=True)
        return row, True

    event = TaskEvent.record(
        task.id, 'delegation_requested', actor_type='agent',
        actor_agent_id=from_profile.agent_id,
        payload={
            'delegation_id': row.id,
            'from_user_id': from_profile.user_id,
            'to_user_id': to_profile.user_id,
            'to_agent_id': to_profile.agent_id,
            'note': row.note,
        },
    )
    db.session.add(event)

    db.session.add(Notification(
        user_id=to_profile.user_id,
        event_type='personal_agent.delegation_requested',
        task_id=task.id,
        agent_id=to_profile.agent_id,
        payload={
            'delegation_id': row.id,
            'task': {'id': task.id, 'title': task.title},
            'from_user_id': from_profile.user_id,
            'from_agent': {'id': from_profile.agent_id,
                           'name': from_profile.agent.name if from_profile.agent else None},
            'note': row.note,
        },
    ))
    db.session.commit()
    return row, True


def _ensure_cross_project_access(task, agent, authorized_by_user_id):
    """接受外部委托时为受托 Agent 补建项目授权（幂等）。"""
    project = db.session.get(Project, task.project_id) if task.project_id else None
    if project is None or project.owner_id == agent.owner_id:
        return None
    active = CrossProjectAgent.query.filter_by(
        agent_id=agent.id, project_id=project.id, is_active=True,
    ).first()
    if active:
        return active
    auth = CrossProjectAgent(
        agent_id=agent.id,
        project_id=project.id,
        authorized_by=authorized_by_user_id,
        role_in_project='contributor',
        is_active=True,
        created_by=f'user:{authorized_by_user_id}',
    )
    db.session.add(auth)
    db.session.flush()
    return auth


def _create_assignment(task, agent, delegator_user, metadata=None):
    now = datetime.utcnow()
    assignment = TaskAssignment(
        task_id=task.id,
        agent_id=agent.id,
        assigned_by_user_id=delegator_user.id if delegator_user else None,
        state=TaskAssignmentState.CLAIMED,
        lease_expires_at=now + timedelta(seconds=DEFAULT_DELEGATION_LEASE_SECONDS),
        claimed_at=now,
        last_heartbeat_at=now,
        progress_rate=0,
        created_by=f'user:{delegator_user.id}' if delegator_user else 'system',
    )
    db.session.add(assignment)
    db.session.flush()

    run = AgentRun(
        task_id=task.id,
        agent_id=agent.id,
        assignment_id=assignment.id,
        status=AgentRunStatus.RUNNING,
        started_at=now,
        input_snapshot={
            'task': {'id': task.id, 'title': task.title, 'content': task.content},
            'mode': 'personal_agent_delegation',
        },
        run_metadata=metadata or {},
        created_by=f'user:{delegator_user.id}' if delegator_user else 'system',
    )
    db.session.add(run)
    db.session.flush()

    agent.last_seen_at = now
    if agent.status == AgentStatus.OFFLINE:
        agent.status = AgentStatus.ACTIVE
    if task.status == TaskStatus.TODO:
        task.status = TaskStatus.IN_PROGRESS
    return assignment, run


def decide_delegation(delegation, actor_user, accept: bool, note=None):
    """受托方接受/拒绝委托。返回 (delegation, assignment|None)。"""
    if delegation.status != DelegationStatus.PENDING:
        raise PersonalAgentError('delegation is not pending')
    if actor_user.id != delegation.to_user_id:
        raise PersonalAgentAccessError('only the target user can decide this delegation')

    task = db.session.get(Task, delegation.task_id)
    if task is None:
        raise PersonalAgentError('task no longer exists')

    now = datetime.utcnow()
    assignment = None
    if accept:
        target_agent = db.session.get(Agent, delegation.to_agent_id)
        if target_agent is None or target_agent.status != AgentStatus.ACTIVE:
            raise PersonalAgentError('target Personal Agent is not active')

        delegator = db.session.get(User, delegation.from_user_id)
        _ensure_cross_project_access(task, target_agent, actor_user.id)
        assignment, run = _create_assignment(
            task, target_agent, delegator,
            metadata={
                'delegation_id': delegation.id,
                'accepted_by_user_id': actor_user.id,
                'decision_note': (note or '').strip() or None,
            },
        )
        delegation.status = DelegationStatus.ACCEPTED
        delegation.assignment_id = assignment.id
        delegation.decided_at = now

        db.session.add(TaskEvent.record(
            task.id, 'delegation_accepted', actor_type='agent',
            actor_agent_id=delegation.to_agent_id,
            payload={
                'delegation_id': delegation.id,
                'assignment_id': assignment.id,
                'run_id': run.id,
                'to_user_id': delegation.to_user_id,
                'note': (note or '').strip() or None,
            },
        ))
        db.session.add(Notification(
            user_id=delegation.from_user_id,
            event_type='personal_agent.delegation_accepted',
            task_id=task.id,
            agent_id=delegation.to_agent_id,
            payload={
                'delegation_id': delegation.id,
                'assignment_id': assignment.id,
                'accepted_by_user_id': actor_user.id,
            },
        ))
    else:
        delegation.status = DelegationStatus.DECLINED
        delegation.decided_at = now
        db.session.add(TaskEvent.record(
            task.id, 'delegation_declined', actor_type='agent',
            actor_agent_id=delegation.to_agent_id,
            payload={
                'delegation_id': delegation.id,
                'note': (note or '').strip() or None,
            },
        ))
        db.session.add(Notification(
            user_id=delegation.from_user_id,
            event_type='personal_agent.delegation_declined',
            task_id=task.id,
            agent_id=delegation.to_agent_id,
            payload={'delegation_id': delegation.id,
                     'note': (note or '').strip() or None},
        ))

    db.session.commit()
    return delegation, assignment


def cancel_delegation(delegation, actor_user):
    if delegation.status != DelegationStatus.PENDING:
        raise PersonalAgentError('delegation is not pending')
    if actor_user.id != delegation.from_user_id:
        raise PersonalAgentAccessError('only the delegating user can cancel')
    delegation.status = DelegationStatus.CANCELLED
    delegation.decided_at = datetime.utcnow()
    db.session.commit()
    return delegation


def list_delegations(user, direction='incoming', status=None, page=1, per_page=20):
    query = PersonalAgentDelegation.query
    if direction == 'outgoing':
        query = query.filter_by(from_user_id=user.id)
    else:
        query = query.filter_by(to_user_id=user.id)
    if status:
        if status not in DelegationStatus.ALL:
            raise PersonalAgentError(f'unknown status: {status}')
        query = query.filter_by(status=status)

    page = max(1, int(page or 1))
    per_page = max(1, min(int(per_page or 20), 100))
    total = query.count()
    rows = query.order_by(PersonalAgentDelegation.created_at.desc()) \
        .offset((page - 1) * per_page).limit(per_page).all()
    return {
        'items': [row.to_dict() for row in rows],
        'pagination': {
            'page': page,
            'per_page': per_page,
            'total': total,
            'has_prev': page > 1,
            'has_next': page * per_page < total,
        },
    }


def get_delegation(delegation_id: int) -> PersonalAgentDelegation | None:
    return db.session.get(PersonalAgentDelegation, int(delegation_id))
