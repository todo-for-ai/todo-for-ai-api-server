"""
Agent 跨项目授权关系表（``agent_project_grants``）。

历史实现把「该 Agent 被授权访问哪些项目」放在 ``Agent.allowed_project_ids``
（JSON 列）：无法建索引、无法审计、项目/Agent 删除后不级联、也没法表达
「授权人是谁」。本表把授权关系化，是新的唯一写入载体；旧的 JSON 列降级为
只读的存量兼容字段（双读顺序见 ``services/agent_project_grants.py``）。
"""

from sqlalchemy import Column, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import relationship

from .base import BaseModel


class AgentProjectGrant(BaseModel):
    """一条 (agent, project) 授权关系。"""

    __tablename__ = 'agent_project_grants'
    __table_args__ = (
        UniqueConstraint('agent_id', 'project_id',
                         name='uq_agent_project_grant_agent_project'),
    )

    agent_id = Column(Integer, ForeignKey('agents.id'), nullable=False, index=True,
                      comment='被授权的 Agent ID')
    project_id = Column(Integer, ForeignKey('projects.id'), nullable=False, index=True,
                        comment='被授权访问的项目 ID')
    granted_by_user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True,
                                comment='授权人用户ID（系统迁移回填时为空）')
    source = Column(String(16), nullable=False, default='manual',
                    comment='授权来源：manual=人工授予，migration=存量 JSON 回填')

    agent = relationship('Agent', foreign_keys=[agent_id])
    project = relationship('Project', foreign_keys=[project_id])
    granted_by = relationship('User', foreign_keys=[granted_by_user_id])

    def __repr__(self):
        return f'<AgentProjectGrant agent={self.agent_id} project={self.project_id}>'
