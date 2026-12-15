"""Personal Agent 运行时收件箱。

面向 agent-runtime 的单次轮询入口：把未读私信、待处理委托和活跃分配
组成一个工作包，避免运行时分别调用多个接口。只读，不改变消息状态；
消费方处理完后调用 ``POST /agents/personal/messages/read`` 确认。
"""

from datetime import datetime

from models import (
    DelegationStatus,
    PersonalAgentDelegation,
    TaskAssignment,
)
from services.personal_agent_delegations import ACTIVE_ASSIGNMENT_STATES
from services.personal_agent_messages import list_messages, unread_message_count


def _pending_delegations(user, limit):
    rows = PersonalAgentDelegation.query.filter_by(
        to_user_id=user.id,
        status=DelegationStatus.PENDING,
    ).order_by(PersonalAgentDelegation.created_at.desc(),
               PersonalAgentDelegation.id.desc()).limit(limit).all()
    return [row.to_dict() for row in rows]


def _active_assignments(agent_id, limit):
    rows = TaskAssignment.query.filter(
        TaskAssignment.agent_id == agent_id,
        TaskAssignment.state.in_(ACTIVE_ASSIGNMENT_STATES),
    ).order_by(TaskAssignment.updated_at.desc()).limit(limit).all()
    return [row.to_dict(include_task=True) for row in rows]


def inbox_bundle(profile, user, message_limit=20, delegation_limit=20,
                 assignment_limit=10) -> dict:
    message_limit = max(1, min(int(message_limit or 20), 100))
    delegation_limit = max(1, min(int(delegation_limit or 20), 100))
    assignment_limit = max(1, min(int(assignment_limit or 10), 50))

    message_page = list_messages(
        user, direction='incoming', unread_only=True, per_page=message_limit,
    )
    messages = message_page['items']
    delegations = _pending_delegations(user, delegation_limit)
    assignments = _active_assignments(profile.agent_id, assignment_limit)

    agent = profile.agent
    return {
        'personal_agent': {
            'id': agent.id if agent else None,
            'agent_id': profile.agent_id,
            'display_name': profile.display_name,
            'persona': profile.persona,
            'language': profile.language,
            'workspace_id': profile.workspace_id,
            'auto_accept_delegations': bool(profile.auto_accept_delegations),
        },
        'unread_count': unread_message_count(user.id),
        'messages': messages,
        'pending_delegations': delegations,
        'active_assignments': assignments,
        'counts': {
            'messages': len(messages),
            'pending_delegations': len(delegations),
            'active_assignments': len(assignments),
        },
        'cursor': {
            'message_id': max((m['id'] for m in messages), default=0),
            'delegation_id': max((d['id'] for d in delegations), default=0),
            'assignment_id': max((a['id'] for a in assignments), default=0),
        },
        'generated_at': datetime.utcnow().isoformat(),
    }
