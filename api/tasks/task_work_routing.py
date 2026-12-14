"""任务派发路由相关的规范化：能力要求与放置约束。

从 `tasks/shared.py` 抽出（该文件已达 900+ 行硬上限）。这两项是**派发依据**：
入口归一化决定「能力名大小写/分隔符」是否一致，也决定非法 placement 会不会
悄悄进入跨机器路由。
"""

def _normalize_required_capabilities(raw):
    """任务能力要求：字符串（逗号/空格分隔）或数组 → 去重小写列表。

    返回 (value, error)。派发器按小写能力名精确/别名匹配，因此入口统一归一化，
    避免「Python」与「python」被当成两种能力。
    """
    if raw in (None, '', []):
        return [], None
    if isinstance(raw, str):
        items = [v for v in raw.replace('，', ',').split(',') if v.strip()]
        # 也接受空格分隔的写法
        if len(items) == 1 and ' ' in items[0].strip():
            items = items[0].split()
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return None, 'required_capabilities must be a string or array'
    out, seen = [], set()
    for item in items:
        text = str(item).strip().lower()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out, None


def _normalize_task_placement(raw):
    """任务放置约束（跨机器路由）：复用执行节点的规范化与校验。"""
    if raw in (None, '', {}):
        return {}, None
    try:
        from services.execution_nodes import normalize_placement
        return normalize_placement(raw), None
    except ValueError as exc:
        return None, str(exc)
    except Exception:  # noqa: BLE001 — 规范化不可用时退回原值，但不静默接受非法结构
        if not isinstance(raw, dict):
            return None, 'placement must be an object'
        return raw, None


def apply_routing_fields_on_create(data):
    """创建任务的派发字段：返回 (kwargs_patch, error)。"""
    caps, caps_error = _normalize_required_capabilities(data.get('required_capabilities'))
    if caps_error:
        return None, caps_error
    placement, placement_error = _normalize_task_placement(data.get('placement'))
    if placement_error:
        return None, placement_error
    patch = {'required_capabilities': caps, 'placement': placement}
    budget_patch, budget_error = normalize_task_budget(data)
    if budget_error:
        return None, budget_error
    patch.update(budget_patch)
    return patch, None


def apply_routing_fields_on_update(task, data, changes):
    """更新任务的派发字段：就地写入并记录变更；返回 error 或 None。"""
    if 'required_capabilities' in data:
        caps, caps_error = _normalize_required_capabilities(data.get('required_capabilities'))
        if caps_error:
            return caps_error
        if caps != (task.required_capabilities or []):
            changes.append(('required_capabilities', task.required_capabilities, caps))
            task.required_capabilities = caps
    if 'placement' in data:
        placement, placement_error = _normalize_task_placement(data.get('placement'))
        if placement_error:
            return placement_error
        if placement != (task.placement or {}):
            changes.append(('placement', task.placement, placement))
            task.placement = placement
    budget_patch, budget_error = normalize_task_budget(data)
    if budget_error:
        return budget_error
    for field, value in budget_patch.items():
        if getattr(task, field, None) != value:
            changes.append((field, getattr(task, field, None), value))
            setattr(task, field, value)
    return None


