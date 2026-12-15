"""
站点联邦模型（Site Federation）—— 跨机器 / 跨云 / 跨组织实例的任务协作。

产品场景：一家公司的平台跑在 A 机房、合作方跑在 B 云、某个 Agent 甚至跑在自己
笔记本的独立实例上。这些实例各有自己的数据库、账号与任务，但业务上需要互相
发任务、跑完回收结果。本模型把「实例 → 实例」的协作从『谁先拉到算谁的』
升级为显式的配对与委托关系。

三层：
- ``FederationSite``：本实例身份（单例行）+ 我方自己的 site_id/site_key；
- ``FederationPeer``：已配对的对端（出站）。每个对端有我方签发给它的
  ``peer_key``（它拿来出示身份），以及它给我的 ``remote_inbound_key``
  （我方调它时出示的凭据，加密存储）。方向先做单向（我方为其派活），
  状态机：pending（已创建待对端确认）→ active（互信生效）→ revoked；
- ``FederationDelegation``：一次跨站任务委托。我方（source）把一份任务快照发给
  对端（target）执行，对端跑完把结果回传到 ``results_inbox`` 或直接回调我方
  ``POST /federation/delegations/<id>/result``。终态与失败原因都留痕，
  让跨机器协作也可审计、可重试。

签名协议（services/federation_signing）：
- 每对站点各持两把凭据：``peer_key``（对端向我方出示）与
  ``remote_inbound_key``（我方对端出示）；
- 每次跨站 HTTP 请求 body 摘要 + 时间戳 + nonce 参与 HMAC-SHA256，
  对端以 **本对端专属的共享密钥** 验签，并校验时间窗与 nonce 防重放；
- 请求体不携带明文密钥，站点凭据只在配对时经一次性握手交换。
"""

from datetime import datetime

from sqlalchemy import (
    Column, String, Text, Integer, BigInteger, Boolean, DateTime, JSON,
    UniqueConstraint,
)

from .base import BaseModel


class FederationSiteStatus:
    """本实例联邦身份状态常量"""

    UNPROVISIONED = 'unprovisioned'   # 尚未生成身份
    ACTIVE = 'active'


class FederationPeerStatus:
    """对端配对状态"""

    PENDING = 'pending'   # 已创建，等对端第一次带 peer_key 来握手
    ACTIVE = 'active'     # 双向互信（我方可以派活，对端也可以回调）
    REVOKED = 'revoked'   # 人撤销/对端解除


class FederationDelegationStatus:
    """跨站委托状态"""

    DISPATCHED = 'dispatched'   # 已发出，等对端执行
    ACCEPTED = 'accepted'       # 对端已接收并开始执行
    SUCCEEDED = 'succeeded'     # 对端回报成功（含结果）
    FAILED = 'failed'           # 对端回报失败（含原因）
    REJECTED = 'rejected'       # 对端拒收（能力/放置/容量不满足）
    TIMEOUT = 'timeout'         # 我方在领取窗口内没等到结果
    CANCELLED = 'cancelled'     # 我方主动撤回


class FederationSite(BaseModel):
    """本实例的联邦身份（约定单例行 id=1）。"""

    __tablename__ = 'federation_sites'

    site_id = Column(String(64), nullable=False, unique=True, index=True,
                     comment='本实例站点标识（首次 provision 时自动生成）')
    site_name = Column(String(255), nullable=False, default='', comment='站点展示名')
    site_url = Column(String(500), comment='本实例对外可访问的 API 基址（对端回调我用）')
    # 本实例对「全网」的验签密钥：对端拿它伪造不了回调。加密存储。
    site_key_encrypted = Column(Text, comment='本实例主密钥（加密）')
    status = Column(String(32), nullable=False, default=FederationSiteStatus.UNPROVISIONED,
                    comment='unprovisioned/active')
    meta = Column(JSON, comment='站点级元信息（版本/描述/模式）')

    def __repr__(self):
        return f'<FederationSite {self.site_id}>'

    def to_dict(self, include_secret=False):
        data = super().to_dict(exclude=['site_key_encrypted'])
        data['has_site_key'] = bool(self.site_key_encrypted)
        if include_secret:
            data['site_key_encrypted'] = self.site_key_encrypted
        return data


class FederationPeer(BaseModel):
    """已配对的对端实例（出站方向）。"""

    __tablename__ = 'federation_peers'
    __table_args__ = (
        UniqueConstraint('peer_site_id', name='uq_federation_peer_site_id'),
    )

    # 对端站点标识在对端 handshake 后才自报；create_peer 时可为空 → pending
    peer_site_id = Column(String(64), nullable=True, index=True,
                          comment='对端站点标识（对端 handshake 时自报）')
    peer_name = Column(String(255), nullable=False, default='', comment='对端展示名')
    peer_url = Column(String(500), nullable=False, comment='对端 API 基址（我方出站调用）')
    workspace_id = Column(Integer, index=True, comment='归属工作区（组织ID）；多租户隔离用')
    # 我方签发给对端的凭据：对端向我方出示时用，验签时用同一把来校验
    peer_key = Column(String(128), comment='对端向我方出示的凭据（明文，需在可信环境传输）')
    # 对端给我的凭据：我方调用对端时在头里出示（加密存储，不外露）
    remote_inbound_key_encrypted = Column(Text, comment='我方访问对端时出示的凭据（加密）')
    status = Column(String(32), nullable=False, default=FederationPeerStatus.PENDING,
                    comment='pending/active/revoked')
    capabilities = Column(JSON, comment='对端自报能力（可承接的任务类型）')
    labels = Column(JSON, comment='对端自报标签（地域/机型/池）')
    last_seen_at = Column(DateTime, comment='对端最近一次成功调用/回调时间')
    meta = Column(JSON, comment='其它元信息')

    def __repr__(self):
        return f'<FederationPeer {self.peer_site_id}: {self.status}>'

    def to_dict(self, include_secret=False):
        data = super().to_dict(exclude=['peer_key', 'remote_inbound_key_encrypted'])
        data['has_peer_key'] = bool(self.peer_key)
        data['has_remote_key'] = bool(self.remote_inbound_key_encrypted)
        data['status'] = self.status or FederationPeerStatus.PENDING
        data['capabilities'] = self.capabilities or []
        data['labels'] = self.labels or {}
        data['last_seen_at'] = self.last_seen_at.isoformat() if self.last_seen_at else None
        if include_secret:
            data['peer_key'] = self.peer_key
        return data


