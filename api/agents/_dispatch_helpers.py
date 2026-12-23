"""
Shared dispatch-policy and assignment helpers.

Used by both the task operation submodules (task_handoffs) and dispatch.py.
Extracted from the former task_operations.py monolith to avoid circular
imports once the task routes were split across multiple modules.
"""

import json
from datetime import datetime, timedelta

from ._shared import (
    db,
    Agent,
    AgentKind,
    AgentRun,
    AgentRunStatus,
    AgentStatus,
    Project,
    Task,
    TaskAssignment,
    TaskAssignmentState,
    TaskStatus,
    build_task_snapshot,
    active_assignment_filter,
    expire_stale_assignments_for_task,
    find_active_assignment,
    list_project_agents,
    user_can_edit_project,
    user_can_use_agent_in_shared_project,
    user_editable_project_ids,
)


def cancel_assignment_for_handoff(assignment, now):
    """Cancel an active assignment because its work is being handed off."""
    assignment.state = TaskAssignmentState.CANCELLED
    assignment.completed_at = now
    db.session.add(assignment)

    run = (
        AgentRun.query.filter_by(assignment_id=assignment.id)
        .order_by(AgentRun.started_at.desc())
        .first()
    )
    if run and run.status in [AgentRunStatus.RUNNING, AgentRunStatus.WAITING_HUMAN]:
        run.status = AgentRunStatus.CANCELLED
        run.ended_at = now
        db.session.add(run)

    return run


def create_assignment_with_run(task, agent, current_user, now, lease_seconds, run_metadata):
    """Create a CLAIMED assignment plus its RUNNING execution run for an Agent."""
    assignment = TaskAssignment(
        task_id=task.id,
        agent_id=agent.id,
        assigned_by_user_id=current_user.id,
        state=TaskAssignmentState.CLAIMED,
        lease_expires_at=now + timedelta(seconds=lease_seconds),
        claimed_at=now,
        last_heartbeat_at=now,
        progress_rate=0,
        created_by=current_user.email,
    )
    db.session.add(assignment)

    agent.last_seen_at = now
    if agent.status == AgentStatus.OFFLINE:
        agent.status = AgentStatus.ACTIVE

    run = AgentRun(
        task_id=task.id,
        agent_id=agent.id,
        assignment=assignment,
        status=AgentRunStatus.RUNNING,
        started_at=now,
        input_snapshot=build_task_snapshot(task),
        run_metadata=run_metadata,
        created_by=current_user.email,
    )
    db.session.add(run)

    return assignment, run



DISPATCH_MAX_ASSIGNMENTS = 20
DISPATCH_PREVIEW_CANDIDATE_LIMIT = 5
DISPATCH_POLICY_DEFAULTS = {
    "auto_dispatch_enabled": False,
    "project_id": None,
    "max_assignments": DISPATCH_MAX_ASSIGNMENTS,
    "lease_seconds": 1800,
    "match_capabilities": True,
    "require_capability_match": False,
    "candidate_agent_ids": [],
    "include_self": False,
}


