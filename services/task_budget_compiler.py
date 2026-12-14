"""预算编译（Budget Compiler）—— BUDGET_CONTROL_DESIGN §2.1–§2.5

把「作用域预算（budgets 表） + 任务预算（tasks.budget / 旧三列）」编译成一份
执行者与人共用的统一视图，并判定强制等级。

设计要点：
- 同一维度逐级叠加，**取最严格者**：上限取 min、下限取 max；
- 任务级策略覆盖上层，未设置时继承；
- token 口径钉死为 billable = input+output（不含 cache_read，见 §2.1）；
- 强制等级按「谁计量」判定（§2.5），**不允许静默降级**：
  声称 enforced 但执行面不具备条件时降级为 observed 并标记 degraded 原因。

本模块只做纯编译（读模型字段），不做用量聚合（那在 task_budget_service），
避免把两个关注点混在一个文件里；usages 由调用方传入或由 compile_for_task 聚合。
"""

from typing import Any, Dict, List, Optional

from .task_budget_service import (
    BUDGET_MAX_FIELDS,
    BUDGET_MIN_FIELDS,
    ENFORCEMENT_LEVELS,
    HARD_ENFORCEMENT_LEVELS,
    OVERRUN_POLICIES,
    UNDERFLOW_POLICIES,
    DEFAULT_OVERRUN_POLICY,
    DEFAULT_UNDERFLOW_POLICY,
)

# 作用域顺序：越靠外越宽，同维度取严格者与来源无关
SCOPE_ORDER = ('workspace', 'project', 'agent', 'task')

# 预算维度 → 作用域内是否有重叠语义
_MAX_DIMENSIONS = ('tokens', 'cost_usd', 'time_seconds', 'turns')
_MIN_DIMENSIONS = ('tokens', 'time_seconds')