class FederationDelegation(BaseModel):
    """一次跨站任务委托（发起方视角的账本）。"""

    __tablename__ = 'federation_delegations'

    delegation_id = Column(String(64), nullable=False, unique=True, index=True,
                           comment='委托标识（跨站唯一）')
    peer_id = Column(Integer, nullable=False, index=True, comment='目标对端（FederationPeer.id）')
    peer_site_id = Column(String(64), nullable=False, index=True, comment='对端站点标识（快照）')
    # 发起方本地任务（可为空——纯外发的一次性作业）
    local_task_id = Column(BigInteger, index=True, comment='发起方本地任务 ID（结果回填用）')
    workspace_id = Column(Integer, index=True, comment='发起方工作区（审计归属）')
    created_by_user_id = Column(Integer, comment='发起人')

    title = Column(String(500), nullable=False, comment='任务标题（快照）')
    instructions = Column(Text, comment='任务说明（Markdown 或纯文本）')
    required_capabilities = Column(JSON, comment='对端须具备的能力')
    placement = Column(JSON, comment='对端放置要求（region/labels）')
    payload = Column(JSON, comment='随任务下发的上下文（结构化）')
    dod = Column(JSON, comment='对外发任务的验证门（对端执行/回传用）')

    status = Column(String(32), nullable=False, default=FederationDelegationStatus.DISPATCHED,
                    comment='dispatched/accepted/succeeded/failed/rejected/timeout/cancelled')
    outcome = Column(JSON, comment='对端回报的结果载荷（null 时按空对象处理）')
    # 说明：默认值不设成 {} 是为了不出 NULL/{} 两套语义；to_dict 统一归一化。

    # 执行进度回报（对端 Agent 定期上报）：跨站任务是黑盒时发起方无从判断
    # 「对端到底动没动手」。这三个字段把中间态暴露给发起方。
    progress_percent = Column(Integer, default=0, nullable=False,
                              comment='对端上报的完成百分比 0-100')
    progress_note = Column(String(500), comment='进度说明（对端 Agent 的一句话状态）')
    progress_at = Column(DateTime, comment='最近一次进度回报时间')
    progress_count = Column(Integer, default=0, nullable=False, comment='进度回报次数')

    dispatched_at = Column(DateTime, comment='发出时间')
    accepted_at = Column(DateTime, comment='对端接收时间')
    finished_at = Column(DateTime, comment='终态时间')
    expires_at = Column(DateTime, comment='领取/执行窗口（过期可判 timeout）')
    attempts = Column(Integer, default=0, nullable=False, comment='现网重试次数')

    def __repr__(self):
        return f'<FederationDelegation {self.delegation_id}: {self.status}>'

    def to_dict(self):
        data = super().to_dict()
        data['status'] = self.status or FederationDelegationStatus.DISPATCHED
        data['required_capabilities'] = self.required_capabilities or []
        data['placement'] = self.placement or {}
        data['payload'] = self.payload or {}
        data['dod'] = self.dod or []
        data['progress_percent'] = int(self.progress_percent or 0)
        data['progress_note'] = self.progress_note
        data['progress_at'] = self.progress_at.isoformat() if self.progress_at else None
        data['progress_count'] = int(self.progress_count or 0)
        data['dispatched_at'] = self.dispatched_at.isoformat() if self.dispatched_at else None
        data['accepted_at'] = self.accepted_at.isoformat() if self.accepted_at else None
        data['finished_at'] = self.finished_at.isoformat() if self.finished_at else None
        data['expires_at'] = self.expires_at.isoformat() if self.expires_at else None
        return data

    @property
    def is_terminal(self):
        return self.status in {
            FederationDelegationStatus.SUCCEEDED,
            FederationDelegationStatus.FAILED,
            FederationDelegationStatus.REJECTED,
            FederationDelegationStatus.TIMEOUT,
            FederationDelegationStatus.CANCELLED,
        }


class FederationSignatureNonce(BaseModel):
    """验签重放防护：每个 (peer_site_id, nonce) 只接受一次。"""

    __tablename__ = 'federation_signature_nonces'
    __table_args__ = (
        UniqueConstraint('peer_site_id', 'nonce', name='uq_federation_nonce'),
    )

    peer_site_id = Column(String(64), nullable=False, index=True, comment='来源站点')
    nonce = Column(String(64), nullable=False, index=True, comment='请求随机数')
    seen_at = Column(DateTime, nullable=False, comment='首次见到时间')

    def __repr__(self):
        return f'<FederationSignatureNonce {self.peer_site_id}:{self.nonce}>'