def normalize_dispatch_policy(data, current_user=None):
    """Validate and normalize a coordinator dispatch policy payload."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("dispatch policy must be an object")

    policy = dict(DISPATCH_POLICY_DEFAULTS)

    if "auto_dispatch_enabled" in data:
        policy["auto_dispatch_enabled"] = bool(data.get("auto_dispatch_enabled"))

    if "project_id" in data:
        project_id = data.get("project_id")
        if project_id in ("", None):
            policy["project_id"] = None
        else:
            project_id = int(project_id)
            if project_id <= 0:
                raise ValueError("project_id must be a positive integer")
            if current_user is not None:
                project = db.session.get(Project, project_id)
                if not project or not user_can_edit_project(current_user, project):
                    raise ValueError("project_id does not belong to current user")
            policy["project_id"] = project_id

    if "max_assignments" in data:
        max_assignments = int(data.get("max_assignments") or DISPATCH_MAX_ASSIGNMENTS)
        policy["max_assignments"] = max(1, min(max_assignments, DISPATCH_MAX_ASSIGNMENTS))

    if "lease_seconds" in data:
        lease_seconds = int(data.get("lease_seconds") or 1800)
        policy["lease_seconds"] = max(60, min(lease_seconds, 24 * 60 * 60))

    if "match_capabilities" in data:
        policy["match_capabilities"] = data.get("match_capabilities") is not False

    if "require_capability_match" in data:
        policy["require_capability_match"] = bool(data.get("require_capability_match"))

    if "include_self" in data:
        policy["include_self"] = bool(data.get("include_self"))

    if "candidate_agent_ids" in data:
        candidate_agent_ids = data.get("candidate_agent_ids")
        if candidate_agent_ids in (None, ""):
            policy["candidate_agent_ids"] = []
        elif not isinstance(candidate_agent_ids, list):
            raise ValueError("candidate_agent_ids must be a list of agent ids")
        else:
            normalized_ids = []
            for raw_agent_id in candidate_agent_ids:
                agent_id = int(raw_agent_id)
                if agent_id <= 0:
                    raise ValueError("candidate_agent_ids must contain positive integers")
                if agent_id not in normalized_ids:
                    normalized_ids.append(agent_id)
            if current_user is not None and normalized_ids:
                candidate_agents = Agent.query.filter(Agent.id.in_(normalized_ids)).all()
                if len(candidate_agents) != len(normalized_ids):
                    raise ValueError("candidate_agent_ids must belong to current user")
                if not all(
                    user_can_use_agent_in_shared_project(current_user, agent)
                    for agent in candidate_agents
                ):
                    raise ValueError("candidate_agent_ids must belong to current user")
            policy["candidate_agent_ids"] = normalized_ids

    if policy["match_capabilities"] is False:
        policy["require_capability_match"] = False

    return policy


def get_coordinator_dispatch_policy(coordinator, current_user=None):
    config = coordinator.config or {}
    stored_policy = config.get("dispatch_policy") if isinstance(config, dict) else None
    return normalize_dispatch_policy(stored_policy or {}, current_user=current_user)


def resolve_dispatch_options(coordinator, data, current_user=None):
    policy = get_coordinator_dispatch_policy(coordinator, current_user=current_user)
    overrides = {}
    for key in DISPATCH_POLICY_DEFAULTS:
        if key in data:
            overrides[key] = data[key]

    resolved = normalize_dispatch_policy({**policy, **overrides}, current_user=current_user)
    return resolved, policy


def collect_claimable_tasks(current_user, project_id=None, limit=50):
    """Return editable-project tasks that currently have no active assignment, priority-ordered."""
    project_ids = user_editable_project_ids(current_user)
    if not project_ids:
        return []
    query = Task.query.filter(
        Task.project_id.in_(list(project_ids)),
        Task.status.in_([TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.REVIEW]),
    )
    if project_id:
        if int(project_id) not in project_ids:
            return []
        query = query.filter(Task.project_id == project_id)

    candidates = query.order_by(Task.priority.desc(), Task.created_at.asc()).limit(limit).all()
    claimable = []
    for task in candidates:
        expire_stale_assignments_for_task(task.id)
        if find_active_assignment(task.id):
            continue
        claimable.append(task)
    return claimable


def find_available_worker_agents(current_user, coordinator, candidate_agent_ids=None,
                                 include_self=False, project_id=None):
    """Return ACTIVE worker Agents that have spare capacity (no live assignment).

    Worker pool includes Agents authorized to collaborate on the user's editable
    projects (shared-project collaborators' Agents as well as the user's own).
    Worker pool excludes the dispatching coordinator (unless ``include_self``) and
    any other coordinator-kind Agents, since coordinators orchestrate rather than
    execute. An Agent already holding a live assignment is considered busy and is
    skipped so a single dispatch round spreads work rather than piling it on one Agent.
    """
    project_ids = user_editable_project_ids(current_user)
    if project_id:
        project_ids = project_ids & {int(project_id)}
    if not project_ids:
        return []
    candidates = {}
    for project in Project.query.filter(Project.id.in_(list(project_ids))).all():
        for agent in list_project_agents(project, require_edit=True):
            candidates[agent.id] = agent

    if candidate_agent_ids:
        wanted = {int(aid) for aid in candidate_agent_ids}
        candidates = {aid: agent for aid, agent in candidates.items() if aid in wanted}

    now = datetime.utcnow()
    available = []
    for agent in candidates.values():
        if agent.status != AgentStatus.ACTIVE:
            continue
        if agent.id == coordinator.id and not include_self:
            continue
        if agent.kind == AgentKind.COORDINATOR and agent.id != coordinator.id:
            continue
        busy = TaskAssignment.query.filter(
            TaskAssignment.agent_id == agent.id,
            active_assignment_filter(now),
        ).first()
        if busy:
            continue
        available.append(agent)
    return available


def _cap_alias_set(agent):
    caps = set()
    for cap in (agent.capabilities or []):
        text = str(cap).strip().lower()
        caps.add(text)
        caps.add(text.replace('_', ' '))
    return caps


def explain_unmatched_task(task, reason, candidates, all_agents=None, all_matches=None):
    """把「这个任务为什么没派出去」解释成人能看懂的原因。

    preview / dispatch 的 unmatched 列表原先只给枚举（no_matching_agent /
    agent_capacity_exhausted），调度者无从知道是「缺能力」还是「机器不在线」。
    这里补三件事：
    - required_gap：任务声明但**任何**候选都不具备的能力（真正的硬缺口）；
    - top_missing：最佳候选仍缺的必需要求（差一点点就能派）；
    - placement_blocked：任务放置约束（地域/标签/节点）挡住的 Agent 数。
    """
    placement = getattr(task, 'placement', None) or {}
    placement_blocked = 0
    try:
        from services.execution_nodes import placement_fit
        pool = all_agents or [c[0] for c in candidates]
        for agent in pool:
            if not placement_fit(task, agent).get('ok', True):
                placement_blocked += 1
    except Exception:  # noqa: BLE001 — 解释失败不影响派发结果
        placement_blocked = 0

    required = [str(r) for r in (getattr(task, 'required_capabilities', None) or [])]
    # 「过滤后候选」在强制能力匹配时通常为空——那只是说明没人达标，
    # 不代表任务没要求。必须用**全部候选的评分**判断真正的能力缺口，
    # 否则解释会退化成一句笼统的「没有空闲 Agent」。
    scoring = all_matches if all_matches is not None else candidates
    top_missing = []
    if candidates:
        top_missing = list(candidates[0][1].get('missing_required') or [])
    elif scoring:
        # 没人达标时，取「缺得最少」的那份作为最接近的尝试
        best = min(scoring, key=lambda m: len(m[1].get('missing_required') or []))
        top_missing = list(best[1].get('missing_required') or [])
    available_caps = set()
    for agent, _match in scoring:
        available_caps.update(_cap_alias_set(agent))
    required_gap = [r for r in required if r.lower() not in available_caps]
    if required and not required_gap and not candidates:
        required_gap = required

    hints = []
    if required_gap:
        hints.append(f"没有 Agent 具备必需能力：{', '.join(required_gap)}")
    if placement_blocked:
        hints.append(f"{placement_blocked} 个 Agent 因放置约束（{json.dumps(placement, ensure_ascii=False)}）不可用")
    if reason == 'agent_capacity_exhausted':
        hints.append('合适 Agent 本轮已各领一个任务，下轮可继续')
    if not hints:
        hints.append('没有空闲 Agent 或任务未满足领取条件')

    return {
        'reason': reason,
        'candidate_count': len(candidates),
        'required_gap': required_gap,
        'top_missing': top_missing,
        'placement_blocked': placement_blocked,
        'hints': hints,
    }


def serialize_dispatch_candidate(worker, match, match_capabilities=True):
    strategy = "capability_match" if (match_capabilities and match["score"] > 0) else "priority_fifo"
    return {
        "agent": worker.to_dict(include_stats=False),
        "score": match["score"],
        "strategy": strategy,
        "matched_capabilities": match.get("matched_capabilities", []),
        "matched_tags": match.get("matched_tags", []),
        "matched_text": match.get("matched_text", []),
        "missing_required": match.get("missing_required", []),
        "experience_bonus": match.get("experience_bonus", 0),
    }

