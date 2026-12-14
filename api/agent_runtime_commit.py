"""
Agent Runtime Events / Commit API
"""

import json
import os
from datetime import datetime
from flask import Blueprint, request, g
from models import (
    db,
    AgentTaskAttempt,
    AgentTaskAttemptState,
    AgentTaskLease,
    AgentTaskEvent,
    AgentResultDedup,
    Task,
    TaskStatus,
    TaskEvidenceRecord,
)
from .base import ApiResponse, validate_json_request
from .agent_common import now_utc, write_agent_audit, agent_session_required
from services.failure_recovery import handle_failed_commit
from services.task_content import append_agent_section


agent_runtime_commit_bp = Blueprint('agent_runtime_commit', __name__)

# 可由 Agent 提供证据的 DoD 类型；pr/manual 由平台/人类侧核验
_AGENT_ENFORCEABLE_DOD_TYPES = ('test', 'build', 'lint', 'command')


def _record_commit_budget_usage(task_id, usage):
    """把 commit 自带的本次用量累计到任务预算（完成门判定前生效）。

    usage: {tokens_used, seconds_used, cost_usd?, turns_used?}；字段缺失按 0。
    幂等由调用方保证（commit 本身有 Idempotency-Key 去重）。
    """
    from models import db, Task
    task = db.session.get(Task, int(task_id))
    if task is None:
        return
    from services.task_budget_service import record_budget_report
    tokens = max(0, int(usage.get('tokens_used') or 0))
    seconds = max(0, int(usage.get('seconds_used') or 0))
    cost = max(0.0, float(usage.get('cost_usd') or 0.0))
    turns = max(0, int(usage.get('turns_used') or 0))
    # record_budget_report 会写任务日志/审计；commit 路径不需要重复审计，
    # 这里只做数值累计后立即 flush，供同请求内的完成门读取。
    record_budget_report(task, None, tokens, seconds, cost_usd=cost, turns=turns)
    db.session.flush()


def _dod_evidence_required():
    """DoD 证据强制开关（向后兼容闸门：设为 false 可整体关闭）。"""
    return os.environ.get('DOD_EVIDENCE_REQUIRED', 'true').strip().lower() not in ('false', '0', 'no', 'off')


def _validate_evidence_items(raw_items):
    """规范化并校验 runtime 提交的证据列表，返回 (items, error_message)。"""
    if raw_items is None:
        return [], None
    if not isinstance(raw_items, list):
        return [], 'evidence must be an array'

    items = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            return [], 'each evidence item must be an object'
        evidence_type = str(raw.get('evidence_type') or raw.get('type') or '').strip().lower()
        status = str(raw.get('status') or 'unknown').strip().lower()
        if evidence_type not in TaskEvidenceRecord.TYPES:
            return [], f"invalid evidence_type: {evidence_type!r}"
        if status not in TaskEvidenceRecord.STATUSES:
            return [], f"invalid evidence status: {status!r}"
        items.append({
            'evidence_type': evidence_type,
            'status': status,
            'summary': (str(raw.get('summary'))[:500] if raw.get('summary') else None),
            'detail': raw.get('detail') if isinstance(raw.get('detail'), (dict, list)) else None,
            'url': (str(raw.get('url'))[:1000] if raw.get('url') else None),
        })
    return items, None


def _check_dod_coverage(task, evidence_items):
    """检查证据是否覆盖任务的 DoD。返回未满足的描述列表（空即通过）。"""
    unmet = []
    provided = {(i['evidence_type'], i['status']) for i in evidence_items}
    for criterion in (task.dod or []):
        if not isinstance(criterion, dict):
            continue
        dod_type = str(criterion.get('type') or '').strip().lower()
        if dod_type not in _AGENT_ENFORCEABLE_DOD_TYPES:
            # pr / manual 类型由平台侧（PR 合并）或人类核验，不在 commit 强制范围
            continue
        if (dod_type, 'passed') not in provided:
            label = criterion.get('value') or criterion.get('description') or dod_type
            unmet.append(f"{dod_type}: {label}")
    return unmet


