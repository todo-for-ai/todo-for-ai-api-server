"""Task agent budget routes — Agent 上报「这次执行花了多少 / 超没超预算」。

为什么值得有：任务级预算随派发下发给 Agent，但 Agent 自己的用量只有它知道
（CLI 引擎的 token 统计、实际耗时都在 daemon 侧）。如果不回传，平台只能靠
事后推断。本入口让 Agent 主动报告，经 ``services.task_budget_service`` 累计到
任务预算用量并写任务日志 + 审计。

策略：``on_overrun=stop`` 时硬闸在执行面（runtime CLI 参数/hook）；平台侧不主动
取消（取消是人的决定），只把超支标记出来交给人决定是否追加额度；``ask`` 时写
审批事件。本端点额外接受 ``cost_usd`` / ``turns``，与 token/时长同口径累计。
"""

from flask import g, request

from models import db, Task
from api.base import ApiResponse
from api.agent_common import agent_session_required, write_agent_audit
from services.task_budget_service import get_task_budget_status, record_budget_report
from services.project_access import agent_can_access_project, agent_can_edit_project

from . import tasks_bp


def _task_in_agent_workspace(task, agent):
    """兼容旧测试/调用：Agent 是否可访问任务所属项目。"""
    return agent_can_access_project(agent, task.project)


@tasks_bp.route('/agent/<int:task_id>/budget', methods=['GET'])
@agent_session_required
def get_agent_task_budget(task_id):
    """Agent 查询任务预算现状：执行中可自查已用/剩余，决定是否收敛。"""
    agent = g.current_agent
    task = db.session.get(Task, task_id)
    if not task:
        return ApiResponse.not_found('Task not found').to_response()
    if not agent_can_access_project(agent, task.project):
        return ApiResponse.forbidden('Task not in this agent workspace').to_response()

    from services.task_budget_service import _hard_enforcement_default
    return ApiResponse.success(
        get_task_budget_status(task, hard_capable=_hard_enforcement_default()),
        'Task budget retrieved').to_response()


@tasks_bp.route('/agent/<int:task_id>/budget-report', methods=['POST'])
@agent_session_required
def report_task_budget(task_id):
    """Agent 回报本次执行的预算使用情况（累计到任务用量）。"""
    agent = g.current_agent
    task = db.session.get(Task, task_id)
    if not task:
        return ApiResponse.not_found('Task not found').to_response()
    if not agent_can_edit_project(agent, task.project):
        return ApiResponse.forbidden('Task not in this agent workspace').to_response()

    data = request.get_json(silent=True) or {}
    try:
        tokens_used = int(data.get('tokens_used') or 0)
        seconds_used = int(data.get('seconds_used') or 0)
        turns_used = int(data.get('turns_used') or 0)
    except (TypeError, ValueError):
        return ApiResponse.error(
            'tokens_used, seconds_used and turns_used must be integers', 400).to_response()
    if tokens_used < 0 or seconds_used < 0 or turns_used < 0:
        return ApiResponse.error(
            'tokens_used, seconds_used and turns_used must be non-negative', 400).to_response()

    cost_usd = data.get('cost_usd')
    if cost_usd is not None:
        try:
            cost_usd = float(cost_usd)
        except (TypeError, ValueError):
            return ApiResponse.error('cost_usd must be a number', 400).to_response()
        if cost_usd < 0:
            return ApiResponse.error('cost_usd must be non-negative', 400).to_response()

    note = data.get('note')
    summary = record_budget_report(
        task, agent, tokens_used, seconds_used,
        note=(str(note)[:500] if note else None),
        cost_usd=cost_usd or 0.0, turns=turns_used,
    )
    audit = summary.pop('audit', None)
    if audit:
        write_agent_audit(**audit)
    db.session.commit()

    return ApiResponse.success(summary, 'Budget usage recorded').to_response()
