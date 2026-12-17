"""兼容薄壳：实现已迁到独立包 ``personal-agent``。

本文件保留历史模块路径，仅转发平台实现工具函数；
新代码请直接依赖接口（``personal_agent.contracts.PersonalAgentService``）。
"""

from personal_agent.contracts import (  # noqa: F401
    PersonalAgentAccessError,
    PersonalAgentError,
)
from personal_agent.platform.service import (  # noqa: F401
    ACTIVE_ASSIGNMENT_STATES,
    DEFAULT_DELEGATION_LEASE_SECONDS,
    DELEGATION_POLICY_KEYS,
    active_assignment_states,
    cancel_delegation,
    create_delegation,
    decide_delegation,
    get_delegation,
    list_delegations,
    normalize_delegation_policy,
    user_accessible_task,
)

__all__ = [
    'ACTIVE_ASSIGNMENT_STATES', 'DELEGATION_POLICY_KEYS',
    'DEFAULT_DELEGATION_LEASE_SECONDS', 'PersonalAgentAccessError',
    'PersonalAgentError', 'active_assignment_states', 'cancel_delegation',
    'create_delegation', 'decide_delegation', 'get_delegation',
    'list_delegations', 'normalize_delegation_policy', 'user_accessible_task',
]
