"""兼容薄壳：旧代码 ``from services import personal_agent as pa`` 仍可用。

个人代理的实现已迁到独立包 ``personal-agent``（契约 / 平台实现 / 内存实现 /
远程实现）。本模块不承载业务规则，只保留历史调用面：

- 模型/枚举别名（``pa.PersonalAgentProfile`` 等）→ 本平台 ORM；
- function-style 工具函数（``pa.provision(user)``、``pa.context_bundle(...)``
  ……）→ 独立包平台实现 + 「真实 User 行 → CallerContext」映射；
- 本平台认证适配（``user_caller_from_request`` / ``agent_caller_from_request``）。

**新代码请直接依赖接口**：``personal_agent.contracts.PersonalAgentService``
与 ``api.personal_agent_host.get_service()``（宿主单例，含 SSE/审计 hooks）。
"""

from __future__ import annotations

from personal_agent.contracts import (  # noqa: F401
    PersonalAgentAccessError,
    PersonalAgentError,
)
from personal_agent.platform import impl as _platform_impl
from personal_agent.platform import service as _impl

from personal_agent.contracts import CallerContext


def caller_from_user(user) -> CallerContext:
    """真实 ``User`` 行 → ``CallerContext``（services 层不 import api）。"""
    return CallerContext(user_id=int(user.id), kind='user')

# 旧代码用到的模型别名（都指向本平台的 ORM）
from models import (  # noqa: F401
    Agent,
    AgentKind,
    AgentStatus,
    DelegationStatus,
    PersonalAgentDelegation,
    PersonalAgentMessage,
    PersonalAgentProfile,
)

ALLOWED_UPDATE_FIELDS = _impl.ALLOWED_UPDATE_FIELDS
DIRECTIONS = _impl.DIRECTIONS
active_assignment_states = _impl.active_assignment_states
get_delegation = _impl.get_delegation
get_profile = _impl.get_profile
get_profile_by_agent = _impl.get_profile_by_agent
resolve_workspace_id = _impl.resolve_workspace_id
unread_message_count = _impl.unread_message_count
user_accessible_task = _impl.user_accessible_task
normalize_delegation_policy = _impl.normalize_delegation_policy
active_workspace_ids = _impl.active_workspace_ids

_SERVICE = _platform_impl.PlatformPersonalAgentService()


def get_service():
    """兼容入口：返回 services 层自己的默认实现实例。

    宿主真正使用的单例（带 SSE/审计 hooks）在 ``api.personal_agent_host``；
    services 层不得 import api 层，因此这里只暴露无 hooks 的同契约实现。
    新代码请走 ``personal_agent.contracts.PersonalAgentService``。
    """
    return _SERVICE


def _caller(user):
    return caller_from_user(user) if not hasattr(user, 'kind') else user


def provision(user, workspace_id=None):
    """返回 (ORM profile, created)；历史调用方依赖 profile 行。"""
    identity, created = _SERVICE.provision(_caller(user), workspace_id=workspace_id)
    profile = _impl.get_profile(user)
    return (profile if profile is not None else identity), created


def update_profile(profile, data):
    return _impl.update_profile(profile, data)


def context_bundle(profile, user, query=None, memory_limit=10):
    return _impl.context_bundle(profile, user, query=query,
                                memory_limit=memory_limit)


def inbox_bundle(profile, user, message_limit=20, delegation_limit=20,
                 assignment_limit=10):
    return _impl.inbox_bundle(profile, user, message_limit=message_limit,
                              delegation_limit=delegation_limit,
                              assignment_limit=assignment_limit)


def peer_rows(user, workspace_id=None, search=None, limit=50):
    return _impl.peer_rows(user, workspace_id=workspace_id, search=search,
                           limit=limit)


def list_memories(profile, query=None, kind=None, limit=50):
    return _impl.list_memories(profile, query=query, kind=kind, limit=limit)


def remember_memory(profile, title, content, kind='preference', confidence=80):
    memory, created = _impl.remember_memory(profile, title, content,
                                            kind=kind, confidence=confidence)
    return {'memory': memory, 'created': created}


def forget_memory(profile, memory_id):
    return _impl.forget_memory(profile, memory_id)


def list_messages(user, direction='incoming', peer_user_id=None,
                  task_id=None, unread_only=False, page=1, per_page=20):
    """历史调用面返回 ORM 行（``items`` 由 ``_rows`` 映射）。"""
    data = _impl.list_messages(user, direction=direction,
                               peer_user_id=peer_user_id, task_id=task_id,
                               unread_only=unread_only, page=page,
                               per_page=per_page)
    rows = data.pop('_rows', None)
    if rows is not None:
        data['items'] = [
            row.to_dict(viewer_user_id=user.id) if hasattr(row, 'to_dict') else row
            for row in rows
        ]
    return data


def mark_message_read(user, message_id):
    return _impl.mark_message_read(user, message_id)


def mark_messages_read(user, message_ids=None, peer_user_id=None,
                       mark_all=False):
    return _impl.mark_messages_read(user, message_ids=message_ids,
                                    peer_user_id=peer_user_id,
                                    mark_all=mark_all)


def send_message(from_profile, to_profile, content, task=None, metadata=None):
    return _impl.send_message(from_profile, to_profile, content,
                              task=task, metadata=metadata)


def create_delegation(task, from_profile, to_profile, note=None):
    return _impl.create_delegation(task, from_profile, to_profile, note=note)


def decide_delegation(delegation, actor_user, accept, note=None):
    return _impl.decide_delegation(delegation, actor_user, accept, note=note)


def cancel_delegation(delegation, actor_user):
    return _impl.cancel_delegation(delegation, actor_user)


def list_delegations(user, direction='incoming', status=None, page=1,
                     per_page=20):
    return _impl.list_delegations(user, direction=direction, status=status,
                                  page=page, per_page=per_page)
