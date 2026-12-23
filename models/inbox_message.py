"""
统一站内信模型

支持任意两类通信主体之间的异步私信：真实用户（user）与 Agent（agent）。
一条消息固定一个发送 actor 与一个接收 actor，双方主体类型 + ID 存于
独立列，便于按参与方、线程与未读状态建索引。
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from .base import BaseModel


ACTOR_TYPE_USER = 'user'
ACTOR_TYPE_AGENT = 'agent'


class InboxMessage(BaseModel):
    """统一站内信（用户↔用户 / 用户↔Agent / Agent↔Agent / Agent↔用户）"""

    __tablename__ = 'inbox_messages'
    __table_args__ = (
        UniqueConstraint('idempotency_key', name='uq_inbox_messages_idempotency_key'),
        Index('ix_inbox_messages_thread_id', 'thread_key', 'id'),
        Index('ix_inbox_messages_recipient_user_read',
              'recipient_user_id', 'recipient_read_at'),
        Index('ix_inbox_messages_recipient_agent_read',
              'recipient_agent_id', 'recipient_read_at'),
    )

    sender_type = Column(String(16), nullable=False, comment='发送方主体类型: user/agent')
    sender_user_id = Column(Integer, ForeignKey('users.id'), nullable=True,
                            index=True, comment='发送方真实用户ID')
    sender_agent_id = Column(Integer, ForeignKey('agents.id'), nullable=True,
                             index=True, comment='发送方 Agent ID')

    recipient_type = Column(String(16), nullable=False, comment='接收方主体类型: user/agent')
    recipient_user_id = Column(Integer, ForeignKey('users.id'), nullable=True,
                               index=True, comment='接收方真实用户ID')
    recipient_agent_id = Column(Integer, ForeignKey('agents.id'), nullable=True,
                                index=True, comment='接收方 Agent ID')

    thread_key = Column(String(80), nullable=False, index=True,
                        comment='规范化线程键: 两个 actor key 排序后以 | 连接')
    content = Column(Text, nullable=False, comment='消息正文')
    task_id = Column(BigInteger, ForeignKey('tasks.id'), nullable=True,
                     index=True, comment='可选关联任务ID')
    extra_payload = Column(JSON, nullable=True, comment='扩展负载/元数据')
    client_message_id = Column(String(128), nullable=True,
                               comment='客户端幂等键（发送者内唯一）')
    idempotency_key = Column(String(255), nullable=True,
                             comment='服务端幂等键: sender_key:client_message_id')

    recipient_read_at = Column(DateTime, nullable=True, index=True,
                               comment='接收方已读时间（只有接收方可写）')
    recipient_archived_at = Column(DateTime, nullable=True, index=True,
                                   comment='接收方归档时间（只影响接收方视图）')

    sender_user = relationship('User', foreign_keys=[sender_user_id])
    sender_agent = relationship('Agent', foreign_keys=[sender_agent_id])
    recipient_user = relationship('User', foreign_keys=[recipient_user_id])
    recipient_agent = relationship('Agent', foreign_keys=[recipient_agent_id])
    task = relationship('Task', foreign_keys=[task_id])

    def is_read(self):
        return bool(self.recipient_read_at)

    def to_dict(self):
        data = super().to_dict()
        data['extra_payload'] = data.get('extra_payload') or {}
        data['is_read'] = bool(self.recipient_read_at)
        return data
