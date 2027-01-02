"""
Agent Runtime Pull / Lease API
"""

import json
from datetime import timedelta
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from flask import Blueprint, g, current_app
from models import (
    db,
    AgentSecret,
    AgentSecretGrant,
    AgentTaskAttempt,
    AgentTaskAttemptState,
    AgentTaskLease,
    PersonalAgentProfile,
    Task,
    TaskStatus,
    Project,
)
from .base import ApiResponse, validate_json_request
from .agent_common import generate_id, now_utc, write_agent_audit, agent_session_required
from services.agent_working_schedule import evaluate_working_window
from services.agent_project_grants import effective_agent_project_ids
from services.workspace_runtime_policy import check_dispatch_capacity
from services.budget_service import check_budgets, raise_budget_exceeded
from services.lease_policy import effective_lease_ttl


agent_runtime_pull_bp = Blueprint('agent_runtime_pull', __name__)


def _capability_keys_for_secret(secret_type):
    normalized = str(secret_type or 'custom').strip().lower()
    mapping = {
        'api_key': ['credential.api.invoke'],
        'oauth_token': ['credential.oauth.invoke'],
        'session_cookie': ['credential.session.use'],
        'webhook_secret': ['credential.webhook.sign'],
        'custom': ['credential.custom.use'],
    }
    return mapping.get(normalized, ['credential.custom.use'])


def _build_secret_capability_ref(secret, source, grant=None):
    grant_payload = None
    if grant is not None:
        remaining_uses = None
        if grant.max_uses is not None:
            remaining_uses = max(int(grant.max_uses) - int(grant.used_count or 0), 0)
        grant_payload = {
            'grant_id': grant.grant_id,
            'from_agent_id': int(grant.from_agent_id),
            'to_agent_id': int(grant.to_agent_id),
            'grant_mode': grant.grant_mode,
            'status': grant.status,
            'max_uses': int(grant.max_uses) if grant.max_uses is not None else None,
            'used_count': int(grant.used_count or 0),
            'remaining_uses': remaining_uses,
            'expires_at': grant.expires_at.isoformat() if grant.expires_at else None,
            'task_id': int(grant.task_id) if grant.task_id is not None else None,
            'attempt_id': grant.attempt_id,
            'chain_id': int(grant.chain_id) if grant.chain_id is not None else None,
        }

    return {
        'secret_id': int(secret.id),
        'name': secret.name,
        'secret_type': secret.secret_type,
        'scope_type': secret.scope_type,
        'project_id': int(secret.project_id) if secret.project_id is not None else None,
        'source': source,
        'capability_keys': _capability_keys_for_secret(secret.secret_type),
        'allowed_actions': ['consume', 'proxy_execute'] if source == 'granted' else ['manage', 'consume', 'proxy_execute'],
        'grant': grant_payload,
    }


def _build_secret_capability_refs(agent):
    refs = []
    names = set()
    active_grant_ids = []

    owned_secrets = AgentSecret.query.filter_by(
        workspace_id=agent.workspace_id,
        agent_id=agent.id,
        is_active=True,
    ).all()
    for secret in owned_secrets:
        names.add(secret.name)
        refs.append(_build_secret_capability_ref(secret, source='owned', grant=None))

    now = now_utc()
    grant_rows = AgentSecretGrant.query.filter(
        AgentSecretGrant.workspace_id == agent.workspace_id,
        AgentSecretGrant.to_agent_id == agent.id,
        AgentSecretGrant.status == 'active',
        or_(
            AgentSecretGrant.expires_at.is_(None),
            AgentSecretGrant.expires_at > now,
        ),
    ).order_by(
        AgentSecretGrant.updated_at.desc(),
        AgentSecretGrant.id.desc(),
    ).all()
    for grant in grant_rows:
        secret = grant.secret
        if not secret or not secret.is_active:
            continue
        names.add(secret.name)
        active_grant_ids.append(grant.grant_id)
        refs.append(_build_secret_capability_ref(secret, source='granted', grant=grant))

    return sorted(names), refs, active_grant_ids


