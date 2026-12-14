"""
任务模型
"""

import enum
from datetime import datetime
from sqlalchemy import Column, String, Text, Enum, Integer, BigInteger, ForeignKey, DateTime, DECIMAL, JSON, Boolean, Float
from sqlalchemy.orm import relationship
from .base import BaseModel, db


class TaskStatus(enum.Enum):
    """任务状态枚举"""
    TODO = 'todo'
    IN_PROGRESS = 'in_progress'
    REVIEW = 'review'
    DONE = 'done'
    CANCELLED = 'cancelled'
    BLOCKED = 'blocked'


class TaskPriority(enum.Enum):
    """任务优先级枚举"""
    LOW = 'low'
    MEDIUM = 'medium'
    HIGH = 'high'
    URGENT = 'urgent'


class Task(BaseModel):
    """任务模型"""

    __tablename__ = 'tasks'

    # 重写id字段为BigInteger以支持大量任务；SQLite 下以 INTEGER 渲染使主键成为 rowid 别名（自增可用）
    id = Column(BigInteger().with_variant(Integer, 'sqlite'), primary_key=True, autoincrement=True, comment='主键ID')

    # 基本信息
    project_id = Column(Integer, ForeignKey('projects.id'), nullable=False, comment='所属项目ID')
    owner_id = Column(Integer, ForeignKey('users.id'), nullable=True, comment='任务所属者ID（冗余字段，性能优化）')
    assignee_id = Column(Integer, ForeignKey('users.id'), nullable=True, comment='任务分配者ID')
    creator_id = Column(Integer, ForeignKey('users.id'), nullable=True, comment='任务创建者ID')
    title = Column(String(500), nullable=False, comment='任务标题')
    content = Column(Text, comment='任务详细内容 (Markdown)')
    
    # 状态和优先级
    status = Column(
        Enum(TaskStatus), 
        default=TaskStatus.TODO, 
        nullable=False,
        comment='任务状态'
    )
    priority = Column(
        Enum(TaskPriority), 
        default=TaskPriority.MEDIUM, 
        nullable=False,
        comment='任务优先级'
    )
    
    # 时间信息
    due_date = Column(DateTime, comment='截止时间')
    completion_rate = Column(Integer, default=0, comment='完成百分比 (0-100)')
    completed_at = Column(DateTime, comment='完成时间')
    
    # 扩展信息
    tags = Column(JSON, comment='任务标签 (JSON数组)')
    required_capabilities = Column(JSON, comment='Agent 能力要求 (JSON数组, 如 ["code_review","testing"])')
    related_files = Column(JSON, comment='任务相关的文件列表 (JSON数组)')
    assignees = Column(JSON, comment='任务指派对象列表 (JSON数组)')
    mentions = Column(JSON, comment='任务提及对象列表 (JSON数组)')
    blocking_task_ids = Column(JSON, default=list, comment='被此任务阻塞的任务ID列表')
    blocked_by_task_ids = Column(JSON, default=list, comment='阻塞此任务的任务ID列表')
    revision = Column(Integer, nullable=False, default=1, comment='任务乐观锁版本号')
    is_ai_task = Column(Boolean, default=True, comment='是否是分配给AI的任务')
    creator_type = Column(String(20), default='human', comment='创建者类型: human, ai')
    creator_identifier = Column(String(100), comment='创建者标识符 (AI的标识或用户ID)')
    feedback_content = Column(Text, comment='任务反馈内容')
    feedback_at = Column(DateTime, comment='反馈时间')

    # 验证门（DoD）：任务完成标准与自主度埋点
    dod = Column(JSON, comment='完成标准 (JSON数组, 如 [{"type":"test","value":"pytest"}]); 空表示无机器验证要求')
    placement = Column(JSON, comment='执行节点放置要求（跨机器派发路由：region/required_node_labels/node_labels/node_key/prefer_region）')
    human_intervention_count = Column(Integer, default=0, nullable=False, comment='人工干预次数（自主完成率 ACR 埋点）')

    # 任务级预算（给执行 Agent 的「这次大概能花多少」提示）。
    # 与 Budget 表（作用域级硬上限）互补：这里描述**单个任务**的目标额度，
    # 随派发 payload 下发，Agent 据此自我约束（少调用、早收敛），
    # 超了也能继续跑但会上报 overrun，便于人决定是否追加。
    token_budget = Column(BigInteger, nullable=True, comment='本任务 Token 预算（软约束，NULL=不限）')
    time_budget_seconds = Column(Integer, nullable=True, comment='本任务时长预算（软约束，NULL=不限）')
    budget_policy = Column(JSON, comment='预算策略：on_overrun=report|stop，note 等')
    # Agent 主动回报的累计用量（budget-report 入口累加）。正常口径优先用
    # llm_call_metrics / agent_task_attempts 聚合，这两列是缺数据源时的回退，
    # 也是 Agent 自己唯一知道真实消耗时（CLI 引擎未上报 usage）的来源。
    budget_used_tokens = Column(BigInteger, nullable=True, comment='Agent 回报的累计 Token 用量')
    budget_used_seconds = Column(Integer, nullable=True, comment='Agent 回报的累计执行秒数')
    # 预算 v2（BUDGET_CONTROL_DESIGN §2.3）：统一预算结构，含 max/min 与策略。
    # 旧三列保留并与之双向映射，旧客户端零破坏；读侧以本列优先、缺失时回退旧列。
    budget = Column(JSON, comment='预算 v2：{tokens_max,tokens_min,time_seconds_max,time_seconds_min,cost_usd_max,turns_max,on_overrun,on_underflow,note}')
    # 强制等级（§2.5）：metered/enforced/observed/unverified；不允许静默降级。
    budget_enforcement = Column(String(20), nullable=True, comment='预算强制等级: metered/enforced/observed/unverified')
    budget_used_cost_usd = Column(Float, nullable=True, comment='累计成本（美元），引擎上报后累计')
    budget_used_turns = Column(Integer, nullable=True, comment='累计回合数（引擎上报后累计）')

    # 子任务 / 依赖
    parent_task_id = Column(BigInteger, ForeignKey('tasks.id'), nullable=True, index=True, comment='父任务ID（子任务指向父任务）')
    epic_id = Column(Integer, ForeignKey('epics.id'), nullable=True, index=True, comment='所属 Epic（P2.1 目标层任务图）')

    # 关系
    project = relationship('Project', back_populates='tasks')
    assignee = relationship('User', back_populates='tasks', foreign_keys=[assignee_id])
    creator = relationship('User', back_populates='created_tasks', foreign_keys=[creator_id])
    subtasks = relationship('Task', backref=db.backref('parent_task', remote_side='Task.id'), lazy='dynamic')
    history = relationship(
        'TaskHistory',
        back_populates='task',
        cascade='all, delete-orphan',
        lazy='dynamic'
    )
    attachments = relationship(
        'Attachment',
        back_populates='task',
        cascade='all, delete-orphan',
        lazy='dynamic'
    )
    logs = relationship(
        'TaskLog',
        back_populates='task',
        cascade='all, delete-orphan',
        lazy='dynamic'
    )
    
    def __repr__(self):
        return f'<Task {self.id}: {self.title[:50]}>'
    
    def to_dict(self, include_project=False, include_stats=False):
        """转换为字典"""
        result = super().to_dict()
        result['status'] = self.status.value if self.status else None
        result['priority'] = self.priority.value if self.priority else None
        result['tags'] = self.tags or []
        result['required_capabilities'] = self.required_capabilities or []
        result['assignees'] = self.assignees or []
        result['mentions'] = self.mentions or []
        result['blocking_task_ids'] = self.blocking_task_ids or []
        result['blocked_by_task_ids'] = self.blocked_by_task_ids or []
        result['dod'] = self.dod or []
        result['placement'] = self.placement or {}
        result['human_intervention_count'] = self.human_intervention_count or 0
        result['token_budget'] = self.token_budget
        result['time_budget_seconds'] = self.time_budget_seconds
        result['budget_policy'] = self.budget_policy or {}
        result['budget_used_tokens'] = self.budget_used_tokens or 0
        result['budget_used_seconds'] = self.budget_used_seconds or 0
        result['budget'] = self.budget or {}
        result['budget_enforcement'] = self.budget_enforcement or 'unverified'
        result['budget_used_cost_usd'] = self.budget_used_cost_usd or 0.0
        result['budget_used_turns'] = self.budget_used_turns or 0
        # 格式化时间字段
        if self.due_date:
            result['due_date'] = self.due_date.isoformat()
        if self.completed_at:
            result['completed_at'] = self.completed_at.isoformat()

        # 包含项目信息
        if include_project and self.project:
            result['project'] = {
                'id': self.project.id,
                'name': self.project.name,
                'color': self.project.color
            }

        # 包含统计信息
        if include_stats:
            result['stats'] = {
                'attachments_count': self.attachments.count(),
                'history_count': self.history.count(),
                'is_overdue': self.is_overdue,
                'days_until_due': self.days_until_due,
            }

        # 子任务统计（轻量，始终包含）
        result['subtask_count'] = self.subtasks.count()
        result['subtask_done_count'] = self.subtasks.filter_by(status=TaskStatus.DONE).count()

        # Resolve agent info for AI-created tasks
        if self.creator_type == 'ai' and self.creator_identifier:
            agent_info = self._resolve_creator_agent()
            if agent_info:
                result['creator_agent'] = agent_info

        return result

    def _resolve_creator_agent(self):
        """Try to resolve the Agent record that created this task.

        Looks up by integer agent_id (if creator_identifier is numeric) or by
        name match. Returns a small dict with id/name or None.
        """
        from models import db as _db
        try:
            from models import Agent
        except Exception:
            return None

        identifier = (self.creator_identifier or '').strip()
        if not identifier:
            return None

        agent = None

        # Try as integer agent id first
        try:
            agent_id = int(identifier)
            agent = _db.session.get(Agent, agent_id)
        except (ValueError, TypeError):
            pass

        # Fall back to name match
        if not agent:
            agent = (
                Agent.query
                .filter(Agent.name == identifier)
                .first()
            )

        if not agent:
            return None

        return {
            'id': agent.id,
            'name': agent.display_name or agent.name,
        }
    
    @property
    def is_completed(self):
        """检查任务是否已完成"""
        return self.status == TaskStatus.DONE
    
    @property
    def is_overdue(self):
        """检查任务是否过期"""
        if not self.due_date or self.is_completed:
            return False
        return datetime.utcnow() > self.due_date
    
    @property
    def days_until_due(self):
        """距离截止日期的天数"""
        if not self.due_date:
            return None
        delta = self.due_date - datetime.utcnow()
        return delta.days
    
    @classmethod
    def get_by_project(cls, project_id, status=None):
        """根据项目获取任务"""
        query = cls.query.filter_by(project_id=project_id)
        if status:
            query = query.filter_by(status=status)
        return query.all()
    

    
    @classmethod
    def search_tasks(cls, keyword, project_id=None, status=None, priority=None):
        """搜索任务"""
        query = cls.query
        
        if project_id:
            query = query.filter_by(project_id=project_id)
        if status:
            query = query.filter_by(status=status)
        if priority:
            query = query.filter_by(priority=priority)
        
        if keyword:
            query = query.filter(
                cls.title.contains(keyword) |
                cls.content.contains(keyword)
            )
        
        return query.all()
    
    def complete(self):
        """完成任务"""
        self.status = TaskStatus.DONE
        self.completion_rate = 100
        self.completed_at = datetime.utcnow()
        self.save()

    def try_unblock_parent(self):
        """When a subtask changes state, update the parent's blocked status.

        If a parent has subtasks and any are not yet in a terminal state
        (done / cancelled / review), the parent is marked BLOCKED.  Once all
        subtasks are terminal, the parent reverts to TODO so a coordinator can
        pick it up for final review.
        Returns the parent task if its status changed, else None.
        """
        if not self.parent_task_id:
            return None

        parent = Task.query.get(self.parent_task_id)
        if not parent:
            return None

        subtasks = Task.query.filter_by(parent_task_id=parent.id).all()
        if not subtasks:
            return None

        terminal = {TaskStatus.DONE, TaskStatus.CANCELLED, TaskStatus.REVIEW}
        all_terminal = all(s.status in terminal for s in subtasks)

        if all_terminal:
            if parent.status == TaskStatus.BLOCKED:
                parent.status = TaskStatus.TODO
                db.session.add(parent)
                return parent
        else:
            if parent.status in (TaskStatus.TODO, TaskStatus.IN_PROGRESS):
                parent.status = TaskStatus.BLOCKED
                db.session.add(parent)
                return parent

        return None
    
    def start(self):
        """开始任务"""
        self.status = TaskStatus.IN_PROGRESS
        self.save()
    
    def cancel(self):
        """取消任务"""
        self.status = TaskStatus.CANCELLED
        self.save()
    
    def add_tag(self, tag):
        """添加标签"""
        if not self.tags:
            self.tags = []
        if tag not in self.tags:
            self.tags.append(tag)
            self.save()
    
    def remove_tag(self, tag):
        """移除标签"""
        if self.tags and tag in self.tags:
            self.tags.remove(tag)
            self.save()
    
    def update_progress(self, completion_rate):
        """更新进度"""
        self.completion_rate = max(0, min(100, completion_rate))
        if self.completion_rate == 100 and self.status != TaskStatus.DONE:
            self.complete()
        self.save()
