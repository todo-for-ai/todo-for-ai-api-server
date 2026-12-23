"""
执行节点 API（跨机器协作的节点注册 / 心跳 / 查询）

daemon 侧（agent 会话鉴权）：
  POST /agent/nodes/register   {node_key?, name?, host?, region?, labels?, capacity?,
                                capabilities?, meta?, engine?, version?, os?}
  POST /agent/nodes/heartbeat  {node_key, leased_tasks?, agent_ids?}
  节点按 node_key 幂等注册；注册即与当前 Agent 绑定（agent.config.node_key），
  同一 Agent 换机器重装会改绑到新节点。

人类侧（JWT / API Token）：
  GET  /workspaces/<id>/nodes            工作区节点列表（在线/地域/标签/租约）
  PUT  /workspaces/<id>/nodes/<node_key> 改节点（region/labels/capacity/is_active）
  GET  /tasks/<id>/placement             读任务的放置要求
"""

from datetime import datetime

from flask import Blueprint, g, request

from models import db, ExecutionNode, Agent, Task
from .base import ApiResponse, validate_json_request
from .agent_common import agent_session_required, write_agent_audit
from core.auth import unified_auth_required, get_current_user
from services.execution_nodes import normalize_placement, mark_node_online, placement_fit
from services.project_access import accessible_user_agents


execution_nodes_bp = Blueprint('execution_nodes', __name__)


# ─────────────── daemon 侧 ───────────────


def _upsert_node(agent, data, node_key_override=None):
    node_key = (node_key_override or str(data.get('node_key') or '').strip()
                or f'node-{agent.workspace_id or "ws"}-{agent.id}')
    node = ExecutionNode.query.filter_by(node_key=node_key).first()
    created = False
    if not node:
        node = ExecutionNode(node_key=node_key, name=str(data.get('name') or node_key)[:200])
        db.session.add(node)
        created = True

    if data.get('name'):
        node.name = str(data['name'])[:200]
    for field_name in ('host', 'engine', 'version', 'os_info', 'region'):
        value = data.get('os') if field_name == 'os_info' else data.get(field_name)
        if value not in (None, ''):
            setattr(node, field_name, str(value)[:255] if field_name not in ('engine', 'region') else str(value)[:64])
    if isinstance(data.get('labels'), dict):
        node.labels = {str(k): str(v) for k, v in data['labels'].items()}
    if isinstance(data.get('capacity'), dict):
        node.capacity = data['capacity']
    if isinstance(data.get('capabilities'), (list, tuple)):
        node.capabilities = [str(c) for c in data['capabilities']]
    if isinstance(data.get('meta'), dict):
        node.meta = data['meta']
    node.workspace_id = agent.workspace_id
    mark_node_online(node)
    return node, created


def _agent_ids_on_node(node, extra=None):
    """节点上的 Agent 列表：本 Agent 总是计入，extra 为 daemon 自报的其它 Agent。"""
    ids = {int(a) for a in (node.agent_ids or []) if str(a).isdigit()}
    if g.current_agent:
        ids.add(int(g.current_agent.id))
    for a in (extra or []):
        if str(a).isdigit():
            ids.add(int(a))
    return sorted(ids)


@execution_nodes_bp.route('/agent/nodes/register', methods=['POST'])
@agent_session_required
def register_execution_node():
    agent = g.current_agent
    data = validate_json_request(optional_fields=[
        'node_key', 'name', 'host', 'region', 'labels', 'capacity', 'capabilities',
        'meta', 'engine', 'version', 'os',
    ])
    if isinstance(data, tuple):
        return data

    if data.get('labels') is not None and not isinstance(data['labels'], dict):
        return ApiResponse.error('labels must be an object', 400).to_response()
    if data.get('capacity') is not None and not isinstance(data['capacity'], dict):
        return ApiResponse.error('capacity must be an object', 400).to_response()

    node, created = _upsert_node(agent, data)
    node.agent_ids = _agent_ids_on_node(node)

    # Agent 与节点绑定：此后该 Agent 派发的任务都带这份节点身份做放置校验
    config = dict(agent.config or {})
    config['node_key'] = node.node_key
    agent.config = config

    write_agent_audit(
        event_type='execution_node.registered' if created else 'execution_node.synced',
        actor_type='agent', actor_id=agent.id, target_type='execution_node',
        target_id=node.node_key, workspace_id=agent.workspace_id,
        payload={'node_key': node.node_key, 'region': node.region, 'labels': node.label_map},
    )
    db.session.commit()
    return ApiResponse.success(node.to_dict(), 'Execution node registered').to_response()


