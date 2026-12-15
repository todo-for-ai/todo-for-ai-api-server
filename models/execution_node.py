"""
执行节点模型（Execution Node）

跨机器协作的一等公民：一台运行 agent-runtime 的机器（物理机/容器/Pod/远端反连
daemon）在平台里有一个稳定身份，而不是「agent.config.runtime_meta 里的几个字符串」。

节点由 daemon 自报并登记：

  POST /agent/nodes/register   {node_key, name, host, region, labels, capacity, meta}
  POST /agent/nodes/heartbeat  {leased_tasks?, cpu?, mem?}   ← 随 WS 心跳也可带

Agent 通过 `agent.config['node_key']` 绑定到某个节点；派发时按任务的
`placement` 选择节点：

  placement: {
    "region": "cn-east",              # 只派给该地域的节点
    "node_labels": {"gpu": "a100"},   # 节点须带这些 label（相等匹配）
    "required_node_labels": ["gpu"],  # 节点须有这些 label 键（存在即匹配）
    "node_key": "builder-01",         # 指定节点
    "prefer_region": "cn-east"        # 软约束：优先但不排除
  }

为什么需要：多机器部署时「任务落在哪台机器」决定数据地域、依赖缓存命中、成本
与合规。没有这层，跨机器只是「谁先拉到算谁的」。
"""

from datetime import datetime

from sqlalchemy import Column, String, Integer, Boolean, DateTime, JSON
from .base import BaseModel

# 节点在线判定窗口（秒）：心跳距今超过该值视为离线（派发不再优先给它）
DEFAULT_OFFLINE_WINDOW_SECONDS = 120


class ExecutionNode(BaseModel):
    """执行节点（物理机 / 容器 / Pod / 远端反连 daemon 上的一个可调度单元）"""

    __tablename__ = 'execution_nodes'

    node_key = Column(String(64), nullable=False, unique=True, index=True,
                      comment='节点稳定标识（daemon 自报或平台生成，如 host+install_id）')
    name = Column(String(200), nullable=False, comment='展示名')
    host = Column(String(255), comment='主机名')
    os_info = Column(String(255), comment='操作系统描述')
    engine = Column(String(64), comment='节点默认引擎（claude/codex/opencode/custom…）')
    version = Column(String(64), comment='agent-runtime 版本')

    # 放置属性（派发过滤的核心）
    region = Column(String(64), index=True, comment='地域（cn-east / us-west / on-prem…）')
    labels = Column(JSON, comment='节点标签 {gpu: a100, pool: builders}')
    capacity = Column(JSON, comment='容量 {max_concurrent: 4, cpu_cores: 16, mem_gb: 64}')
    capabilities = Column(JSON, comment='节点级能力（可执行任务类型，如 [docker, gpu, android_build]）')

    workspace_id = Column(Integer, nullable=True, index=True,
                          comment='所属工作区（组织ID）；空表示仅本节点可见')
    agent_ids = Column(JSON, comment='运行在本节点上的 Agent ID 列表（最近一次上报）')

    # 状态
    online = Column(Boolean, default=False, nullable=False, comment='是否在线（心跳新鲜度）')
    last_seen_at = Column(DateTime, comment='最近心跳时间')
    leased_tasks = Column(Integer, default=0, nullable=False, comment='当前持有的活跃租约数')
    is_active = Column(Boolean, default=True, nullable=False, comment='是否参与调度（false=停用但仍可查看）')

    # 额外信息（不参与调度：磁盘、机型、备注、daemon 自报的其它键）
    meta = Column(JSON, comment='节点自报的补充信息')

    def __repr__(self):
        return f'<ExecutionNode {self.node_key}: {self.name}>'

    @property
    def label_map(self):
        return self.labels if isinstance(self.labels, dict) else {}

    def to_dict(self, include_secrets=False):
        data = super().to_dict()
        data['label_map'] = self.label_map
        data['capacity'] = self.capacity or {}
        data['capabilities'] = self.capabilities or []
        data['agent_ids'] = self.agent_ids or []
        data['online'] = bool(self.online)
        data['region'] = self.region or ''
        data['last_seen_at'] = self.last_seen_at.isoformat() if self.last_seen_at else None
        return data

    def freshness_seconds(self, now=None):
        if not self.last_seen_at:
            return None
        now = now or datetime.utcnow()
        return abs((now - self.last_seen_at).total_seconds())
