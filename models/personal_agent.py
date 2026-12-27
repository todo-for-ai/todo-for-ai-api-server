"""Personal Agent（个人代理）模型。

平台为每个用户提供一个 Personal Agent：它是 owner 的私人执行体，
持有个人人格与偏好记忆，可代表 owner 与其他用户的 Personal Agent
协作（私信、任务委托）。

设计取舍：
- Agent 本体复用 ``agents`` 表（owner_id / kind=assistant / soul / 能力），
  本表只存 personal 专属元数据，避免出现两套 Agent 身份；
- 委托单独建表记录「谁把哪个任务委托给了谁的 Personal Agent」以及
  接受/拒绝轨迹，接受时才创建 assignment（显式同意，不默认抢单）。
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from .base import BaseModel


class DelegationStatus:
    """Personal Agent 任务委托状态。"""

    PENDING = 'pending'
    ACCEPTED = 'accepted'
    DECLINED = 'declined'
    CANCELLED = 'cancelled'

    ALL = (PENDING, ACCEPTED, DECLINED, CANCELLED)


class PersonalAgentMessage(BaseModel):
    """两个 Personal Agent 之间的一条私信（持久化收件箱）。

    与 Notification 的区别：Notification 是面向人的提醒，本表是
    Agent 间对话的长期记录，支持未读状态、按对端过滤与分页回溯。
    """

    __tablename__ = 'personal_agent_messages'
    __table_args__ = (
        Index('ix_personal_agent_messages_to_read', 'to_user_id', 'read_at'),
        Index('ix_personal_agent_messages_pair',
              'from_user_id', 'to_user_id', 'id'),
    )

    from_user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='发送方用户',
    )
    from_agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False, index=True,
        comment='发送方 Personal Agent',
    )
    to_user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='接收方用户',
    )
    to_agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False, index=True,
        comment='接收方 Personal Agent',
    )
    task_id = Column(
        BigInteger, ForeignKey('tasks.id'), nullable=True, index=True,
        comment='可选：消息关联的任务',
    )
    content = Column(Text, nullable=False, comment='消息正文')
    payload = Column(JSON, nullable=True, comment='附加元数据')
    read_at = Column(DateTime, nullable=True, comment='接收方已读时间；空为未读')

    from_user = relationship('User', foreign_keys=[from_user_id])
    from_agent = relationship('Agent', foreign_keys=[from_agent_id])
    to_user = relationship('User', foreign_keys=[to_user_id])
    to_agent = relationship('Agent', foreign_keys=[to_agent_id])
    task = relationship('Task', foreign_keys=[task_id])

    def to_dict(self, viewer_user_id=None, include_task=True):
        data = super().to_dict()
        data['unread'] = self.read_at is None
        if viewer_user_id is not None:
            data['direction'] = (
                'outgoing' if int(viewer_user_id) == int(self.from_user_id)
                else 'incoming'
            )
        data['from_agent_name'] = self.from_agent.name if self.from_agent else None
        data['to_agent_name'] = self.to_agent.name if self.to_agent else None
        if include_task and self.task:
            data['task'] = {
                'id': self.task.id,
                'title': self.task.title,
                'status': self.task.status.value
                if hasattr(self.task.status, 'value') else self.task.status,
            }
        return data


class PersonalAgentProfile(BaseModel):
    """用户 Personal Agent 的绑定与个性化配置。"""

    __tablename__ = 'personal_agent_profiles'

    user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, unique=True, index=True,
        comment='归属用户（一人一个 Personal Agent）',
    )
    agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False, unique=True, index=True,
        comment='对应的 Agent 身份',
    )
    workspace_id = Column(
        Integer, ForeignKey('organizations.id'), nullable=True, index=True,
        comment='默认工作区（组织）；为空表示用户尚未加入组织',
    )

    display_name = Column(String(128), nullable=True, comment='展示名称')
    persona = Column(Text, nullable=True, comment='人格/自述（注入上下文）')
    language = Column(String(16), default='zh-CN', nullable=False, comment='默认语言')
    timezone = Column(String(64), nullable=True, comment='时区')
    default_project_id = Column(
        Integer, ForeignKey('projects.id'), nullable=True,
        comment='默认项目（个人任务落点）',
    )

    auto_accept_delegations = Column(
        Boolean, default=False, nullable=False,
        comment='是否自动接受来自同事 Personal Agent 的委托（仍需项目访问权）',
    )
    delegation_policy = Column(
        JSON, nullable=True,
        comment='委托策略（预留：允许来源/最大并发/工作时间约束等）',
    )
    settings = Column(
        JSON, nullable=True,
        comment='个性化设置；push.enabled / push.interval_minutes 控制主动推送',
    )
    is_enabled = Column(Boolean, default=True, nullable=False, comment='是否启用')
    provisioned_at = Column(DateTime, nullable=True, comment='自动创建时间')

    user = relationship('User', foreign_keys=[user_id])
    agent = relationship('Agent', foreign_keys=[agent_id])
    default_project = relationship('Project', foreign_keys=[default_project_id])

    # 主动推送缺省值（与 api/personal_agent_digest 保持一致：默认开启、30 分钟一次）
    DEFAULT_PUSH_ENABLED = True
    DEFAULT_PUSH_INTERVAL_MINUTES = 30

    def push_settings(self):
        """归一化后的推送设置（永远有值，调用方不用再判空）。"""
        raw = self.settings if isinstance(self.settings, dict) else {}
        block = raw.get('push') if isinstance(raw.get('push'), dict) else {}
        enabled = block.get('enabled')
        if enabled is None:
            enabled = self.DEFAULT_PUSH_ENABLED
        elif not isinstance(enabled, bool):
            enabled = str(enabled).strip().lower() not in (
                '0', 'false', 'no', 'off', 'disabled')
        try:
            minutes = float(block.get('interval_minutes')
                            or self.DEFAULT_PUSH_INTERVAL_MINUTES)
        except (TypeError, ValueError):
            minutes = float(self.DEFAULT_PUSH_INTERVAL_MINUTES)
        minutes = min(max(minutes, 1), 24 * 60)
        if minutes == int(minutes):
            minutes = int(minutes)
        return {'enabled': bool(enabled), 'interval_minutes': minutes}

    def to_dict(self, include_agent=False, include_owner=False):
        data = super().to_dict()
        data['auto_accept_delegations'] = bool(self.auto_accept_delegations)
        data['is_enabled'] = bool(self.is_enabled)
        data['settings'] = dict(self.settings) if self.settings else {}
        data['push'] = self.push_settings()
        if include_agent and self.agent:
            data['agent'] = self.agent.to_dict(include_stats=True)
        if include_owner and self.user:
            data['owner'] = {
                'id': self.user.id,
                'username': self.user.username,
                'name': self.user.name or self.user.full_name or self.user.username,
                'avatar_url': self.user.avatar_url,
            }
        return data


class PersonalAgentDelegation(BaseModel):
    """两个 Personal Agent 之间的一次任务委托。

    生命周期：pending → accepted / declined / cancelled。
    只有 accepted 会创建 TaskAssignment + AgentRun；accept 时若受托 Agent
    尚无该项目访问权，会补建 CrossProjectAgent 授权（显式同意即授权）。
    """

    __tablename__ = 'personal_agent_delegations'
    __table_args__ = (
        Index('ix_personal_agent_delegations_to_status',
              'to_user_id', 'status'),
        Index('ix_personal_agent_delegations_from_status',
              'from_user_id', 'status'),
    )

    task_id = Column(
        BigInteger, ForeignKey('tasks.id'), nullable=False, index=True,
        comment='被委托的任务',
    )
    from_user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='委托方用户',
    )
    from_agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False, index=True,
        comment='委托方 Personal Agent',
    )
    to_user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='受托方用户',
    )
    to_agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False, index=True,
        comment='受托方 Personal Agent',
    )

    status = Column(
        String(20), default=DelegationStatus.PENDING, nullable=False,
        index=True, comment='pending/accepted/declined/cancelled',
    )
    note = Column(Text, nullable=True, comment='委托说明')
    assignment_id = Column(
        Integer, ForeignKey('task_assignments.id'), nullable=True,
        comment='接受后创建的分配 ID',
    )
    decided_at = Column(DateTime, nullable=True, comment='决定时间')

    task = relationship('Task', foreign_keys=[task_id])
    from_user = relationship('User', foreign_keys=[from_user_id])
    from_agent = relationship('Agent', foreign_keys=[from_agent_id])
    to_user = relationship('User', foreign_keys=[to_user_id])
    to_agent = relationship('Agent', foreign_keys=[to_agent_id])
    assignment = relationship('TaskAssignment', foreign_keys=[assignment_id])

    def to_dict(self, include_task=True):
        data = super().to_dict()
        if include_task and self.task:
            data['task'] = {
                'id': self.task.id,
                'title': self.task.title,
                'status': self.task.status.value if hasattr(self.task.status, 'value') else self.task.status,
                'priority': self.task.priority.value if hasattr(self.task.priority, 'value') else self.task.priority,
                'project_id': self.task.project_id,
            }
        data['from_agent_name'] = self.from_agent.name if self.from_agent else None
        data['to_agent_name'] = self.to_agent.name if self.to_agent else None
        return data


class PersonalAgentConversation(BaseModel):
    """Personal Agent 与 owner 的一条对话线程。

    一个用户可以有多个会话（普通聊天 / 围绕某个任务的讨论 / 每日提醒流）。
    ``task_id`` / ``project_id`` 是可选的语境锚点，便于「就这条任务问问助理」
    与按任务回看对话。
    """

    __tablename__ = 'personal_agent_conversations'
    __table_args__ = (
        Index('ix_personal_agent_conversations_user_kind', 'user_id', 'kind'),
        Index('ix_personal_agent_conversations_task', 'task_id'),
    )

    user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='会话归属用户',
    )
    agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False, index=True,
        comment='对话的个人代理',
    )
    workspace_id = Column(
        Integer, ForeignKey('organizations.id'), nullable=True,
        comment='会话所在工作区（快照）',
    )
    title = Column(String(255), nullable=True, comment='会话标题')
    kind = Column(
        String(20), default='chat', nullable=False,
        comment='chat / task / digest',
    )
    task_id = Column(
        BigInteger, ForeignKey('tasks.id'), nullable=True,
        comment='可选：围绕某个任务的讨论',
    )
    project_id = Column(
        Integer, ForeignKey('projects.id'), nullable=True,
        comment='可选：围绕某个项目',
    )
    last_message_at = Column(DateTime, nullable=True, comment='最后一条消息时间')
    # 已读水位：本会话里最近一次被用户读到（或置读）的消息 id。
    # 契约层的 Conversation.unread 结构一直存在但宿主此前恒填 0；有了这个水位，
    # 主动推送/提醒落在 digest 会话后，列表能给出真实未读角标。
    last_read_message_id = Column(
        BigInteger, nullable=True,
        comment='已读水位：最近一次读到的消息 id（空=从未读过）',
    )
    payload = Column(JSON, nullable=True, comment='附加元数据')

    user = relationship('User', foreign_keys=[user_id])
    agent = relationship('Agent', foreign_keys=[agent_id])
    task = relationship('Task', foreign_keys=[task_id])

    def to_dict(self):
        data = super().to_dict()
        data['last_message_at'] = (
            self.last_message_at.isoformat() if self.last_message_at else None
        )
        return data


class PersonalAgentChatMessage(BaseModel):
    """会话中的一条消息。

    ``tool_calls`` 记录助手这次动过的手（工具名/参数/结果/错误），
    是「个人助理」可审计的抓手：前端可以折叠展示，运维可以回溯。
    """

    __tablename__ = 'personal_agent_chat_messages'
    __table_args__ = (
        Index('ix_personal_agent_chat_messages_conv', 'conversation_id', 'id'),
        Index('ix_personal_agent_chat_messages_user', 'user_id', 'id'),
    )

    conversation_id = Column(
        Integer, ForeignKey('personal_agent_conversations.id'), nullable=True,
        index=True, comment='所属会话；空表示未归线程',
    )
    user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='归属用户',
    )
    agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False, index=True,
        comment='说话的个人代理（用户消息时也记，便于审计）',
    )
    role = Column(
        String(20), nullable=False,
        comment='user / assistant / system / tool',
    )
    content = Column(Text, nullable=False, default='', comment='正文')
    status = Column(
        String(20), default='done', nullable=False,
        comment='pending / done / failed / cancelled',
    )
    tool_calls = Column(JSON, nullable=True, comment='助手工具调用轨迹')
    tokens_in = Column(Integer, nullable=True, comment='输入 token')
    tokens_out = Column(Integer, nullable=True, comment='输出 token')
    model = Column(String(128), nullable=True, comment='产出该消息的模型')
    payload = Column(JSON, nullable=True, comment='附加元数据（错误原因等）')

    conversation = relationship('PersonalAgentConversation', foreign_keys=[conversation_id])
    agent = relationship('Agent', foreign_keys=[agent_id])

    def to_dict(self):
        data = super().to_dict()
        data['tool_calls'] = list(self.tool_calls or [])
        return data


class PersonalAgentAttachment(BaseModel):
    """用户上传给个人代理的一个文件（截图 / PDF / 纯文本）。

    对话的 ``attachments`` 里只带 ``id`` 引用；正文由服务器读盘后按需渲染，
    所以这张表存**元数据 + 抽取出的正文摘要**，不存二进制本身（二进制在
    ``uploads/personal/<user>/<yyyymm>/`` 下，按用户分区）。

    隔离：所有查询必须带 ``user_id``；文件路径永远由服务器从
    ``stored_name`` 拼出来，绝不接受客户端传来的路径。
    """

    __tablename__ = 'personal_agent_attachments'
    __table_args__ = (
        Index('ix_personal_agent_attachments_user', 'user_id', 'id'),
    )

    user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='归属用户（下载/使用只对本人开放）',
    )
    kind = Column(
        String(20), nullable=False,
        comment='image / pdf / text（驱动下游是否走多模态）',
    )
    original_name = Column(String(255), nullable=True, comment='原始文件名')
    stored_name = Column(String(255), nullable=False, comment='落盘文件名')
    file_path = Column(String(512), nullable=False,
                       comment='相对 uploads/personal 的路径')
    size = Column(BigInteger, nullable=False, default=0, comment='字节数')
    mime = Column(String(128), nullable=True, comment='MIME 类型')
    text_excerpt = Column(Text, nullable=True, comment='抽取出的正文（截断）')
    excerpt_chars = Column(Integer, nullable=False, default=0,
                           comment='抽取正文长度（0 表示没抽到）')

    def to_dict(self):
        data = super().to_dict(exclude=['file_path'])
        data['text_preview'] = (
            (self.text_excerpt or '')[:400] if self.text_excerpt else None
        )
        return data


class PersonalAgentReminder(BaseModel):
    """个人代理的一次提醒（「三点提醒我回评审意见」）。

    与 digest 的区别：digest 是按收件箱自动汇总，提醒是用户/助手**点名**要的；
    到点后由 ``api/personal_agent_digest`` 的调度线程推送成一条助手消息，
    并写入 ``user_notifications`` 让站内铃铛也亮。
    """

    __tablename__ = 'personal_agent_reminders'
    __table_args__ = (
        Index('ix_personal_agent_reminders_user_fire', 'user_id', 'fire_at'),
        Index('ix_personal_agent_reminders_status', 'status'),
    )

    user_id = Column(
        Integer, ForeignKey('users.id'), nullable=False, index=True,
        comment='提醒归属用户',
    )
    agent_id = Column(
        Integer, ForeignKey('agents.id'), nullable=False,
        comment='说话的个人代理',
    )
    conversation_id = Column(
        Integer, ForeignKey('personal_agent_conversations.id'), nullable=True,
        comment='提醒落在哪条会话；空则新建一条',
    )
    task_id = Column(BigInteger, ForeignKey('tasks.id'), nullable=True,
                    comment='可选：关联任务')
    content = Column(Text, nullable=False, comment='提醒内容')
    fire_at = Column(DateTime, nullable=False, index=True, comment='触发时间（UTC）')
    status = Column(
        String(20), default='pending', nullable=False,
        comment='pending / fired / cancelled',
    )
    fired_at = Column(DateTime, nullable=True, comment='实际推送时间')
    repeat = Column(String(20), default='none', nullable=False,
                    comment='重复规则：none / daily（预留 weekly）')
    payload = Column(JSON, nullable=True, comment='附加元数据')

    conversation = relationship('PersonalAgentConversation',
                                foreign_keys=[conversation_id])
    task = relationship('Task', foreign_keys=[task_id])

    def to_dict(self):
        data = super().to_dict()
        data['fire_at'] = self.fire_at.isoformat() + 'Z' if self.fire_at else None
        data['fired_at'] = self.fired_at.isoformat() + 'Z' if self.fired_at else None
        return data
