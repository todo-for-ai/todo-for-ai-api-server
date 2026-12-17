"""兼容薄壳：实现已迁到独立包 ``personal-agent``。"""

from personal_agent.contracts import PersonalAgentError  # noqa: F401
from personal_agent.platform.service import (  # noqa: F401
    DIRECTIONS,
    list_messages,
    mark_message_read,
    mark_messages_read,
    send_message,
    unread_message_count,
)

__all__ = ['DIRECTIONS', 'list_messages', 'mark_message_read',
           'mark_messages_read', 'send_message', 'unread_message_count']
