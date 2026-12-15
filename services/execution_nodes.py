"""
执行节点放置（placement）：跨机器派发的「任务落在哪台机器」决策。

三层来源：
1. 任务 `placement`（硬约束 region / required_node_labels / node_labels / node_key，
   软约束 prefer_region）；
2. Agent 绑定的 `config.node_key`（Agent 只在自己节点上运行）；
3. 节点实时状态（在线、是否停用、租约数、心跳新鲜度）。

调用点：
- `agent_runtime_pull._fetch_next_task`：只把任务派给满足放置约束的 Agent；
- `/agents/<id>/dispatch/preview`：给调度者解释「为什么这个任务不能用这个 Agent」。

设计取舍：放置违约走「跳过该候选」而不是报错——派发是拉取模式，
Agent 是主动来领的；把不匹配的任务藏起来，Agent 自然去领别的。
"""

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from models import ExecutionNode, DEFAULT_OFFLINE_WINDOW_SECONDS

PLACEMENT_KEYS = (
    'region', 'required_node_labels', 'node_labels', 'node_key', 'prefer_region',
)
NODE_SCOPE_AGENT = 'agent'     # Agent 绑定节点
NODE_SCOPE_WORKSPACE = 'workspace'  # 节点属于工作区（无 Agent 绑定）


def _as_list(value) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(',') if v.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def normalize_placement(raw) -> Dict[str, Any]:
    """规范化任务 placement；未知键忽略、类型错误抛 ValueError（写入前校验）。"""
    if raw in (None, '', {}):
        return {}
    if not isinstance(raw, dict):
        raise ValueError('placement must be an object')

    unknown = [k for k in raw.keys() if k not in PLACEMENT_KEYS]
    if unknown:
        raise ValueError(f'unknown placement keys: {", ".join(sorted(unknown))}')

    out: Dict[str, Any] = {}
    for key in ('region', 'node_key', 'prefer_region'):
        val = raw.get(key)
        if val not in (None, ''):
            if not isinstance(val, str):
                raise ValueError(f'placement.{key} must be a string')
            out[key] = val.strip().lower()

    for key in ('required_node_labels',):
        if key in raw and raw[key] not in (None, '', []):
            vals = _as_list(raw[key])
            if not vals:
                raise ValueError(f'placement.{key} must be a non-empty list')
            out[key] = vals

    if raw.get('node_labels') not in (None, '', {}):
        labels = raw['node_labels']
        if not isinstance(labels, dict):
            raise ValueError('placement.node_labels must be an object')
        out['node_labels'] = {str(k).strip(): str(v).strip() for k, v in labels.items()}

    return out


def agent_node(agent) -> Optional[ExecutionNode]:
    """Agent 绑定的执行节点（config.node_key）；未绑定返回 None。"""
    config = agent.config if isinstance(getattr(agent, 'config', None), dict) else {}
    node_key = str(config.get('node_key') or '').strip()
    if not node_key:
        return None
    return ExecutionNode.query.filter_by(node_key=node_key).first()


def _label_matches(node_labels: Dict[str, str], required: Dict[str, str]) -> bool:
    for k, v in required.items():
        if str(node_labels.get(k, '')).strip() != v:
            return False
    return True


