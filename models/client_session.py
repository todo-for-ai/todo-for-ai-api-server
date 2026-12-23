"""
Client session models.

A ``ClientSession`` is one external coding-agent session (e.g. a single
Claude Code CLI process) reported via hooks / runtime.  It is distinct from
``AgentSession`` (which is only a short-lived runtime auth token).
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


CLIENT_SESSION_STATES = (
    'starting', 'running', 'waiting', 'idle',
    'completed', 'failed', 'stopped',
)
CLIENT_SESSION_TERMINAL_STATES = frozenset(('completed', 'failed', 'stopped'))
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

    started_at = Column(DateTime, default=datetime.utcnow, comment='Session start time')
    last_heartbeat_at = Column(DateTime, default=datetime.utcnow, comment='Last heartbeat time')
    ended_at = Column(DateTime, comment='Session end time')

    events = relationship(
        'ClientSessionEvent',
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
