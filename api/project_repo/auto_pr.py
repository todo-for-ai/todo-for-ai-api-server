"""
代码平面闭环：Agent 提交后自动开 PR（平台侧）

daemon 在 repo 任务成功后把改动 push 到任务分支，并在 commit 的
result.metadata.code_publish 里上报分支名/commit。平台据此按项目自主等级
自动开 PR，人不再需要手工传 head_branch：

  L0（全审批）：入 interaction 审批队列（pr_create），不触达 GitHub
  L1（自动开 PR）：直接开 PR，人工合并
  L2（证据全过自动合并）：开 PR 后若可执行证据全通过，立即合并

复用 api/project_repo 既有实现（“开 PR 前先建分支 → no_commits_yet 可重试 →
PR 以证据存证 → 合并回写任务”），这里只做“从提交结果里取出分支并编排”。
"""

import structlog

from models import ProjectRepoBinding, Task, TaskEvidenceRecord
from api.project_repo._shared import (
    AUTONOMY_L0_APPROVE_ALL,
    AUTONOMY_L2_AUTO_MERGE,
    resolve_token,
)

logger = structlog.get_logger()

CODE_PUBLISH_KEY = 'code_publish'


def _extract_code_publish(result):
    """从 commit 的 result.metadata.code_publish 里取出发布信息。"""
    if not isinstance(result, dict):
        return None
    metadata = result.get('metadata')
    if not isinstance(metadata, dict):
        return None
    publish = metadata.get(CODE_PUBLISH_KEY)
    if not isinstance(publish, dict) or not publish.get('pushed'):
        return None
    branch = str(publish.get('branch') or '').strip()
    if not branch:
        return None
    return {
        'branch': branch,
        'commit': str(publish.get('commit') or '').strip() or None,
        'changed_files': int(publish.get('changed_files') or 0),
    }


def _existing_pr_number(task):
    """任务已关联的 PR 号（已开过就不再重复开）。"""
    row = (
        TaskEvidenceRecord.query
        .filter_by(task_id=task.id, evidence_type='pr')
        .order_by(TaskEvidenceRecord.id.desc())
        .first()
    )
    number = ((row.detail or {}).get('pr_number') if row else None)
    return int(number) if number else None


def maybe_open_pr_after_commit(task, agent, result):
    """成功提交后的自动开 PR。返回可放进 commit 响应的描述 dict（不适用时返回 None）。"""
    publish = _extract_code_publish(result)
    if not publish:
        return None

    binding = ProjectRepoBinding.query.filter_by(project_id=task.project_id).first()
    if not binding:
        return {'opened': False, 'reason': 'NO_REPO_BOUND', 'branch': publish['branch']}

    if _existing_pr_number(task):
        return {'opened': False, 'reason': 'PR_ALREADY_RECORDED', 'branch': publish['branch']}

    head_branch = publish['branch']
    base_branch = binding.default_branch or 'main'
    if head_branch == base_branch:
        return {'opened': False, 'reason': 'HEAD_EQUALS_BASE', 'branch': head_branch}

    level = int(binding.autonomy_level or 0)
    title = f"[Task #{task.id}] {task.title}"[:200]

    # L0：入审批队列，由人决定是否触达 GitHub
    if level == AUTONOMY_L0_APPROVE_ALL:
        from api.project_repo._shared import _emit_pr_interaction_event, _new_interaction_id

        interaction_id = _new_interaction_id()
        _emit_pr_interaction_event(
            task,
            interaction_id=interaction_id,
            interaction_type='pr_create',
            status='pending_approval',
            pr_number=None,
            repo_full_name=binding.repo_full_name,
            extra={
                'head_branch': head_branch,
                'base_branch': base_branch,
                'title': title,
                'source': 'agent_commit',
            },
        )
        from models import db
        db.session.commit()
        return {
            'opened': False,
            'reason': 'approval_required',
            'interaction_id': interaction_id,
            'branch': head_branch,
        }

    token = resolve_token(binding)
    if not token:
        return {'opened': False, 'reason': 'NO_TOKEN', 'branch': head_branch}

    try:
        from .pull_requests import open_pr_for_branch

        outcome, pr_data = open_pr_for_branch(
            task, binding, head_branch, base_branch, title=title,
            actor_created_by=f'agent:{agent.id}',
        )
        from models import db
        db.session.commit()
    except Exception as e:  # GitHubClientError 以及 422“分支暂无差异”
        logger.warning('auto_pr.create_failed', task_id=task.id, error=str(e))
        return {'opened': False, 'reason': 'PR_CREATE_FAILED', 'branch': head_branch,
                'error': str(e)[:300]}

    if not outcome.get('pr_created'):
        # 422（分支刚建、暂无差异）：Agent 下次提交再试；不当作失败
        return {
            'opened': False,
            'reason': outcome.get('reason') or 'PR_NOT_CREATED',
            'branch': head_branch,
            'branch_ready': outcome.get('branch_ready'),
        }

    outcome_pr = outcome.get('pr') or {}
    result = {
        'opened': True,
        'branch': head_branch,
        'pr_number': outcome_pr.get('number') or pr_data.get('number'),
        'pr_url': outcome_pr.get('url') or pr_data.get('html_url'),
    }

    if level >= AUTONOMY_L2_AUTO_MERGE:
        try:
            from api.project_repo._shared import _maybe_autonomous_merge
            merged = _maybe_autonomous_merge(task, binding, actor=None)
            from models import db
            db.session.commit()
            result['auto_merge'] = merged
        except Exception as e:
            logger.warning('auto_pr.merge_failed', task_id=task.id, error=str(e))
            db.session.rollback()
            result['auto_merge'] = {'merged': False, 'reason': 'MERGE_FAILED', 'error': str(e)[:300]}

    return result