def _build_agent_profile(agent):
    active_secret_names, secret_capability_refs, active_grant_ids = _build_secret_capability_refs(agent)
    return {
        'id': agent.id,
        'workspace_id': agent.workspace_id,
        'name': agent.name,
        'display_name': agent.display_name or '',
        'description': agent.description or '',
        'capability_tags': agent.capability_tags or [],
        'allowed_project_ids': sorted(effective_agent_project_ids(agent)),
        'llm_provider': agent.llm_provider or '',
        'llm_model': agent.llm_model or '',
        'temperature': float(agent.temperature) if agent.temperature is not None else None,
        'top_p': float(agent.top_p) if agent.top_p is not None else None,
        'max_output_tokens': agent.max_output_tokens,
        'context_window_tokens': agent.context_window_tokens,
        'reasoning_mode': agent.reasoning_mode or 'balanced',
        'system_prompt': agent.system_prompt or '',
        'soul_markdown': agent.soul_markdown or '',
        'response_style': agent.response_style or {},
        'tool_policy': agent.tool_policy or {},
        'memory_policy': agent.memory_policy or {},
        'handoff_policy': agent.handoff_policy or {},
        'execution_mode': agent.execution_mode or 'external_pull',
        'runner_enabled': bool(agent.runner_enabled),
        'sandbox_profile': agent.sandbox_profile or 'standard',
        'sandbox_policy': agent.sandbox_policy or {'network_mode': 'whitelist', 'allowed_domains': []},
        'max_concurrency': agent.max_concurrency,
        'max_retry': agent.max_retry,
        'timeout_seconds': agent.timeout_seconds,
        'heartbeat_interval_seconds': agent.heartbeat_interval_seconds,
        'soul_version': agent.soul_version or 1,
        'config_version': agent.config_version or 1,
        'runner_config_version': agent.runner_config_version or 1,
        'active_secret_names': active_secret_names,
        'active_grant_ids': active_grant_ids,
        'secret_capability_refs': secret_capability_refs,
        'notification_channels': agent.notification_channels or {},
        'working_schedule': agent.working_schedule or {},
        # 个人代理身份：运行时据此轮询 /agent/personal/inbox 并把 persona +
        # 个人记忆召回注入 prompt。普通 Agent 这里是 null，行为完全不变。
        'personal_agent': _build_personal_agent_ref(agent),
    }


def _build_personal_agent_ref(agent):
    """若该 Agent 绑定了 Personal Agent profile，返回运行时需要的身份信息。

    实现细节在独立包 ``personal-agent`` 里；这里只做一层转发，保证
    pull 报文的形状由宿主控制，且普通 Agent 恒为 None（运行时短路）。
    """
    from api.personal_agent_host import build_personal_agent_ref
    return build_personal_agent_ref(agent)


def _resolve_accessible_project_ids(agent):
    granted = effective_agent_project_ids(agent)
    if granted:
        return sorted(granted)
    # None means no project restriction (omit the .in_(...) filter)
    return None


AUTO_RUN_DISABLED_REASON = 'auto_run_disabled'
AUTO_RUN_DISABLED_HINT = (
    '该 Agent 的「自动干活」已关闭：平台不会主动把新出现的 todo 派给它。'
    '在 Agent 运行配置里打开 auto_run_enabled 即可恢复自动领取；'
    '人工委派 / 编排显式指派给它的任务不受影响。'
)