def _normalize_event_payload(data):
    """统一 runtime 发送的事件格式到后端存储格式。"""
    events = data.get('events') if isinstance(data.get('events'), list) else None
    attempt_id = data.get('attempt_id')
    task_id = data.get('task_id')

    if events is not None:
        normalized = []
        for event in events:
            if not isinstance(event, dict):
                continue
            normalized.append({
                'task_id': int(event.get('task_id')) if event.get('task_id') is not None else task_id,
                'attempt_id': str(event.get('attempt_id')) if event.get('attempt_id') is not None else attempt_id,
                'event_type': (event.get('event_type') or event.get('type') or 'log')[:32],
                'seq': int(event.get('seq', 1)),
                'event_timestamp': event.get('timestamp'),
                'payload': event.get('metadata') if event.get('metadata') is not None else event.get('payload', {}),
                'message': str(event.get('message') or ''),
            })
        return normalized

    # 单条直传格式（runtime 的 emit_task_event）
    if isinstance(data, dict) and (data.get('event_type') or data.get('type')):
        return [{
            'task_id': task_id,
            'attempt_id': attempt_id,
            'event_type': (data.get('event_type') or data.get('type') or 'log')[:32],
            'seq': int(data.get('seq', 1)),
            'event_timestamp': data.get('timestamp'),
            'payload': data.get('metadata') if data.get('metadata') is not None else data.get('payload', {}),
            'message': str(data.get('message') or ''),
        }]

    return []


def _persist_events(agent, raw_events, default_task_id=None):
    accepted = 0
    rows = []
    for event in raw_events:
        if not isinstance(event, dict):
            continue

        timestamp = event.get('event_timestamp')
        if isinstance(timestamp, str):
            try:
                event_time = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).replace(tzinfo=None)
            except Exception:
                event_time = now_utc()
        else:
            event_time = now_utc()

        row = AgentTaskEvent(
            task_id=int(event.get('task_id')) if event.get('task_id') is not None else default_task_id,
            attempt_id=str(event.get('attempt_id')) if event.get('attempt_id') is not None else '',
            agent_id=agent.id,
            workspace_id=agent.workspace_id,
            event_type=(event.get('event_type') or 'log')[:32],
            seq=int(event.get('seq', 1)),
            event_timestamp=event_time,
            payload=event.get('payload') or {},
            message=str(event.get('message') or ''),
            created_by=f'agent:{agent.id}',
        )
        db.session.add(row)
        rows.append(row)
        accepted += 1
    return accepted, rows


def _forward_runtime_events(rows):
    """把 runtime 事件实时转发到用户任务房间（交互式会话的输出流）。

    交互式界面的「入库 → 前端」半边：daemon 流式上报的 output/progress/
    error 等事件落库后立刻推给 join 了 task 房间的前端，驱动 Agent 运行
    控制台。失败只降级为前端轮询兜底，绝不影响上报主链路。"""
    try:
        from api.user_websocket import push_to_task_room
        for row in rows:
            if row.task_id is None:
                continue
            payload = row.payload if isinstance(row.payload, dict) else {}
            push_to_task_room(int(row.task_id), 'task_runtime_event', {
                'id': row.id,
                'task_id': int(row.task_id),
                'attempt_id': row.attempt_id,
                'event_type': row.event_type,
                'seq': row.seq,
                'message': (row.message or '')[:2000],
                'payload': {k: payload[k] for k in list(payload)[:8]},
                'event_timestamp': row.event_timestamp.isoformat() if row.event_timestamp else None,
            })
    except Exception:  # noqa: BLE001 — 推送失败不影响事件入库
        pass


@agent_runtime_commit_bp.route('/agent/tasks/<int:task_id>/events', methods=['POST'])
@agent_session_required
def emit_events(task_id):
    agent = g.current_agent
    data = validate_json_request()
    if isinstance(data, tuple):
        return data

    raw_events = _normalize_event_payload({**data, 'task_id': task_id})
    if not raw_events:
        return ApiResponse.error('No valid events found', 400).to_response()

    accepted, rows = _persist_events(agent, raw_events, default_task_id=task_id)
    db.session.commit()
    _forward_runtime_events(rows)
    return ApiResponse.success({'accepted': accepted}, 'Events accepted').to_response()


