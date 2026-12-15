"""
任务日志模型
"""

import enum
from sqlalchemy import Column, BigInteger, String, Text, Enum, Integer, ForeignKey
from sqlalchemy.orm import relationship, backref
from .base import BaseModel

# task_logs.id 的父引用列类型。BaseModel.id 是 Integer，而 parent_id 必须与
# tasks.id 一样支持 BIGINT：在 MySQL 上把父列钉成 BIGINT，SQLite 仍用 INTEGER
# 以满足自增主键语义。两列必须同宽，否则 MySQL 建表报 3780。
_BIGINT_PK = BigInteger().with_variant(Integer, 'sqlite')


class TaskLogActorType(enum.Enum):
    """日志记录者类型"""

    HUMAN = 'human'
    AGENT = 'agent'
    SYSTEM = 'system'


class TaskLog(BaseModel):
    """任务日志（追加写）"""

    __tablename__ = 'task_logs'

    id = Column(_BIGINT_PK, primary_key=True, autoincrement=True, comment='主键ID')
    task_id = Column(BigInteger, ForeignKey('tasks.id'), nullable=False, index=True, comment='任务ID')
    actor_type = Column(Enum(TaskLogActorType), nullable=False, comment='记录者类型')
    actor_user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True, comment='记录者用户ID')
    actor_agent_id = Column(Integer, ForeignKey('agents.id'), nullable=True, index=True, comment='记录者Agent ID')
    content = Column(Text, nullable=False, comment='日志内容')
    content_type = Column(String(32), nullable=False, default='text/markdown', comment='内容类型')
    parent_id = Column(BigInteger, ForeignKey('task_logs.id'), nullable=True, comment='父评论ID，用于线程回复')

    task = relationship('Task', foreign_keys=[task_id], back_populates='logs')
    actor_user = relationship('User', foreign_keys=[actor_user_id])
    actor_agent = relationship('Agent', foreign_keys=[actor_agent_id])
    replies = relationship('TaskLog', backref=backref('parent', remote_side=lambda: TaskLog.id), lazy='dynamic')

    def to_dict(self):
        data = super().to_dict()
        data['actor_type'] = self.actor_type.value if self.actor_type else None
        return data
