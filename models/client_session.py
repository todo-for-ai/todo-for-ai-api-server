"""
Client session models.

A ``ClientSession`` is one external coding-agent session (e.g. a single
Claude Code CLI process) reported via hooks / runtime.  It is distinct from
``AgentSession`` (which is only a short-lived runtime auth token).

``ClientSessionCommand`` is the platform -> client control channel used for
session takeover (user messages, interrupt / stop / resume, budget updates).
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Float,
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


CLIENT_SESSION_STATES = (
    'starting', 'running', 'waiting', 'idle',
    'completed', 'failed', 'stopped',
)
CLIENT_SESSION_TERMINAL_STATES = frozenset(('completed', 'failed', 'stopped'))
CLIENT_SESSION_COMMAND_KINDS = (
    'message', 'interrupt', 'stop', 'resume', 'takeover', 'handback', 'budget',
)
CLIENT_SESSION_COMMAND_STATUSES = ('pending', 'delivered', 'done', 'failed', 'ignored')
CLIENT_SESSION_BUDGET_POLICIES = ('pause', 'stop')
DEFAULT_CLIENT_STALE_SECONDS = 90


class ClientSession(BaseModel):
    __tablename__ = 'client_sessions'
    __table_args__ = (
        UniqueConstraint('user_id', 'session_key', name='uq_client_sessions_user_key'),
        Index('ix_client_sessions_user_state', 'user_id', 'state'),
        Index('ix_client_sessions_user_heartbeat', 'user_id', 'last_heartbeat_at'),
    )

    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True, comment='Owner user ID')
    session_key = Column(String(128), nullable=False, comment='Client-side session key')
    client = Column(String(32), nullable=False, default='claude_code', index=True, comment='Client adapter key')

    task_id = Column(BigInteger, ForeignKey('tasks.id'), nullable=True, index=True, comment='Related task ID')
    project_id = Column(Integer, ForeignKey('projects.id'), nullable=True, index=True, comment='Related project ID')

    title = Column(String(255), comment='Session title')
    cwd = Column(String(512), comment='Working directory')
    pid = Column(Integer, comment='Client process ID')
    model = Column(String(128), comment='Model name')
    parent_session_key = Column(String(128), comment='Parent session key (subagents)')

    state = Column(String(20), nullable=False, default='running', comment='Reported session state')
    progress_percent = Column(Integer, nullable=False, default=0, comment='Progress percent 0-100')
    progress_note = Column(String(512), comment='Latest progress note')
    extra = Column('metadata', JSON, comment='Client-specific metadata')

    # 手动预算：time（有效工作时长秒）/ token（input+output）/ cost（USD）
    time_budget_seconds = Column(Integer, nullable=True, comment='Time budget in seconds')
    token_budget = Column(BigInteger, nullable=True, comment='Billable token budget (input+output)')
    cost_budget_usd = Column(Float, nullable=True, comment='Cost budget in USD')
    used_tokens = Column(BigInteger, nullable=False, default=0, server_default='0', comment='Billable tokens used')
    used_seconds = Column(Integer, nullable=False, default=0, server_default='0', comment='Active seconds used')
    used_cost_usd = Column(Float, nullable=False, default=0, server_default='0', comment='Cost used in USD')
    budget_policy = Column(
        String(16), nullable=False, default='pause', server_default='pause',
        comment='What the client does on budget overrun: pause|stop',
    )

    started_at = Column(DateTime, default=datetime.utcnow, comment='Session start time')
    last_heartbeat_at = Column(DateTime, default=datetime.utcnow, comment='Last heartbeat time')
    ended_at = Column(DateTime, comment='Session end time')

    events = relationship(
        'ClientSessionEvent',
        back_populates='session',
        cascade='all, delete-orphan',
        lazy='dynamic',
    )
    commands = relationship(
        'ClientSessionCommand',
        back_populates='session',
        cascade='all, delete-orphan',
        lazy='dynamic',
    )

    @property
    def is_terminal(self):
        return (self.state or '') in CLIENT_SESSION_TERMINAL_STATES

    def effective_state(self, now=None, stale_seconds=DEFAULT_CLIENT_STALE_SECONDS):
        """Derive display state: non-terminal + stale heartbeat => ``stale``."""
        if self.is_terminal:
            return self.state
        now = now or datetime.utcnow()
        last = self.last_heartbeat_at or self.started_at or self.created_at
        if last is None:
            return self.state or 'running'
        if (now - last).total_seconds() > stale_seconds:
            return 'stale'
        return self.state or 'running'

    def budget_dict(self):
        """Return budget limits / usage / remaining / overrun flags."""
        used_tokens = int(self.used_tokens or 0)
        used_seconds = int(self.used_seconds or 0)
        used_cost = float(self.used_cost_usd or 0)
        time_limit = self.time_budget_seconds
        token_limit = self.token_budget
        cost_limit = self.cost_budget_usd

        def _remaining(limit, used):
            if limit is None:
                return None
            return max(0, limit - used)

        time_exceeded = time_limit is not None and used_seconds >= time_limit
        token_exceeded = token_limit is not None and used_tokens >= token_limit
        cost_exceeded = cost_limit is not None and used_cost >= float(cost_limit)
        has_budget = any(v is not None for v in (time_limit, token_limit, cost_limit))
        return {
            'time_budget_seconds': time_limit,
            'token_budget': token_limit,
            'cost_budget_usd': cost_limit,
            'used_seconds': used_seconds,
            'used_tokens': used_tokens,
            'used_cost_usd': round(used_cost, 6),
            'remaining_seconds': _remaining(time_limit, used_seconds),
            'remaining_tokens': _remaining(token_limit, used_tokens),
            'remaining_cost_usd': (
                round(max(0.0, float(cost_limit) - used_cost), 6)
                if cost_limit is not None else None
            ),
            'time_exceeded': bool(time_exceeded),
            'token_exceeded': bool(token_exceeded),
            'cost_exceeded': bool(cost_exceeded),
            'exceeded': bool(time_exceeded or token_exceeded or cost_exceeded),
            'has_budget': bool(has_budget),
            'policy': self.budget_policy or 'pause',
        }

    def to_client_dict(self, include_events=False, event_limit=20,
                       now=None, stale_seconds=DEFAULT_CLIENT_STALE_SECONDS):
        data = {
            'id': self.id,
            'session_key': self.session_key,
            'client': self.client,
            'task_id': self.task_id,
            'project_id': self.project_id,
            'title': self.title,
            'cwd': self.cwd,
            'pid': self.pid,
            'model': self.model,
            'parent_session_key': self.parent_session_key,
            'state': self.state,
            'effective_state': self.effective_state(now=now, stale_seconds=stale_seconds),
            'progress_percent': self.progress_percent or 0,
            'progress_note': self.progress_note,
            'metadata': self.extra or {},
            'budget': self.budget_dict(),
            'started_at': self.started_at.isoformat() if self.started_at else None,
            'last_heartbeat_at': (
                self.last_heartbeat_at.isoformat() if self.last_heartbeat_at else None
            ),
            'ended_at': self.ended_at.isoformat() if self.ended_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_events:
            rows = (
                self.events.order_by(ClientSessionEvent.id.desc())
                .limit(max(1, min(int(event_limit or 20), 100)))
                .all()
            )
            data['events'] = [e.to_dict() for e in reversed(rows)]
        return data

    def __repr__(self):
        return f'<ClientSession {self.id}: {self.client}/{self.session_key} {self.state}>'


class ClientSessionEvent(BaseModel):
    __tablename__ = 'client_session_events'
    __table_args__ = (
        Index('ix_client_session_events_session_id', 'session_id', 'id'),
        Index('ix_client_session_events_user_id', 'user_id', 'id'),
    )

    session_id = Column(Integer, ForeignKey('client_sessions.id'), nullable=False, comment='Client session ID')
    session_key = Column(String(128), nullable=False, index=True, comment='Client-side session key')
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, comment='Owner user ID')

    kind = Column(String(32), nullable=False, default='note', comment='Event kind')
    message = Column(Text, comment='Event message')
    percent = Column(Integer, comment='Progress percent at event time')
    state = Column(String(20), comment='Session state at event time')
    tool_name = Column(String(128), comment='Tool name for tool events')
    tool_input = Column(JSON, comment='Tool input payload')
    usage = Column(JSON, comment='Token usage / cost payload')

    session = relationship('ClientSession', back_populates='events')

    def to_dict(self):
        return {
            'id': self.id,
            'session_key': self.session_key,
            'kind': self.kind,
            'message': self.message,
            'percent': self.percent,
            'state': self.state,
            'tool_name': self.tool_name,
            'tool_input': self.tool_input,
            'usage': self.usage,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }

    def __repr__(self):
        return f'<ClientSessionEvent {self.id}: {self.kind}>'


class ClientSessionCommand(BaseModel):
    __tablename__ = 'client_session_commands'
    __table_args__ = (
        Index('ix_client_session_commands_session_id', 'session_id', 'id'),
        Index('ix_client_session_commands_user_id', 'user_id', 'id'),
        Index('ix_client_session_commands_status', 'session_id', 'status'),
    )

    session_id = Column(Integer, ForeignKey('client_sessions.id'), nullable=False, comment='Client session ID')
    session_key = Column(String(128), nullable=False, index=True, comment='Client-side session key')
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, comment='Owner user ID')

    kind = Column(String(32), nullable=False, comment='message|interrupt|stop|resume|takeover|handback|budget')
    payload = Column(JSON, comment='Command payload')
    status = Column(String(16), nullable=False, default='pending', comment='pending|delivered|done|failed|ignored')
    result = Column(Text, comment='Client execution result / error')

    delivered_at = Column(DateTime, comment='When the client polled the command')
    completed_at = Column(DateTime, comment='When the client acked the command')

    session = relationship('ClientSession', back_populates='commands')

    def to_dict(self):
        return {
            'id': self.id,
            'session_key': self.session_key,
            'kind': self.kind,
            'payload': self.payload or {},
            'status': self.status,
            'result': self.result,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'delivered_at': self.delivered_at.isoformat() if self.delivered_at else None,
            'completed_at': self.completed_at.isoformat() if self.completed_at else None,
        }

    def __repr__(self):
        return f'<ClientSessionCommand {self.id}: {self.kind} {self.status}>'