@agent_runtime_commit_bp.route('/agent/tasks/events/batch', methods=['POST'])
@agent_session_required
def emit_events_batch():
    agent = g.current_agent
    data = validate_json_request()
    if isinstance(data, tuple):
        return data

    events = data.get('events') or []
    if not isinstance(events, list):
        return ApiResponse.error('events must be array', 400).to_response()

    raw_events = _normalize_event_payload({'events': events})
    accepted, rows = _persist_events(agent, raw_events)
    db.session.commit()
    _forward_runtime_events(rows)
    return ApiResponse.success({'accepted': accepted, 'sent': accepted}, 'Events accepted').to_response()


@agent_runtime_commit_bp.route('/agent/tasks/<int:task_id>/commit', methods=['POST'])
@agent_session_required
def commit_task(task_id):
    agent = g.current_agent
    data = validate_json_request(
        required_fields=['attempt_id', 'lease_id', 'status'],
        optional_fields=['result', 'failure_code', 'failure_reason', 'execution_time_ms', 'evidence',
                         'shared_context', 'budget_usage'],
    )
    if isinstance(data, tuple):
        return data

    # 预算用量随 commit 一起到达：完成门必须在**累计之前**看到本轮消耗。
    # 此前 daemon 的 budget-report 是 fire-and-forget，commit 先到时用量还是 0，
    # 完成门形同虚设（LIVE 实测：上限 300、实际 19,538 tokens 仍 DONE）。
    # budget_usage 是本次 attempt 的增量，这里先期累计（返回后由 completion 路径提交）。
    _budget_usage = data.get('budget_usage')
    if isinstance(_budget_usage, dict):
        try:
            _record_commit_budget_usage(task_id, _budget_usage)
            # 立即提交：后续完成门/校验可能返回 409/400，请求事务回滚时
            # 已经到达的用量不能跟着丢（否则平台显示 0 消耗、审批事件与
            # 用量对不上，又变成静默超支）。
            db.session.commit()
        except Exception:  # noqa: BLE001 - 用量写失败不阻断提交，平台聚合兜底
            db.session.rollback()
            import structlog
            structlog.get_logger().warning(
                'commit.budget_usage_ingest_failed', task_id=task_id)

    idem_key = request.headers.get('Idempotency-Key') or data.get('attempt_id')
    if not idem_key:
        return ApiResponse.error('Missing Idempotency-Key header', 400).to_response()

    existing = AgentResultDedup.query.filter_by(idempotency_key=idem_key).first()
    if existing:
        return ApiResponse.success(
            {
                'task_id': existing.task_id,
                'attempt_id': existing.attempt_id,
                'committed_at': existing.committed_at.isoformat(),
            },
            'Idempotent replay accepted',
        ).to_response()

    attempt = AgentTaskAttempt.query.filter_by(
        task_id=task_id,
        attempt_id=data['attempt_id'],
        agent_id=agent.id,
    ).first()
    if not attempt:
        return ApiResponse.error('Attempt not found', 404).to_response()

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

    task = Task.query.get(task_id)
    if not task:
        return ApiResponse.not_found('Task not found').to_response()

    # ── 验证门：解析证据并按 DoD 校验（在任何状态变更之前） ──
    evidence_items, evidence_error = _validate_evidence_items(data.get('evidence'))
    if evidence_error:
        return ApiResponse.error(f'Invalid evidence: {evidence_error}', 400).to_response()

    final_status = (data.get('status') or '').lower()
    recovery = None

    if final_status == 'succeeded' and task.dod and _dod_evidence_required():
        unmet = _check_dod_coverage(task, evidence_items)
        if unmet:
            return ApiResponse.error(
                'DoD evidence incomplete: ' + '; '.join(unmet),
                400,
                error_details={'code': 'DOD_EVIDENCE_MISSING', 'unmet': unmet},
            ).to_response()

    # ── 预算完成门（BUDGET_CONTROL_DESIGN §3.3 c）──
    # 本地硬闸按工具调用判定，单次推理本身的开销看不到；续约信号 30s 一轮也
    # 赶不上极短任务。LIVE 实测出现过「上限 300、实际 19243 tokens 却 DONE」。
    # 超支且策略 stop/ask 时要求先 ack（agent 路径自动写审批事件 + 回报未确认），
    # 避免任何静默超支；策略 report 只记审批事件不阻断。
    if final_status == 'succeeded':
        try:
            from services.task_budget_enforcement import done_gate
            budget_gate = done_gate(task)
        except Exception as exc:  # noqa: BLE001 - 门禁查询失败不阻断提交
            import structlog
            structlog.get_logger().warning(
                'commit.budget_gate_failed', task_id=task.id, error=str(exc))
            budget_gate = None
        if budget_gate and budget_gate.get('requires_ack'):
            # 拒绝对话前先把本次用量与超支审批事件**提交落库**：否则 409 返回后
            # 请求事务被回滚，用量归零、审批队列无事件——超支就又变成静默的。
            db.session.commit()
            return ApiResponse.error(
                'Task is over budget and requires acknowledgement',
                409,
                error_details=budget_gate,
            ).to_response()

    if final_status == 'succeeded':
        task.status = TaskStatus.DONE
        task.completed_at = now
        attempt.state = AgentTaskAttemptState.COMMITTED
        # Write agent result back to task content as a co-authoring section.
        # result 契约有宽窄两版：runtime 提交 {"output","processed_by","metadata"}；
        # SDK/第三方 handler 可只返回任意 dict（README 示例 {"answer": ...}），
        # 甚至直接返回字符串——窄版以外一律整体序列化进产出，而不是 500。
        result_data = data.get('result')
        if isinstance(result_data, dict):
            output = result_data.get('output', '')
            if not output:
                remainder = {k: v for k, v in result_data.items()
                             if k not in ('processed_by', 'metadata')}
                output = json.dumps(remainder, ensure_ascii=False, default=str) if remainder else ''
            agent_label_src = result_data.get('processed_by')
            agent_metadata = result_data.get('metadata')
        elif result_data:
            output = result_data if isinstance(result_data, str) else json.dumps(
                result_data, ensure_ascii=False, default=str)
            agent_label_src = None
            agent_metadata = None
        else:
            output = ''
            agent_label_src = None
            agent_metadata = None
        if output:
            agent_label = str(agent_label_src
                              or getattr(agent, 'name', '') or 'agent').strip()
            task.content = append_agent_section(
                task.content,
                str(output),
                agent_label=agent_label,
                agent_metadata=agent_metadata,
            )
    elif final_status == 'failed':
        # 目标循环驱动的任务：失败置终态（CANCELLED）让 maybe_advance 推进
        # 规划器评审（extend 重试 / blocked 计 stall）——进 REVIEW 会把循环
        # 挂死在人手里，与「朝目标持续迭代」的循环语义直接冲突。
        # 非循环任务维持原语义：REVIEW + 失败自愈（修复子任务回流/封顶升级）。
        from services.goal_loop.query import active_loop_id_for_task

        loop_driven = False
        try:
            loop_driven = active_loop_id_for_task(task) is not None
        except Exception:  # noqa: BLE001 - 反查失败按非循环任务处理
            loop_driven = False

        if loop_driven:
            task.status = TaskStatus.CANCELLED
        else:
            task.status = TaskStatus.REVIEW
        attempt.state = AgentTaskAttemptState.ABORTED
        attempt.failure_code = str(data.get('failure_code') or 'FAILED')
        attempt.failure_reason = str(data.get('failure_reason') or 'Agent reported failure')

        # P2.3 失败自愈：归因 + 修复子任务回流 / 封顶升级人工
        # （循环任务跳过修复子任务——重规划是循环规划器的职责，双通道会重复派发）
        recovery = None
        try:
            recovery = handle_failed_commit(
                task, agent, attempt_id=data['attempt_id'],
                failure_code=attempt.failure_code,
                failure_reason=attempt.failure_reason,
                auto_repair=not loop_driven,
            )
        except Exception as recovery_error:
            # 自愈失败不影响失败提交本身
            import structlog
            structlog.get_logger().warning(
                "commit.recovery_failed", task_id=task.id, error=str(recovery_error),
            )

        # 资源级故障（LLM token 额度/计费耗尽）：循环立即 STALLED 停车，
        # 不进规划器重规划——重试/换思路都解决不了没额度，继续只会空转。
        if (
            loop_driven
            and isinstance(recovery, dict)
            and recovery.get('action') == 'escalated_quota_exhausted'
        ):
            try:
                from models import GoalLoop, GoalLoopStatus
                from services.goal_loop.query import active_loop_id_for_task as _loop_id

                _lid = _loop_id(task)
                if _lid:
                    _loop = db.session.get(GoalLoop, _lid)
                    if _loop and _loop.status == GoalLoopStatus.RUNNING:
                        _loop.status = GoalLoopStatus.STALLED
                        _loop.last_error = (
                            'LLM API 额度/计费已耗尽，循环停车：'
                            f'{(attempt.failure_reason or "")[:300]}'
                        )
                        _loop.finished_at = now
                        db.session.commit()
                        # 记忆沉淀：项目级「额度曾耗尽」教训
                        from services.memory.loop_hooks import on_loop_blocked
                        on_loop_blocked(_loop, _loop.last_error)
            except Exception:  # noqa: BLE001 - 停车失败不影响失败提交本身
                import structlog
                structlog.get_logger().warning(
                    "commit.loop_quota_stall_failed", task_id=task.id, exc_info=True,
                )
    elif final_status == 'cancelled':
        task.status = TaskStatus.CANCELLED
        attempt.state = AgentTaskAttemptState.ABORTED
    else:
        return ApiResponse.error('Invalid status, expected succeeded|failed|cancelled', 400).to_response()

    # 交接数据：与终态翻转同一事务落库——下游解锁后的第一次 pull 必然
    # 拿到交接，根除「上游已解锁、交接还没写」的时序竞态（settle 窗口
    # 退化为纯防御）。失败/取消提交同样收（部分产出对下游也有价值）。
    try:
        from services.task_handoff import parse_shared_context_payload, write_commit_shared_context

        shared_context = parse_shared_context_payload(data.get('shared_context'))
        if shared_context:
            write_commit_shared_context(task.id, agent, shared_context)
    except ValueError as e:
        return ApiResponse.error(f'Invalid shared_context: {e}', 400).to_response()

    # 持久化证据（无论任务是否声明 DoD，提交的证据都保留作为审计材料）
    for item in evidence_items:
        db.session.add(TaskEvidenceRecord(
            task_id=task.id,
            attempt_id=attempt.attempt_id,
            agent_id=agent.id,
            evidence_type=item['evidence_type'],
            status=item['status'],
            summary=item['summary'],
            detail=item['detail'],
            url=item['url'],
            verified_at=now,
            created_by=f'agent:{agent.id}',
        ))

    attempt.ended_at = now
    # Handle unique constraint on (task_id, active) - delete lease if inactive already exists
    inactive_exists = AgentTaskLease.query.filter(
        AgentTaskLease.task_id == task_id,
        AgentTaskLease.active.is_(False),
    ).first()
    if inactive_exists:
        db.session.delete(lease)
    else:
        lease.active = False

    dedup = AgentResultDedup(
        idempotency_key=idem_key,
        task_id=task_id,
        attempt_id=attempt.attempt_id,
        agent_id=agent.id,
        workspace_id=agent.workspace_id,
        committed_at=now,
        created_by=f'agent:{agent.id}',
    )
    db.session.add(dedup)

    write_agent_audit(
        event_type='task.committed',
        actor_type='agent',
        actor_id=agent.id,
        target_type='task',
        target_id=task.id,
        workspace_id=agent.workspace_id,
        payload={'attempt_id': attempt.attempt_id, 'status': final_status},
        risk_score=10,
    )

    # 依赖交接：任务到终态后，向刚解锁的下游任务写 dependency.unlocked
    # 事件（时间线留痕；失败不阻断提交本身）
    unlocked_downstream = []
    try:
        from services.task_handoff import notify_downstream_unlocked
        unlocked_downstream = notify_downstream_unlocked(task)
    except Exception:
        unlocked_downstream = []

    db.session.commit()

    # GoalLoop 目标循环：循环任务提交到终态后推进下一轮（非循环任务零开销）
    try:
        from services.goal_loop_service import notify_task_finished
        notify_task_finished(task.id)
    except Exception:
        pass

    # 任务图实时刷新：Agent 提交翻转任务终态，下游任务就绪态随之变化，
    # 推送项目房间让 DAG 可视化实时跟上多 Agent 执行（失败不回传调用方）
    try:
        from api.user_websocket import notify_task_graph_changed
        notify_task_graph_changed(task.project_id, [task.id], f'agent_commit:{final_status}')
    except Exception:
        pass

    # 出站 webhook 订阅推送：任务完成/失败事件（异步线程，失败不回传调用方）
    try:
        if final_status in ('succeeded', 'failed'):
            from services.webhook_dispatcher import dispatch_event, task_snapshot
            dispatch_event(agent.workspace_id,
                           'task.completed' if final_status == 'succeeded' else 'task.failed',
                           {'task': task_snapshot(task), 'agent_id': agent.id})
    except Exception:
        pass

    # 工作流执行闭环：步骤任务提交终态后自动回调步骤完成并推进 DAG。
    # 此前该回调只能由人/外部经 workflow-runs API 手动触发，真实 Agent
    # 执行的工作流步骤会永远停在 RUNNING。失败不阻断提交本身。
    try:
        from api.agents.workflow_completion import maybe_autocomplete_for_task
        maybe_autocomplete_for_task(
            task.id,
            success=(final_status == 'succeeded'),
            result_summary=(data.get('result') or {}).get('output', '') if final_status == 'succeeded' else '',
            error=(attempt.failure_reason or '') if final_status != 'succeeded' else '',
            source='agent_commit',
        )
    except Exception:
        pass

    # 代码平面闭环：成功提交且声明了代码发布（daemon 已 push 任务分支）时，
    # 按项目自主等级自动开 PR——人类不再需要告诉平台分支名。
    # 失败不阻断提交本身：结果写进响应的 code_plane 供调用方观测。
    code_plane = None
    if final_status == 'succeeded':
        try:
            from api.project_repo.auto_pr import maybe_open_pr_after_commit
            code_plane = maybe_open_pr_after_commit(task, agent, data.get('result'))
        except Exception as e:
            import structlog
            structlog.get_logger().warning(
                'commit.auto_pr_failed', task_id=task.id, error=str(e))
            code_plane = {'opened': False, 'reason': 'AUTO_PR_FAILED', 'error': str(e)[:300]}

    # 站点联邦闭环：跨站任务（由 federation receive 建出来）提交终态后，
    # 把结果签名送回发起方站点，回填其本地任务——跨机器/跨云协作的返回半边。
    # local_task 的普通提交零开销（federation_origin_for_task 直接返回 None）。
    federation = None
    try:
        from services.federation import notify_origin_after_commit
        outcome = {
            'output': (data.get('result') or {}).get('output', '') if isinstance(data.get('result'), dict) else '',
            'failure_reason': attempt.failure_reason,
            'task_id': task.id,
        }
        federation = notify_origin_after_commit(task, final_status, outcome, agent=agent)
    except Exception as e:  # noqa: BLE001 — 回传失败不阻断本地提交
        import structlog
        structlog.get_logger().warning(
            'commit.federation_callback_failed', task_id=task.id, error=str(e))
        federation = {'notified': False, 'reason': 'CALLBACK_FAILED', 'error': str(e)[:300]}

    return ApiResponse.success(
        {
            'task_id': task.id,
            'final_status': final_status,
            'committed_at': now.isoformat(),
            'evidence_count': len(evidence_items),
            'unlocked_downstream': unlocked_downstream,
            'recovery': recovery,
            **({'code_plane': code_plane} if code_plane else {}),
            **({'federation': federation} if federation else {}),
        },
        'Task committed successfully',
    ).to_response()