@execution_nodes_bp.route('/agent/nodes/heartbeat', methods=['POST'])
@agent_session_required
def heartbeat_execution_node():
    agent = g.current_agent
    data = validate_json_request(optional_fields=['node_key', 'leased_tasks', 'agent_ids', 'labels'])
    if isinstance(data, tuple):
        return data

    config = agent.config if isinstance(agent.config, dict) else {}
    node_key = str(data.get('node_key') or config.get('node_key') or '').strip()
    if not node_key:
        return ApiResponse.error('node_key required (register the node first)', 400).to_response()

    node = ExecutionNode.query.filter_by(node_key=node_key).first()
    if not node:
        # 未注册过的节点：心跳隐式注册（daemon 升级前也能用）
        node, _ = _upsert_node(agent, {'node_key': node_key, 'name': node_key}, node_key_override=node_key)
    mark_node_online(node)
    if isinstance(data.get('leased_tasks'), int) and data['leased_tasks'] >= 0:
        node.leased_tasks = int(data['leased_tasks'])
    if isinstance(data.get('labels'), dict):
        node.labels = {str(k): str(v) for k, v in data['labels'].items()}
    node.agent_ids = _agent_ids_on_node(node, data.get('agent_ids'))
    db.session.commit()
    return ApiResponse.success({'node_key': node.node_key, 'online': True}, 'Node heartbeat recorded').to_response()


# ─────────────── 人类侧 ───────────────


def _workspace_node_or_404(node_key):
    node = ExecutionNode.query.filter_by(node_key=node_key).first()
    return node


@execution_nodes_bp.route('/workspaces/<int:workspace_id>/nodes', methods=['GET'])
@unified_auth_required
def list_execution_nodes(workspace_id):
    """工作区下的执行节点（按在线优先、租约少优先排序）。"""
    from models import Organization
    from api.agent_common import ensure_workspace_access

    user = get_current_user()
    workspace = db.session.get(Organization, workspace_id)
    if not workspace:
        return ApiResponse.not_found('Workspace not found').to_response()
    err = ensure_workspace_access(user, workspace)
    if err:
        return err

    nodes = (
        ExecutionNode.query
        .filter_by(workspace_id=workspace_id)
        .order_by(ExecutionNode.online.desc(), ExecutionNode.leased_tasks.asc(),
                  ExecutionNode.name.asc())
        .all()
    )
    return ApiResponse.success({
        'items': [n.to_dict() for n in nodes],
        'count': len(nodes),
        'online': sum(1 for n in nodes if n.online),
    }, 'Execution nodes retrieved').to_response()


@execution_nodes_bp.route('/workspaces/<int:workspace_id>/nodes/<string:node_key>', methods=['PUT'])
@unified_auth_required
def update_execution_node(workspace_id, node_key):
    """人工调整节点：地域、标签、容量、停用。"""
    from models import Organization
    from api.agent_common import ensure_workspace_access

    user = get_current_user()
    workspace = db.session.get(Organization, workspace_id)
    if not workspace:
        return ApiResponse.not_found('Workspace not found').to_response()
    err = ensure_workspace_access(user, workspace)
    if err:
        return err

    node = _workspace_node_or_404(node_key)
    if not node or node.workspace_id != workspace_id:
        return ApiResponse.not_found('Execution node not found').to_response()

    data = validate_json_request(optional_fields=['name', 'region', 'labels', 'capacity', 'is_active', 'meta'])
    if isinstance(data, tuple):
        return data
    if data.get('region') is not None and not isinstance(data['region'], str):
        return ApiResponse.error('region must be a string', 400).to_response()
    if data.get('labels') is not None and not isinstance(data['labels'], dict):
        return ApiResponse.error('labels must be an object', 400).to_response()
    if data.get('capacity') is not None and not isinstance(data['capacity'], dict):
        return ApiResponse.error('capacity must be an object', 400).to_response()

    if data.get('name'):
        node.name = str(data['name'])[:200]
    if data.get('region') is not None:
        node.region = str(data['region'])[:64] or None
    if isinstance(data.get('labels'), dict):
        node.labels = {str(k): str(v) for k, v in data['labels'].items()}
    if isinstance(data.get('capacity'), dict):
        node.capacity = data['capacity']
    if 'is_active' in data:
        node.is_active = bool(data['is_active'])
    if isinstance(data.get('meta'), dict):
        node.meta = data['meta']

    db.session.commit()
    return ApiResponse.success(node.to_dict(), 'Execution node updated').to_response()


@execution_nodes_bp.route('/tasks/<int:task_id>/placement', methods=['GET'])
@unified_auth_required
def get_task_placement(task_id):
    """任务放置要求 + 当前各候选 Agent 的匹配解释（跨机器派发排障入口）。"""
    user = get_current_user()
    if not user:
        return ApiResponse.unauthorized('Authentication required').to_response()
    task = db.session.get(Task, task_id)
    if not task:
        return ApiResponse.not_found('Task not found').to_response()
    if not user.can_access_project(task.project):
        return ApiResponse.forbidden('Access denied').to_response()

    candidates = accessible_user_agents(user)[:50]
    return ApiResponse.success({
        'task_id': task.id,
        'placement': normalize_placement(task.placement or {}),
        'candidates': [
            {'agent_id': a.id, 'agent_name': a.name, **placement_fit(task, a)}
            for a in candidates
        ],
    }, 'Task placement retrieved').to_response()