def placement_mismatch(task, agent_node_row: Optional[ExecutionNode],
                       prefer_bonus: bool = True) -> Tuple[Optional[str], int]:
    """判断（任务, 节点）放置是否成立，返回 (不匹配原因|None, 软偏好加分)。

    - 任务没有 placement 且 Agent 未绑定节点 → 放行、0 分（保持既有行为）；
    - 任务有硬约束而 Agent 没有节点身份 → 拒绝（PLACEMENT_REQUIRES_NODE）；
    - 节点离线/停用 → 拒绝；
    - 地域/标签/节点标识不满足 → 拒绝；
    - prefer_region 命中 → +5 分。
    """
    placement = normalize_placement(task.placement or {}) if hasattr(task, 'placement') else {}
    bound = agent_node_row is not None
    has_hard = any(k in placement for k in ('region', 'required_node_labels', 'node_labels', 'node_key'))

    if not has_hard and not placement.get('prefer_region'):
        return None, 0

    if not bound:
        if has_hard:
            return 'PLACEMENT_REQUIRES_NODE', 0
        return None, 0

    node = agent_node_row
    if not node.is_active:
        return 'NODE_INACTIVE', 0
    if not node.online:
        return 'NODE_OFFLINE', 0

    node_key_required = placement.get('node_key')
    if node_key_required and str(node.node_key).lower() != node_key_required:
        return 'NODE_KEY_MISMATCH', 0

    region_required = placement.get('region')
    if region_required and str(node.region or '').lower() != region_required:
        return 'REGION_MISMATCH', 0

    label_map = node.label_map
    if placement.get('required_node_labels'):
        missing = [k for k in placement['required_node_labels'] if k not in label_map]
        if missing:
            return f'NODE_LABEL_MISSING:{",".join(missing)}', 0

    if placement.get('node_labels') and not _label_matches(label_map, placement['node_labels']):
        return 'NODE_LABEL_VALUE_MISMATCH', 0

    prefer = placement.get('prefer_region')
    if prefer_bonus and prefer and str(node.region or '').lower() == prefer:
        return None, 5
    return None, 0


def placement_fit(task, agent) -> Dict[str, Any]:
    """给调度/预览用的完整解释（含理由字符串，便于前端展示）。"""
    node_row = agent_node(agent)
    reason, bonus = placement_mismatch(task, node_row)
    return {
        'ok': reason is None,
        'reason': reason,
        'prefer_bonus': bonus,
        'placement': normalize_placement(task.placement or {}) if hasattr(task, 'placement') else {},
        'node': {
            'node_key': node_row.node_key,
            'region': node_row.region,
            'online': bool(node_row.online),
            'labels': node_row.label_map,
        } if node_row else None,
    }


def node_placement_filter(tasks, agent) -> Tuple[List, Dict[str, Any]]:
    """拉取派发门：只保留放置约束成立的候选任务。

    拉取是「Agent 主动来领」的模型，放置违约的正确处理是**把任务藏起来**
    让该 Agent 自然去领别的，而不是报错——但空手而归时调度者需要知道为什么，
    所以同时返回 blocked 计数与原因分布（pull 响应里作为 ``placement_gate``）。

    返回 ``(allowed_tasks, report)``；``report.reasons`` 是 {原因: 数量}。
    没有绑定节点且任务无硬约束时全部放行（保持既有单机行为）。
    """
    node_row = agent_node(agent)
    allowed: List = []
    reasons: Dict[str, int] = {}
    prefer_bonus: Dict[int, int] = {}
    for task in tasks:
        reason, bonus = placement_mismatch(task, node_row)
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
            continue
        allowed.append(task)
        if bonus:
            prefer_bonus[int(task.id)] = bonus
    report: Dict[str, Any] = {
        'blocked': sum(reasons.values()),
        'reasons': reasons,
        'prefer_bonus': prefer_bonus,
        'agent_node': node_row.node_key if node_row else None,
    }
    return allowed, report


def mark_node_online(node: ExecutionNode, now: Optional[datetime] = None):
    node.online = True
    node.last_seen_at = now or datetime.utcnow()


def refresh_node_online_state(window_seconds: int = DEFAULT_OFFLINE_WINDOW_SECONDS,
                              now: Optional[datetime] = None) -> int:
    """把心跳过期的节点标记为离线；返回变更数（调度器/查询前可调用）。"""
    now = now or datetime.utcnow()
    changed = 0
    for node in ExecutionNode.query.filter_by(online=True).all():
        fresh = node.freshness_seconds(now) is not None and node.freshness_seconds(now) <= window_seconds
        if not fresh:
            node.online = False
            changed += 1
    return changed
