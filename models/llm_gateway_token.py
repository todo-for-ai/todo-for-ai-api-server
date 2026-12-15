"""LLM 网关访问凭据（BUDGET_CONTROL_DESIGN §3.5.1 metered）

派发任务时签发一枚**单任务绑定的短期凭据**，替换掉上游 key：

- 凭据只映射到 ``(workspace_id, task_id, attempt_id)``，不含任何上游密钥；
- 网关按凭据做计量与切断，Agent 进程拿不到上游 key，也拿不到第二跳网络；
- 过期/任务结束时由平台撤销（或自然过期），不复用。

与 ``AgentSecretGrant`` 的区别：那个是 Agent 间交接敏感材料，这个是给 LLM
流量做「身份证」，生命周期与单次 attempt 对齐，不需要审批/链式语义。
"""

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import Column, String, Integer, BigInteger, DateTime, Boolean

from .base import BaseModel, db


class LlmGatewayToken(BaseModel):
    __tablename__ = 'llm_gateway_tokens'

    token_hash = Column(String(64), nullable=False, unique=True, index=True, comment='凭据哈希（明文只下发一次）')
    token_prefix = Column(String(16), nullable=False, default='', comment='前缀（排查用，不含密钥）')
    workspace_id = Column(Integer, nullable=False, index=True, comment='工作区ID')
    task_id = Column(BigInteger, nullable=False, index=True, comment='任务ID')
    attempt_id = Column(String(64), nullable=False, default='', comment='Attempt ID')
    agent_id = Column(Integer, nullable=True, index=True, comment='Agent ID')

    expires_at = Column(DateTime, nullable=False, index=True, comment='过期时间')
    revoked_at = Column(DateTime, nullable=True, comment='撤销时间')
    is_active = Column(Boolean, nullable=False, default=True, index=True, comment='是否可用')
    last_used_at = Column(DateTime, nullable=True, comment='最近使用时间')

    @classmethod
    def issue(cls, *, workspace_id: int, task_id: int, attempt_id: str = '',
              agent_id: int = None, ttl_seconds: int = 3600):
        """签发凭据，返回 (row, raw_token)。明文只返回一次，库里只存哈希。"""
        raw = f"lgw_{secrets.token_urlsafe(32)}"
        row = cls(
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            token_prefix=raw[:12],
            workspace_id=int(workspace_id),
            task_id=int(task_id),
            attempt_id=str(attempt_id or ''),
            agent_id=int(agent_id) if agent_id else None,
            expires_at=datetime.utcnow() + timedelta(seconds=max(60, int(ttl_seconds))),
            is_active=True,
        )
        return row, raw

    @classmethod
    def verify(cls, raw_token: str):
        """校验凭据；返回 row 或 None（未过期、未撤销、激活）。"""
        if not raw_token:
            return None
        row = cls.query.filter_by(
            token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
            is_active=True,
        ).first()
        if row is None or row.revoked_at is not None:
            return None
        if row.expires_at <= datetime.utcnow():
            return None
        return row

    def revoke(self):
        self.is_active = False
        self.revoked_at = datetime.utcnow()
        db.session.add(self)
        db.session.commit()