def _num(value: Any, cast=float) -> Optional[float]:
    if value is None or value == '':
        return None
    try:
        parsed = cast(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def normalize_budget_dict(raw: Any) -> Dict[str, Any]:
    """把任意来源的预算结构归一化（落库前与读库后共用，保证口径唯一）。

    接受 v2 键（tokens_max …）与历史别名（token_budget / time_budget_seconds），
    token/时长/回合用 int，成本用 float；非法值静默丢弃（入口层另有 400 校验）。
    """
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in ('tokens_max', 'tokens_min'):
        val = _num(raw.get(key), int)
        if val is not None:
            out[key] = val
    for key in ('time_seconds_max', 'time_seconds_min', 'turns_max'):
        val = _num(raw.get(key), int)
        if val is not None:
            out[key] = val
    cost = _num(raw.get('cost_usd_max'), float)
    if cost is not None:
        out['cost_usd_max'] = cost
    on_overrun = str(raw.get('on_overrun') or '').strip().lower()
    if on_overrun in OVERRUN_POLICIES:
        out['on_overrun'] = on_overrun
    on_underflow = str(raw.get('on_underflow') or '').strip().lower()
    if on_underflow in UNDERFLOW_POLICIES:
        out['on_underflow'] = on_underflow
    note = raw.get('note')
    if note:
        out['note'] = str(note)[:500]
    return out


def legacy_to_budget(task) -> Dict[str, Any]:
    """旧三列 → v2 结构（读侧回退；迁移也复用同一映射）。"""
    token_budget = getattr(task, 'token_budget', None)
    time_budget = getattr(task, 'time_budget_seconds', None)
    policy = getattr(task, 'budget_policy', None) or {}
    if not isinstance(policy, dict):
        policy = {}
    if not token_budget and not time_budget:
        return {}
    out: Dict[str, Any] = {}
    if token_budget:
        out['tokens_max'] = int(token_budget)
    if time_budget:
        out['time_seconds_max'] = int(time_budget)
    out['on_overrun'] = str(policy.get('on_overrun') or DEFAULT_OVERRUN_POLICY).strip().lower()
    if out['on_overrun'] not in OVERRUN_POLICIES:
        out['on_overrun'] = DEFAULT_OVERRUN_POLICY
    if policy.get('note'):
        out['note'] = str(policy['note'])[:500]
    return out


def budget_dict_for(task) -> Dict[str, Any]:
    """任务生效的预算结构：v2 列优先，缺失时回退旧三列。"""
    raw = getattr(task, 'budget', None)
    if raw:
        # JSON 列在 SQLite 下可能是字符串；统一解码
        if isinstance(raw, str):
            import json
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                raw = {}
        normalized = normalize_budget_dict(raw)
        if normalized:
            return normalized
    return legacy_to_budget(task)


def budget_to_legacy_columns(budget: Dict[str, Any]) -> Dict[str, Any]:
    """v2 结构 → 旧三列（写侧双写，保持旧客户端读到的值一致）。"""
    return {
        'token_budget': budget.get('tokens_max') or None,
        'time_budget_seconds': budget.get('time_seconds_max') or None,
        'budget_policy': {
            'on_overrun': budget.get('on_overrun') or DEFAULT_OVERRUN_POLICY,
            **( {'note': budget['note']} if budget.get('note') else {} ),
        } if budget else None,
    }


def resolve_enforcement(requested: Optional[str], *, hard_capable: bool,
                        metered: bool = False) -> tuple:
    """判定强制等级，返回 (level, degraded_reason)。

    规则（§2.5，不允许静默降级）：
    - 显式 metered 但未走网关 → 降级 enforced/observed 并记录原因；
    - 显式 enforced 但执行面不具备硬闸条件（hard_capable=False）→ 降级 observed；
    - 未设置但有预算 → 默认 observed（有预算但没人强制，必须让人看见）。
    注意：本函数也用于既有任务的「原始等级复核」，因此投递时未设置预算的
    判定（unverified）由调用方处理，不在本函数内隐式改写。
    """
    requested = str(requested or '').strip().lower()
    if requested not in ENFORCEMENT_LEVELS:
        requested = ''
    if requested == 'metered':
        if metered:
            return 'metered', None
        level = 'enforced' if hard_capable else 'observed'
        return level, 'metered 未配置 LLM 网关，降级为 %s' % level
    if requested == 'enforced':
        if hard_capable:
            return 'enforced', None
        return 'observed', '执行面不具备硬闸条件（无 hook 包/执行用户），降级为 observed'
    if requested == 'unverified':
        return 'unverified', None
    if requested == 'observed':
        return 'observed', None
    return 'observed', '未显式设置强制等级，有预算即按 observed 标注'


def _scope_sources(workspace_id: Optional[int], agent_id: Optional[int],
                   project_id: Optional[int]) -> List[Dict[str, Any]]:
    """读取作用域预算（budgets 表），转成统一维度结构。

    作用域预算只表达上限（budgets.resource 没有 min 语义），周期在其自身字段里；
    这里不折算周期（usage 由 budget_service 按周期算），只取 limit 作为该级上限。
    """
    if workspace_id is None:
        return []
    from models import Budget

    rows = Budget.query.filter(
        Budget.workspace_id == int(workspace_id),
        Budget.is_active.is_(True),
    ).all()
    sources: List[Dict[str, Any]] = []
    for row in rows:
        if row.scope_type == 'agent' and (agent_id is None or row.agent_id != int(agent_id)):
            continue
        if row.scope_type == 'project' and (project_id is None or row.project_id != int(project_id)):
            continue
        if row.scope_type not in ('workspace', 'agent', 'project'):
            continue
        if row.resource == 'tokens':
            dim, value = 'tokens', int(row.limit_value)
        elif row.resource == 'cost_usd':
            dim, value = 'cost_usd', float(row.limit_value)
        elif row.resource == 'duration_minutes':
            dim, value = 'time_seconds', int(row.limit_value) * 60
        elif row.resource == 'turns':
            dim, value = 'turns', int(row.limit_value)
        else:
            continue  # concurrent 是即时容量，不是累计预算
        sources.append({
            'scope': row.scope_type,
            'dimension': dim,
            'period': row.period,
            'max': value,
            'budget_id': row.id,
        })
    return sources


def compile_budget(task, *, usages: Optional[Dict[str, Any]] = None,
                   enforcement: Optional[str] = None,
                   hard_capable: bool = False,
                   metered: bool = False) -> Dict[str, Any]:
    """编译任务的统一预算视图。

    usages: {'tokens': int, 'seconds': int, 'cost_usd': float, 'turns': int}
            缺省时取 0（纯结构编译，不读库，便于单测与调用方注入）。
    """
    task_budget = budget_dict_for(task)
    workspace_id = getattr(getattr(task, 'project', None), 'organization_id', None)
    project_id = getattr(task, 'project_id', None)
    agent_id = getattr(task, 'agent_id', None)
    task_sources = []
    if task_budget:
        task_sources.append({'scope': 'task', 'budget': task_budget})

    scope_sources = _scope_sources(workspace_id, agent_id, project_id)

    # 逐维度取严格者
    max_effective: Dict[str, Dict[str, Any]] = {}
    for dim, key in (('tokens', 'tokens_max'), ('time_seconds', 'time_seconds_max'),
                     ('cost_usd', 'cost_usd_max'), ('turns', 'turns_max')):
        candidates = []
        if task_budget.get(key):
            candidates.append(('task', task_budget[key]))
        for src in scope_sources:
            if src['dimension'] == dim and src.get('max'):
                candidates.append((src['scope'], src['max']))
        if candidates:
            # 上限取 min；同值时外层级（workspace）优先展示，便于人追溯
            chosen = min(candidates, key=lambda c: (c[1], SCOPE_ORDER.index(c[0])) if c[0] in SCOPE_ORDER else (c[1], 99))
            max_effective[dim] = {'max': chosen[1], 'source': chosen[0]}

    min_effective: Dict[str, Dict[str, Any]] = {}
    for dim, key in (('tokens', 'tokens_min'), ('time_seconds', 'time_seconds_min')):
        if task_budget.get(key):
            min_effective[dim] = {'min': task_budget[key], 'source': 'task'}

    on_overrun = task_budget.get('on_overrun') or DEFAULT_OVERRUN_POLICY
    if on_overrun not in OVERRUN_POLICIES:
        on_overrun = DEFAULT_OVERRUN_POLICY
    on_underflow = task_budget.get('on_underflow') or DEFAULT_UNDERFLOW_POLICY
    if on_underflow not in UNDERFLOW_POLICIES:
        on_underflow = DEFAULT_UNDERFLOW_POLICY

    has_budget = bool(task_budget or max_effective)

    requested_enforcement = enforcement or getattr(task, 'budget_enforcement', None)
    level, degraded_reason = resolve_enforcement(
        requested_enforcement if has_budget else 'unverified',
        hard_capable=hard_capable, metered=metered,
    )
    if not has_budget:
        level, degraded_reason = 'unverified', None

    usages = usages or {}

    limits = {}
    for dim in _MAX_DIMENSIONS:
        max_entry = max_effective.get(dim)
        min_entry = min_effective.get(dim)
        source = max_entry['source'] if max_entry else (min_entry['source'] if min_entry else None)
        limits[dim] = {
            'max': max_entry['max'] if max_entry else None,
            'min': min_entry['min'] if min_entry else None,
            'source': source,
        }
    # tokens/seconds 的 min 挂在同维度上（min_effective 已合并进 limits）
    used = {
        'tokens': int(usages.get('tokens') or 0),
        'seconds': int(usages.get('seconds') or 0),
        'cost_usd': float(usages.get('cost_usd') or 0.0),
        'turns': int(usages.get('turns') or 0),
    }

    overrun_dims, underflow_dims = [], []
    remaining = {}
    usage_ratio = {}
    for dim in _MAX_DIMENSIONS:
        cap = limits[dim]['max']
        used_value = used[_usage_key(dim)]
        if cap:
            remaining[dim] = max(0, _sub(cap, used_value))
            usage_ratio[dim] = round(used_value / cap, 4) if cap else None
            # 「到达上限即停」语义：等于上限也算耗尽（与 budget_service 的 >= 一致）
            if used_value >= cap:
                overrun_dims.append(dim)
    for dim in _MIN_DIMENSIONS:
        floor = limits[dim]['min']
        used_value = used[_usage_key(dim)]
        if floor and used_value < floor:
            underflow_dims.append(dim)

    return {
        'has_budget': has_budget,
        'enforcement': level,
        'enforcement_requested': requested_enforcement or None,
        'degraded': bool(degraded_reason),
        'degraded_reason': degraded_reason,
        'limits': limits,
        'used': used,
        'remaining': remaining,
        'usage_ratio': usage_ratio,
        'overrun': bool(overrun_dims),
        'overrun_dimensions': overrun_dims,
        'underflow': bool(underflow_dims),
        'underflow_dimensions': underflow_dims,
        'on_overrun': on_overrun,
        'on_underflow': on_underflow,
        'note': task_budget.get('note'),
        'scope_sources': scope_sources,
        'hard_enforcement': level in HARD_ENFORCEMENT_LEVELS,
    }


def _sub(cap, used):
    try:
        return float(cap) - float(used)
    except (TypeError, ValueError):
        return 0


# 维度名 → used 字典键（time_seconds 在用量里叫 seconds，避免两套命名漂移）
_USAGE_KEYS = {
    'tokens': 'tokens',
    'time_seconds': 'seconds',
    'cost_usd': 'cost_usd',
    'turns': 'turns',
}


def _usage_key(dim: str) -> str:
    return _USAGE_KEYS.get(dim, dim)


def compile_for_task(task, *, hard_capable: bool = False, metered: bool = False,
                     now=None) -> Dict[str, Any]:
    """从 DB 聚合用量并编译（API/派发/MCP 共用入口）。"""
    from .task_budget_service import (
        attempts_seconds, cost_usd_for_task, metrics_tokens, turns_for_task,
    )

    usages = {
        'tokens': max(metrics_tokens(task.id),
                      _int(getattr(task, 'budget_used_tokens', None))),
        'seconds': max(attempts_seconds(task.id, now=now),
                       _int(getattr(task, 'budget_used_seconds', None))),
        'cost_usd': max(cost_usd_for_task(task.id),
                        _float(getattr(task, 'budget_used_cost_usd', None))),
        'turns': max(turns_for_task(task.id),
                     _int(getattr(task, 'budget_used_turns', None))),
    }
    return compile_budget(
        task, usages=usages, enforcement=getattr(task, 'budget_enforcement', None),
        hard_capable=hard_capable, metered=metered,
    )


def _int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _float(value):
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0
