"""Tasks API package."""

from flask import Blueprint

from .constants import tasks_list_fallback_cache

tasks_bp = Blueprint('tasks', __name__)

# Ensure route decorators register on blueprint import.
from . import routes_tasks  # noqa: E402,F401
from . import routes_read_views  # noqa: E402,F401 — 历史/证据视图（原 routes_tasks 尾部）
from . import routes_attachments  # noqa: E402,F401
from . import routes_batch  # noqa: E402,F401
from . import routes_chat  # noqa: E402,F401
from . import routes_delegation  # noqa: E402,F401
from . import routes_review  # noqa: E402,F401
from . import routes_agent_chat  # noqa: E402,F401
from . import routes_agent_control  # noqa: E402,F401
from . import routes_help_request  # noqa: E402,F401
from . import routes_runtime_events  # noqa: E402,F401
from . import routes_agent_budget  # noqa: E402,F401
from . import routes_agent_loop  # noqa: E402,F401
from . import routes_task_graph  # noqa: E402,F401
from . import task_analytics  # noqa: E402,F401
from . import task_completion  # noqa: E402,F401

__all__ = ['tasks_bp', 'tasks_list_fallback_cache']