def normalize_task_budget(data):
    """任务级预算：返回 (patch, error)。支持 v2 结构 + 旧三列双向映射。

    - v2 键（``budget`` 对象）：tokens_max / tokens_min / time_seconds_max /
      time_seconds_min / cost_usd_max / turns_max / on_overrun / on_underflow / note；
    - 旧键（``token_budget`` / ``time_budget_seconds`` / ``budget_policy``）仍接受，
      写入时同步到 v2 ``budget``，保证读侧口径唯一；
    - 数值必须是非负整数/正浮点或 null（0 视为未设置）；on_overrun ∈
      report|stop|ask，on_underflow ∈ report|ask。
    """
    patch = {}
    token_budget = data.get('token_budget')
    if token_budget is not None:
        try:
            value = int(token_budget)
        except (TypeError, ValueError):
            return None, 'token_budget must be a non-negative integer'
        if value < 0:
            return None, 'token_budget must be a non-negative integer'
        patch['token_budget'] = value or None

    time_budget = data.get('time_budget_seconds')
    if time_budget is not None:
        try:
            value = int(time_budget)
        except (TypeError, ValueError):
            return None, 'time_budget_seconds must be a non-negative integer'
        if value < 0:
            return None, 'time_budget_seconds must be a non-negative integer'
        patch['time_budget_seconds'] = value or None

    policy = data.get('budget_policy')
    if policy is not None:
        if not isinstance(policy, dict):
            return None, 'budget_policy must be an object'
        on_overrun = str(policy.get('on_overrun') or 'report').strip().lower()
        if on_overrun not in ('report', 'stop', 'ask'):
            return None, 'budget_policy.on_overrun must be report, stop or ask'
        cleaned = {'on_overrun': on_overrun}
        if policy.get('note'):
            cleaned['note'] = str(policy['note'])[:500]
        patch['budget_policy'] = cleaned

    budget = data.get('budget')
    if budget is not None:
        if not isinstance(budget, dict):
            return None, 'budget must be an object'
        from services.task_budget_compiler import normalize_budget_dict
        cleaned = normalize_budget_dict(budget)
        for key in ('on_overrun', 'on_underflow'):
            if key in budget:
                raw = str(budget.get(key) or '').strip().lower()
                allowed = ('report', 'stop', 'ask') if key == 'on_overrun' else ('report', 'ask')
                if raw not in allowed:
                    return None, f'budget.{key} must be one of {", ".join(allowed)}'
                cleaned[key] = raw
        if cleaned:
            patch['budget'] = cleaned

    if data.get('budget_enforcement') is not None:
        level = str(data.get('budget_enforcement') or '').strip().lower()
        if level not in ('metered', 'enforced', 'observed', 'unverified'):
            return None, 'budget_enforcement must be metered, enforced, observed or unverified'
        patch['budget_enforcement'] = level

    # 旧三列 → v2：读侧以 budget 为准，这里在写侧同步，避免两套事实长期漂移
    if 'budget' not in patch and ('token_budget' in patch or 'time_budget_seconds' in patch
                                  or 'budget_policy' in patch):
        seed = dict(patch.get('budget') or {})
        if patch.get('token_budget'):
            seed['tokens_max'] = patch['token_budget']
        if patch.get('time_budget_seconds'):
            seed['time_seconds_max'] = patch['time_budget_seconds']
        if patch.get('budget_policy'):
            seed['on_overrun'] = patch['budget_policy'].get('on_overrun', 'report')
            if patch['budget_policy'].get('note'):
                seed['note'] = patch['budget_policy']['note']
        if seed:
            from services.task_budget_compiler import normalize_budget_dict
            patch['budget'] = normalize_budget_dict(seed)
    elif 'budget' in patch and patch['budget']:
        # v2 → 旧三列：保持旧客户端读到的值一致
        from services.task_budget_compiler import budget_to_legacy_columns
        legacy = budget_to_legacy_columns(patch['budget'])
        patch.setdefault('token_budget', legacy['token_budget'])
        patch.setdefault('time_budget_seconds', legacy['time_budget_seconds'])
        patch.setdefault('budget_policy', legacy['budget_policy'])
    return patch, None


# 任务创建/更新接口共享的白名单（此前两处各写一份，容易漏项）。
TASK_ROUTING_OPTIONAL_FIELDS = (
    'required_capabilities', 'placement',
    'token_budget', 'time_budget_seconds', 'budget_policy',
    'budget', 'budget_enforcement',
)


def validate_dod_payload(dod):
    """校验 DoD 载荷：[{type, value}]；返回 (normalized, error)。

    从 routes_tasks 移出（纯函数，无路由依赖），避免超长文件继续膨胀。
    """
    from models import TaskEvidenceRecord
    if not isinstance(dod, list):
        return None, "dod must be an array of {type, value} objects"
    normalized = []
    for item in dod:
        if not isinstance(item, dict):
            return None, "each dod item must be an object"
        dod_type = str(item.get('type') or '').strip().lower()
        if dod_type not in TaskEvidenceRecord.TYPES:
            return None, f"invalid dod type: {dod_type!r} (allowed: {', '.join(TaskEvidenceRecord.TYPES)})"
        normalized.append({
            'type': dod_type,
            'value': str(item.get('value') or item.get('description') or '')[:500],
        })
    return normalized, None
