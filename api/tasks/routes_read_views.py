"""任务只读视图：历史记录与验证证据。

从 `routes_tasks.py` 抽出（该文件长期贴着 800 行硬上限；这两个端点与
任务写入逻辑无耦合）。**导入顺序敏感**：tasks/__init__.py 必须在
routes_tasks 之前导入本模块，以保持路由注册顺序与抽取前一致。
"""

from flask import Blueprint

from core.auth import unified_auth_required, get_current_user
from models import Task, TaskEvidenceRecord, TaskHistory, db  # noqa: F401

from ..base import ApiResponse
from . import tasks_bp


@tasks_bp.route('/<int:task_id>/history', methods=['GET'])
@unified_auth_required
def get_task_history(task_id):
    """获取任务历史记录"""
    try:
        current_user = get_current_user()

        # 验证任务是否存在
        task = Task.query.get(task_id)
        if not task:
            return ApiResponse.error("Task not found", 404, error_details={"code": "TASK_NOT_FOUND"}).to_response()

        # 权限检查 - 只能访问自己项目中的任务历史
        if not current_user.can_access_project(task.project):
            return ApiResponse.error("Access denied", 403, error_details={"code": "PERMISSION_DENIED"}).to_response()

        # 获取任务历史记录
        history_records = TaskHistory.get_task_history(task_id, limit=100)  # 限制返回最近100条记录

        result = [record.to_dict() for record in history_records]

        return ApiResponse.success(
            result,
            f"Task history retrieved successfully ({len(result)} records)"
        ).to_response()

    except Exception as e:
        return ApiResponse.error(f"Failed to retrieve task history: {str(e)}", 500).to_response()


@tasks_bp.route('/<int:task_id>/evidence', methods=['GET'])
@unified_auth_required
def list_task_evidence(task_id):
    """获取任务的验证证据（DoD Evidence）与完成标准"""
    try:
        current_user = get_current_user()

        task = Task.query.get(task_id)
        if not task:
            return ApiResponse.error("Task not found", 404, error_details={"code": "TASK_NOT_FOUND"}).to_response()

        if not current_user.can_access_project(task.project):
            return ApiResponse.error("Access denied", 403, error_details={"code": "PERMISSION_DENIED"}).to_response()

        items = (
            TaskEvidenceRecord.query
            .filter_by(task_id=task_id)
            .order_by(TaskEvidenceRecord.id.desc())
            .limit(100)
            .all()
        )

        return ApiResponse.success(
            {
                'task_id': task.id,
                'task_status': task.status.value if task.status else None,
                'dod': task.dod or [],
                'evidence': [item.to_dict() for item in items],
            },
            'Task evidence retrieved successfully'
        ).to_response()

    except Exception as e:
        return ApiResponse.error(f"Failed to retrieve task evidence: {str(e)}", 500).to_response()
