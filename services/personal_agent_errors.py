"""兼容薄壳：错误类型已迁到独立包 ``personal_agent.contracts``。"""

from personal_agent.contracts import (  # noqa: F401
    ErrorCode,
    PersonalAgentAccessError,
    PersonalAgentError,
)

__all__ = ['ErrorCode', 'PersonalAgentAccessError', 'PersonalAgentError']