def _record_pull_blocked(agent, gate, detail=None, task_id=None):
    """把 pull 路径上一次阻断写成持久化活动事件（节流、永不抛）。

    runtime 每几秒轮询一次 /agent/tasks/pull，被挡下的原因以前只有日志；
    这里落库后 overview 接口才能回答「开了自动干活为什么没干活」。
    """
    try:
        from services.auto_run_block_log import record_dispatch_blocked
        record_dispatch_blocked(
            workspace_id=getattr(agent, 'workspace_id', None),
            agent_id=getattr(agent, 'id', None),
            gate=gate,
            task_id=task_id,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 — 观测记录不得影响领取
        pass


def _is_explicitly_assigned_to_agent(task, agent_id):
    """任务是否被人/编排显式指派给这只 Agent（task.assignees 里的 agent 引用）。

    自动干活的开关是「新出现的 todo 我是否主动抢」的意愿声明，不是「派给我的活
    我也不接」的开关：人工委派（POST /tasks/<id>/delegate）与编排指定执行者写进
    assignees 之后，关掉开关的 Agent 仍应通过 pull 拿到属于自己的任务，否则
    「关掉自动干活 → 人工派活也收不到」会成为反直觉的黑洞。
    """
    try:
        want = int(agent_id)
    except (TypeError, ValueError):
        return False
    for ref in (task.assignees or []):
        if not isinstance(ref, dict):
            continue
        if str(ref.get('type') or '').strip().lower() != 'agent':
            continue
        try:
            if int(ref.get('id')) == want:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _tasks_with_attempt_history(task_ids):
    """这批任务里有过 AgentTaskAttempt 记录的 task_id 集合（含已非活跃的）。

    「有过 attempt」等于「这活已经进过某只 Agent 的手」：开关关闭只拦**新出现**
    的 todo，不拦续跑（租约过期后重新领回）——否则关掉开关会把在途工作也冻死。
    """
    if not task_ids:
        return set()
    rows = (
        db.session.query(AgentTaskAttempt.task_id)
        .filter(AgentTaskAttempt.task_id.in_(list(task_ids)))
        .distinct()
        .all()
    )
    return {int(r[0]) for r in rows}


def _auto_run_pass(task, agent, attempted_ids=None):
    """意愿门单任务判定：这只 Agent 现在该不该主动领这个任务。

    开关打开恒为 True。关闭时放行两类：有 attempt 历史的续跑任务、assignees
    显式指派给本 Agent 的任务；其余「新出现的 todo」不主动抢。
    """
    if bool(getattr(agent, 'auto_run_enabled', False)):
        return True
    if int(task.id) in (attempted_ids or ()):
        return True
    return _is_explicitly_assigned_to_agent(task, agent.id)


# 依赖门（dependency gate）：阻塞者到达任一终态即视为依赖解除。
# 语义取「排序约束」而非「价值前提」——任务图（如 epic 展开的目标任务图）
# 只用 blocked_by 保证先后序；阻塞者被取消后是否连带取消下游由规划者/人裁决，
# 派发不因幽灵前提让下游任务永久饥饿。
_DEPENDENCY_TERMINAL_STATUSES = (TaskStatus.DONE, TaskStatus.CANCELLED)


def _handoff_settle_seconds():
    """依赖解锁的交接沉降窗口（秒），AGENT_HANDOFF_SETTLE_SECONDS，默认 0 关闭。

    竞态背景：上游 commit 终态与交接产出写入（shared_context，通常由编排者
    或上游 Agent 随后写入）之间存在时间窗——空闲 Agent 在窗口内即可抢走
    下游任务，导致其 pull payload 里没有 upstream 交接数据。
    """
    try:
        return max(0, int(current_app.config.get('AGENT_HANDOFF_SETTLE_SECONDS', 0) or 0))
    except Exception:
        return 0


def _unsatisfied_blocker_ids(task, apply_settle=True):
    """返回该任务 blocked_by 中尚未解除的引用 id 列表（解除条件见 _DEPENDENCY_TERMINAL_STATUSES）。

    指向已删除任务的失效引用视为解除——依赖图残骸不应卡死派发。
    apply_settle=True（派发路径）时，已终态但仍在交接沉降窗口内的上游
    视为未解除；事件留痕路径（task_handoff）传 False，保持「终态即解锁」。
    """
    blocker_ids = []
    for raw in (task.blocked_by_task_ids or []):
        try:
            blocker_ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not blocker_ids:
        return []

    settle = _handoff_settle_seconds() if apply_settle else 0
    now = now_utc()
    rows = db.session.query(Task.id, Task.status, Task.updated_at).filter(Task.id.in_(blocker_ids)).all()
    rows_by_id = {int(row[0]): row for row in rows}

    def _still_blocked(blocker_id):
        row = rows_by_id.get(blocker_id)
        if row is None:
            # 失效引用视为解除
            return False
        status, updated_at = row[1], row[2]
        if status not in _DEPENDENCY_TERMINAL_STATUSES:
            return True
        if settle and updated_at is not None:
            try:
                elapsed = (now - updated_at).total_seconds()
            except TypeError:
                return True
            if elapsed < settle:
                return True
        return False

    return [blocker_id for blocker_id in blocker_ids if _still_blocked(blocker_id)]


def _build_pull_item(task, attempt_id, lease_id, lease_exp):
    """构造 pull 响应里的单条任务项（payload + 上游交接上下文）。

    项目绑定了仓库时追加两类字段，让 daemon 能把「任务 → 代码 → PR」走到无人值守：
    - payload.repo.work_branch / branch_prefix：任务工作分支名（daemon push 到这里）；
    - payload.lease_env：仓库凭据，经任务租约下发，daemon 仅以进程环境注入 git
      （不写 URL、不落盘），随任务结束失效。
    """
    try:
        content_payload = json.loads(task.content) if task.content else {}
        if not isinstance(content_payload, dict):
            content_payload = {"content": task.content}
    except Exception:
        content_payload = {"content": task.content}

    # 依赖交接：上游（blocked_by）任务的 shared_context 随派发注入，
    # 下游 Agent 无需显式拉取即可拿到上游产出（读取失败不阻断派发）
    upstream = []
    try:
        from services.task_handoff import upstream_context_entries
        upstream = upstream_context_entries(task)
    except Exception:
        upstream = []

    content_payload, lease_env = _enrich_repo_dispatch(task, content_payload)
    task_budget = _build_task_budget(task)
    # metered 等级（§3.5.1）：网关启用时给本次 attempt 签发单任务凭据，并把
    # ANTHROPIC_BASE_URL 指到平台网关。Agent 进程拿不到上游 key，流量必须过
    # 平台才能被计量与切断——这是唯一真正「保证」的等级。
    gateway_env, enforcement_hint = _attach_gateway_env(task, attempt_id)
    if gateway_env:
        lease_env = {**(lease_env or {}), **gateway_env}

    return {
        'task_id': task.id,
        'attempt_id': attempt_id,
        'lease_id': lease_id,
        'lease_expires_at': lease_exp.isoformat(),
        'payload': {
            'title': task.title,
            'priority': task.priority.value if task.priority else None,
            'tags': task.tags or [],
            **content_payload,
            # 平台权威字段放在展开之后，不被任务内容覆盖
            'dod': task.dod or [],
            # 任务级预算：Agent 执行前就知道「这次大概能花多少」。
            # 与作用域预算（budgets 表）互补——那个决定停止派发，这个决定执行力度。
            **({'budget': task_budget} if task_budget else {}),
            **({'lease_env': lease_env} if lease_env else {}),
            **({'enforcement': enforcement_hint} if enforcement_hint else {}),
        },
        **({'upstream': upstream} if upstream else {}),
    }


def _attach_gateway_env(task, attempt_id):
    """网关启用且任务有预算时签发凭据并返回 env；否则返回空。

    enforcement_hint 告诉 daemon 本次强制等级（metered / enforced），
    与平台侧编译结果一致——不允许静默声称 metered。
    """
    from services import llm_gateway as gw

    if not gw.enabled():
        return {}, None
    try:
        from services.task_budget_compiler import budget_dict_for, budget_to_legacy_columns
        budget = budget_dict_for(task)
    except Exception:  # noqa: BLE001
        budget = {}
    if not budget:
        return {}, None

    try:
        from models import LlmGatewayToken, db as _db
        row, raw = LlmGatewayToken.issue(
            workspace_id=int(task.project.organization_id),
            task_id=int(task.id),
            attempt_id=str(attempt_id or ''),
            agent_id=None,
            ttl_seconds=3600,
        )
        _db.session.add(row)
        _db.session.commit()
    except Exception as exc:  # noqa: BLE001 - 签发失败降级，不阻断派发
        current_app.logger.warning(
            'dispatch.gateway_token_issue_failed task_id=%s error=%s', task.id, exc)
        return {}, 'enforced'

    env = {
        # daemon 的 cli_engines 会把 base_url / auth_token 透传给子进程
        'ANTHROPIC_BASE_URL': _gateway_base_url(),
        'ANTHROPIC_AUTH_TOKEN': raw,
        # 原始上游 key 一律从子进程环境里剥掉（否则 Agent 可以绕过网关直连）
        'ANTHROPIC_API_KEY': '',
        'GATEWAY_TOKEN_ID': str(row.id),
    }
    return env, 'metered'


def _gateway_base_url() -> str:
    """平台网关对 Agent 的地址（与 daemon 的 API_BASE_URL 同源）。"""
    import os
    base = str(os.environ.get('LLM_GATEWAY_PUBLIC_BASE_URL') or '').strip()
    if base:
        return base.rstrip('/') + '/llm-gateway'
    # 缺省用请求的 host，保证同机/反代场景都能用
    try:
        from flask import request as _req
        return _req.host_url.rstrip('/') + '/todo-for-ai/api/v1/llm-gateway'
    except Exception:  # noqa: BLE001
        return '/todo-for-ai/api/v1/llm-gateway'


def _build_task_budget(task):
    """把任务预算编译成 daemon/Agent 可直接消费的结构（BUDGET_CONTROL_DESIGN §2.4）。

    给出目标额度与**当前已用**（跨 attempt 累计：上次失败重试消耗也算，
    否则 Agent 每次重试都以为从零开始，实际早已超支）。已用口径与
    services.task_budget_service 一致：llm_call_metrics 聚合优先，
    Agent 回报值兜底。

    同时下发 v2 维度（cost/turns/min）、强制等级与引擎可用的硬闸清单，
    daemon 据此决定「能不能真的拦住」。无预算时返回 None（不增加 payload 体积）。
    """
    from services.task_budget_compiler import budget_dict_for, compile_for_task

    task_budget = budget_dict_for(task)
    if not task_budget:
        return None
    policy = getattr(task, 'budget_policy', None) or {}
    if not isinstance(policy, dict):
        policy = {}

    budget = {
        'tokens': int(task_budget['tokens_max']) if task_budget.get('tokens_max') else None,
        'time_seconds': int(task_budget['time_seconds_max']) if task_budget.get('time_seconds_max') else None,
        'on_overrun': str(task_budget.get('on_overrun') or policy.get('on_overrun') or 'report'),
    }
    for key, api_key in (('cost_usd_max', 'cost_usd'),
                         ('turns_max', 'turns'),
                         ('tokens_min', 'tokens_min'),
                         ('time_seconds_min', 'time_seconds_min')):
        if task_budget.get(key):
            budget[api_key] = task_budget[key]
    if task_budget.get('on_underflow'):
        budget['on_underflow'] = task_budget['on_underflow']
    note = task_budget.get('note') or policy.get('note')
    if note:
        budget['note'] = str(note)[:500]

    try:
        compiled = compile_for_task(task)
        budget['used'] = {
            'tokens': compiled['used']['tokens'],
            'seconds': compiled['used']['seconds'],
            'cost_usd': compiled['used']['cost_usd'],
            'turns': compiled['used']['turns'],
        }
        budget['remaining'] = compiled['remaining']
        budget['overrun'] = compiled['overrun']
        budget['underflow'] = compiled['underflow']
        budget['enforcement'] = compiled['enforcement']
        # 引擎可用的硬闸清单：daemon 据此决定追加哪些 CLI 参数/挂哪些 hook，
        # 不具备时不假装能拦（§2.5 不允许静默降级）。
        budget['enforcement_hints'] = {
            'cli_max_turns': bool(budget.get('turns')),
            'cli_max_budget_usd': bool(budget.get('cost_usd')),
            'hook_token_gate': bool(budget.get('tokens')),
            'hard_timeout': bool(budget.get('time_seconds')),
        }
    except Exception as exc:  # noqa: BLE001 - 用量聚合失败不阻断派发，Agent 拿目标额度也能干活
        current_app.logger.warning(
            "dispatch.task_budget_usage_failed task_id=%s error=%s",
            getattr(task, 'id', None), exc)
    return budget


def _enrich_repo_dispatch(task, payload):
    """绑定仓库的项目：给任务 payload 补工作分支名与仓库凭据。

    凭据来源与平台侧建 PR 相同（services.github_client.resolve_token：
    App installation → 绑定 token → GITHUB_TOKEN），因此 daemon 推上去的分支
    平台一定能开 PR。没有绑定或解析失败的仓库任务保持原样（不阻断派发）。
    """
    payload = payload or {}
    repo_dir_declared = payload.get('repo')
    try:
        from models import ProjectRepoBinding
        project = getattr(task, 'project', None)
        project_id = getattr(task, 'project_id', None)
        if project_id is None or project is None:
            return payload, {}
        binding = ProjectRepoBinding.query.filter_by(project_id=project_id).first()
        if not binding:
            return payload, {}

        # 只对声明了 repo 的任务补分支；未声明的任务不臆造仓库操作
        if not isinstance(repo_dir_declared, dict):
            return payload, {}

        from services.github_client import resolve_token
        token = resolve_token(binding)
        if not token:
            return payload, {}

        repo_spec = dict(repo_dir_declared)
        if not str(repo_spec.get('url') or '').strip():
            repo_spec['url'] = f"https://github.com/{binding.repo_full_name}.git"
        if not str(repo_spec.get('ref') or '').strip():
            repo_spec['ref'] = binding.default_branch or 'main'
        repo_spec.setdefault('credential_env', REPO_CREDENTIAL_ENV)
        if not str(repo_spec.get('work_branch') or '').strip():
            repo_spec['work_branch'] = f"todo4ai/task-{int(task.id)}"
        payload = {**payload, 'repo': repo_spec}
        return payload, {REPO_CREDENTIAL_ENV: token}
    except Exception as e:
        current_app.logger.warning(
            "dispatch.repo_enrich_failed task_id=%s error=%s", getattr(task, 'id', None), e)
        return payload, {}


REPO_CREDENTIAL_ENV = 'TODO4AI_REPO_TOKEN'


def _fetch_next_task(agent):
    """返回 (task, blocked_skipped, placement_report)：候选中因依赖未解除被跳过的任务数。

    跨机器放置门：任务 placement（region/labels/node_key）不满足本 Agent 绑定节点
    的候选被跳过（见 services.execution_nodes），skip 原因是可观测的——空手而归的
    Agent 能看到「有 N 个任务因为本机不在目标地域而没派给我」，而不是无理由空转。
    """
    from services.execution_nodes import node_placement_filter

    project_ids = _resolve_accessible_project_ids(agent)
    if project_ids == []:
        return None, 0, {'blocked': 0, 'reasons': {}, 'agent_node': None}

    now = now_utc()
    filters = [
        Task.is_ai_task.is_(True),
        Task.status.in_([TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.REVIEW]),
        or_(
            Project.organization_id == agent.workspace_id,
            # 兼容：项目未挂组织时，允许 owner_id 直接写组织 ID 的存量任务
            and_(
                Project.organization_id.is_(None),
                Task.owner_id == agent.workspace_id,
            ),
        ),
    ]
    if project_ids is not None:
        filters.append(Task.project_id.in_(project_ids))
    # Newest tasks first so performance-test backfill does not starve real tasks
    query = (
        Task.query.join(Project, Task.project_id == Project.id)
        .filter(*filters)
        .order_by(Task.id.desc())
    )

    blocked_skipped = 0
    candidates = query.limit(30).all()
    candidates, placement_report = node_placement_filter(candidates, agent)
    if not candidates:
        return None, 0, placement_report

    # 自动干活意愿门的已知放行集合：有 attempt 历史的续跑任务才需要查库，开关
    # 打开时不必查（下面 _auto_run_pass 恒真）。
    attempted_ids = (
        set() if bool(getattr(agent, 'auto_run_enabled', False))
        else _tasks_with_attempt_history([t.id for t in candidates])
    )
    auto_run_skipped = 0

    for task in candidates:
        active_lease = AgentTaskLease.query.filter(
            AgentTaskLease.task_id == task.id,
            AgentTaskLease.active.is_(True),
            AgentTaskLease.expires_at > now,
        ).first()
        # 任何未过期的活跃租约都视为「正在被某 Agent 执行」，跳过。
        # 租约过期由下面的惰性清理兜底，届时任务重新进入候选。
        if active_lease:
            continue
        # 预算耗尽门：任务已超支且策略为 stop/ask 时不再派发——否则
        # 「failed → REVIEW → 重新领走」会无限重派、每轮继续烧预算
        # （LIVE 实测暴露：30 秒一轮重派了 6 次）。策略为 report 时仍可派。
        if _task_budget_exhausted(task):
            continue
        if _unsatisfied_blocker_ids(task):
            blocked_skipped += 1
            continue
        # 自动干活意愿门放在最后：先排除「事实上派不出去」的候选（活跃租约 /
        # 超支 / 依赖未解除），剩下的才可能是「关着开关所以没抢」。否则把依赖
        # 或预算挡下的任务算成「因开关关闭而跳过」，会给出错误的阻断提示。
        # 这里是「意愿」判断而不是「能不能」——开关关闭只拦新出现的 todo，
        # 已进过某只 Agent 手的续跑、显式指派给本 Agent 的任务仍要放行。
        if not _auto_run_pass(task, agent, attempted_ids):
            auto_run_skipped += 1
            continue
        placement_report = {**placement_report, 'auto_run_skipped': auto_run_skipped}
        return task, blocked_skipped, placement_report

    placement_report = {**placement_report, 'auto_run_skipped': auto_run_skipped}
    return None, blocked_skipped, placement_report


def _task_budget_exhausted(task) -> bool:
    """任务级预算是否已耗尽且不允许继续执行（stop/ask 策略）。

    纯读编译结果；聚合失败时按「未耗尽」放行（派发主链路不能被预算查询拖垮）。
    """
    try:
        from services.task_budget_compiler import budget_dict_for, compile_for_task
        if not budget_dict_for(task):
            return False
        compiled = compile_for_task(task)
        if not compiled.get('overrun'):
            return False
        return str(compiled.get('on_overrun') or 'report') in ('stop', 'ask')
    except Exception:  # noqa: BLE001
        return False


@agent_runtime_pull_bp.route('/agent/tasks/pull', methods=['POST'])
@agent_session_required
def pull_tasks():
    agent = g.current_agent
    data = validate_json_request(optional_fields=['max_tasks'])
    if isinstance(data, tuple):
        return data

    max_tasks = 1
    if data and 'max_tasks' in data:
        try:
            max_tasks = max(1, min(int(data['max_tasks']), 10))
        except Exception:
            return ApiResponse.error('max_tasks must be integer', 400).to_response()

    # ── 工作时间区间门：区间外不派发新任务（返回 next_window_at 供 runtime 安排唤醒）──
    schedule = agent.working_schedule or {}
    evaluation = evaluate_working_window(schedule)
    if not evaluation['in_window']:
        _record_pull_blocked(agent, 'working_window', {
            'next_window_at': evaluation.get('next_window_at'),
        })
        return ApiResponse.success(
            {
                'agent_profile': _build_agent_profile(agent),
                'tasks': [],
                'working_window': {
                    'blocked': True,
                    'in_window': False,
                    'next_window_at': evaluation.get('next_window_at'),
                },
            },
            'Outside agent working window',
        ).to_response()

    # ── 编排并发门：工作区「同时干活」Agent 数达到上限时，不在岗的
    #    Agent 不再领取新任务（已在岗者不受影响，可继续领）──
    capacity = check_dispatch_capacity(int(agent.workspace_id), int(agent.id))
    if not capacity['allowed']:
        _record_pull_blocked(agent, 'capacity', {
            'active_agents': capacity['active_agents'],
            'limit': capacity['limit'],
        })
        return ApiResponse.success(
            {
                'agent_profile': _build_agent_profile(agent),
                'tasks': [],
                'orchestration': {
                    'blocked': True,
                    'reason': capacity['reason'],
                    'active_agents': capacity['active_agents'],
                    'limit': capacity['limit'],
                },
            },
            'Workspace agent concurrency limit reached',
        ).to_response()

    # ── 额度熔断门：该 Agent 的 LLM token 额度/计费耗尽时停止派发 ──
    from services.quota_guard import has_pending_quota_block

    if has_pending_quota_block(agent.id):
        _record_pull_blocked(agent, 'quota_blocked')
        return ApiResponse.success(
            {
                'agent_profile': _build_agent_profile(agent),
                'tasks': [],
                'quota_block': {
                    'blocked': True,
                    'reason': 'token_quota_exhausted',
                    'hint': '该 Agent 的 LLM API 额度/计费已耗尽，派发已熔断；请充值或更换 key 后复跑。',
                },
            },
            'Task dispatch blocked: token quota exhausted',
        ).to_response()

    # ── 预算门（P2.6）：agent/workspace 维度超限则停止派发并走审批队列 ──
    budget_block = None
    next_task, blocked_skipped_total, placement_report = _fetch_next_task(agent)
    if next_task:
        violations = check_budgets(
            workspace_id=int(agent.workspace_id),
            agent_id=int(agent.id),
            project_id=int(next_task.project_id) if next_task.project_id else None,
        )
        if violations:
            raise_budget_exceeded(
                workspace_id=int(agent.workspace_id),
                violations=violations,
                context={'agent_id': int(agent.id), 'task_id': int(next_task.id)},
            )
            budget_block = {
                'blocked': True,
                'violations': violations,
                'task_id': int(next_task.id),
            }

    if budget_block:
        _record_pull_blocked(agent, 'budget', {
            'violations': len(budget_block.get('violations') or []),
        }, task_id=budget_block.get('task_id'))
        return ApiResponse.success(
            {
                'agent_profile': _build_agent_profile(agent),
                'tasks': [],
                'budget_block': budget_block,
            },
            'Task dispatch blocked by budget',
        ).to_response()

    # ── 自动干活意愿门：开关关闭的 Agent 不主动领单，但续跑与显式指派放行 ──
    # 放在预算门之后，是为了让「有钱但没意愿」的 Agent 优先看到预算问题（金额
    # 类阻断比意愿更紧急）。开关只表达「新出现的 todo 是否主动抢」：已经进过
    # attempt 的续跑任务、人工委派或编排显式指派到它名下的任务已在
    # _fetch_next_task 的候选过滤里被放行（所以 next_task 非空即意味着「有属于
    # 它的活」，不受此处阻断）；只有「确实有候选被意愿门挡下、且没有剩下可派
    # 任务」时才显式告知原因，避免把依赖/放置门挡下的空手而归错报成开关问题。
    if (
        not bool(agent.auto_run_enabled)
        and next_task is None
        and (placement_report.get('auto_run_skipped') or 0) > 0
    ):
        _record_pull_blocked(agent, AUTO_RUN_DISABLED_REASON, {
            'skipped_new_todos': placement_report.get('auto_run_skipped') or 0,
        })
        block_data = {
            'agent_profile': _build_agent_profile(agent),
            'tasks': [],
            'auto_run': {
                'blocked': True,
                'reason': AUTO_RUN_DISABLED_REASON,
                'hint': AUTO_RUN_DISABLED_HINT,
            },
        }
        if blocked_skipped_total:
            # 同一轮里还有任务是被依赖门挡下的：一起说明，别让用户以为全是开关问题
            block_data['dependency_gate'] = {
                'blocked': True,
                'skipped_blocked': blocked_skipped_total,
            }
        return ApiResponse.success(
            block_data,
            'Task dispatch blocked: auto-run disabled for this agent',
        ).to_response()

    items = []
    now = now_utc()
    for round_index in range(max_tasks):
        # 第一轮复用预算门已取的任务，后续轮重新拉取
        if round_index == 0:
            task = next_task
        else:
            task, skipped_blocked, placement_report = _fetch_next_task(agent)
            blocked_skipped_total += skipped_blocked
        if not task:
            break

        attempt_id = generate_id('att')
        lease_id = generate_id('lea')
        lease_exp = now + timedelta(seconds=effective_lease_ttl(agent_id=agent.id))

        # Expire any stale active lease on this task to satisfy unique constraint.
        # The DB has a unique index on (task_id, active) so we must avoid duplicate
        # inactive rows – delete the stale lease if another inactive row already exists.
        stale_lease = AgentTaskLease.query.filter(
            AgentTaskLease.task_id == task.id,
            AgentTaskLease.active.is_(True),
            AgentTaskLease.expires_at <= now,
        ).first()
        if stale_lease:
            inactive_exists = AgentTaskLease.query.filter(
                AgentTaskLease.task_id == task.id,
                AgentTaskLease.active.is_(False),
            ).first()
            if inactive_exists:
                db.session.delete(stale_lease)
            else:
                stale_lease.active = False
            db.session.flush()

        attempt = AgentTaskAttempt(
            attempt_id=attempt_id,
            task_id=task.id,
            agent_id=agent.id,
            workspace_id=agent.workspace_id,
            state=AgentTaskAttemptState.ACTIVE,
            lease_id=lease_id,
            started_at=now,
            created_by=f'agent:{agent.id}',
        )
        lease = AgentTaskLease(
            lease_id=lease_id,
            task_id=task.id,
            attempt_id=attempt_id,
            agent_id=agent.id,
            workspace_id=agent.workspace_id,
            expires_at=lease_exp,
            active=True,
            created_by=f'agent:{agent.id}',
        )

        db.session.add(attempt)
        db.session.add(lease)

        if task.status == TaskStatus.TODO:
            task.status = TaskStatus.IN_PROGRESS

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            continue

        write_agent_audit(
            event_type='task.leased',
            actor_type='agent',
            actor_id=agent.id,
            target_type='task',
            target_id=task.id,
            workspace_id=agent.workspace_id,
            payload={'attempt_id': attempt_id, 'lease_id': lease_id},
        )
        db.session.commit()

        # Parse task.content as JSON for AI payload, fallback to wrapping raw content
        items.append(_build_pull_item(task, attempt_id, lease_id, lease_exp))

    response_data = {
        'agent_profile': _build_agent_profile(agent),
        'tasks': items,
    }
    if placement_report.get('auto_run_skipped'):
        # 意愿门可观测性：开关关闭时，本次有「新出现但你没开自动干活」的 todo
        # 被跳过——告知而非阻断，Agent 能解释自己为什么空手而归。
        response_data['auto_run'] = {
            'blocked': False,
            'enabled': False,
            'reason': AUTO_RUN_DISABLED_REASON,
            'hint': AUTO_RUN_DISABLED_HINT,
            'skipped_new_todos': placement_report['auto_run_skipped'],
        }
    if blocked_skipped_total:
        # 依赖门可观测性：本次有候选任务因前置依赖未解除被跳过（非阻塞，仅告知）。
        # Agent/调用方可据此理解「明明有 TODO 却没派到任务」的空手而归。
        response_data['dependency_gate'] = {
            'blocked': True,
            'skipped_blocked': blocked_skipped_total,
        }

    # 放置门可观测性：跨机器任务因本 Agent 绑定节点不在目标地域/缺标签而被跳过。
    # 只在该 Agent 确实错过了任务时下发，避免正常单机部署的响应膨胀。
    if placement_report.get('blocked'):
        response_data['placement_gate'] = {
            'blocked': True,
            'skipped': placement_report['blocked'],
            'reasons': placement_report['reasons'],
            'agent_node': placement_report.get('agent_node'),
        }

    return ApiResponse.success(
        response_data,
        'Tasks pulled successfully',
    ).to_response()


@agent_runtime_pull_bp.route('/agent/tasks/<int:task_id>/lease/renew', methods=['POST'])
@agent_session_required
def renew_lease(task_id):
    agent = g.current_agent
    data = validate_json_request(required_fields=['attempt_id', 'lease_id'])
    if isinstance(data, tuple):
        return data

    lease = AgentTaskLease.query.filter_by(
        task_id=task_id,
        attempt_id=data['attempt_id'],
        lease_id=data['lease_id'],
        agent_id=agent.id,
        active=True,
    ).first()
    if not lease:
        return ApiResponse.error('LEASE_NOT_OWNER', 409).to_response()

    now = now_utc()
    if lease.expires_at <= now:
        lease.active = False
        db.session.commit()
        return ApiResponse.error('LEASE_EXPIRED', 409).to_response()

    lease.expires_at = now + timedelta(seconds=effective_lease_ttl(agent_id=agent.id))
    lease.version += 1
    db.session.commit()

    # 交互式取消的兜底通道：任务已被用户取消时随续约响应告知 daemon
    # （WS cancel_task 命令只覆盖在线场景；daemon 据此终止子进程并按
    # cancelled 提交，不必等租约超时被平台回收）。
    cancel_requested = False
    task_row = db.session.get(Task, task_id)
    if task_row is not None:
        cancel_requested = task_row.status == TaskStatus.CANCELLED

    # 预算兜底通道（BUDGET_CONTROL_DESIGN §3.3）：超支且策略为 stop/ask 时随
    # 续约下发信号。daemon 据此停子进程——不依赖 WS 在线，也不依赖 Agent 自觉。
    budget_signal = None
    if task_row is not None:
        try:
            from services.task_budget_enforcement import lease_signal
            budget_signal = lease_signal(task_row)
        except Exception as exc:  # noqa: BLE001 - 信号失败不影响续约
            current_app.logger.warning(
                "lease.budget_signal_failed task_id=%s error=%s", task_id, exc)

    data = {
        'lease_id': lease.lease_id,
        'lease_expires_at': lease.expires_at.isoformat(),
        'cancel_requested': cancel_requested,
    }
    if budget_signal:
        data['budget_exceeded'] = budget_signal

    return ApiResponse.success(
        data,
        'Lease renewed successfully',
    ).to_response()


@agent_runtime_pull_bp.route('/agent/tasks/<int:task_id>/lease/release', methods=['POST'])
@agent_session_required
def release_lease(task_id):
    """主动释放任务租约。"""
    agent = g.current_agent
    data = validate_json_request(required_fields=['attempt_id', 'lease_id'])
    if isinstance(data, tuple):
        return data

    lease = AgentTaskLease.query.filter_by(
        task_id=task_id,
        attempt_id=data['attempt_id'],
        lease_id=data['lease_id'],
        agent_id=agent.id,
    ).first()
    if not lease:
        return ApiResponse.error('LEASE_NOT_OWNER', 409).to_response()

    if not lease.active:
        return ApiResponse.success(
            {
                'lease_id': lease.lease_id,
                'released_at': lease.updated_at.isoformat() if lease.updated_at else None,
                'was_active': False,
            },
            'Lease already released',
        ).to_response()

    now = now_utc()
    if lease.expires_at <= now:
        lease.active = False
        db.session.commit()
        return ApiResponse.error('LEASE_EXPIRED', 409).to_response()

    lease.active = False
    lease.version += 1
    db.session.commit()

    write_agent_audit(
        event_type='task.lease_released',
        actor_type='agent',
        actor_id=agent.id,
        target_type='task',
        target_id=task_id,
        workspace_id=agent.workspace_id,
        payload={
            'attempt_id': data['attempt_id'],
            'lease_id': lease.lease_id,
        },
    )
    db.session.commit()

    return ApiResponse.success(
        {
            'lease_id': lease.lease_id,
            'released_at': now.isoformat(),
            'was_active': True,
        },
        'Lease released successfully',
    ).to_response()
