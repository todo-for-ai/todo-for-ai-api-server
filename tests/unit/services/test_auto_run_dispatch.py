"""services/auto_run_dispatch 门面单测。

覆盖三件事：
1. 终态任务 / 非 AI 任务 / 已有活跃租约的任务不派发（避免一任务双执行者）；
2. 派发失败不抛出，业务侧仍拿到 False（门面是「不得影响任务创建」的那道保险）；
3. dispatch_auto_run_by_id 对不存在的 task_id 安全返回。
"""

import pytest


def _make_task(status, is_ai_task=True):
    from models import Task, TaskStatus
    return Task(
        project_id=None, owner_id=1, title='dispatch-gate probe',
        status=status, is_ai_task=is_ai_task, created_by='test',
    )


class TestDispatchGates:
    def test_terminal_task_not_dispatched(self, monkeypatch):
        from models import TaskStatus
        from services import auto_run_dispatch as m

        called = []
        monkeypatch.setattr(
            m, '_active_lease_count', lambda tid: 0, raising=True,
        )
        monkeypatch.setattr(
            'services.agent_runtime_controller.AgentRuntimeController.auto_assign_task',
            staticmethod(lambda task, preferred_agent_id=None: called.append(task.id)),
        )

        for status in (TaskStatus.DONE, TaskStatus.CANCELLED):
            assert m.dispatch_auto_run(_make_task(status), source='test') is False
        assert called == []

    def test_non_ai_task_not_dispatched(self, monkeypatch):
        from models import TaskStatus
        from services import auto_run_dispatch as m

        called = []
        monkeypatch.setattr(
            'services.agent_runtime_controller.AgentRuntimeController.auto_assign_task',
            staticmethod(lambda task, preferred_agent_id=None: called.append(task.id)),
        )
        assert m.dispatch_auto_run(
            _make_task(TaskStatus.TODO, is_ai_task=False), source='test',
        ) is False
        assert called == []

    def test_task_with_active_lease_not_dispatched(self, monkeypatch):
        from models import TaskStatus
        from services import auto_run_dispatch as m

        called = []
        monkeypatch.setattr(m, '_active_lease_count', lambda tid: 1, raising=True)
        monkeypatch.setattr(
            'services.agent_runtime_controller.AgentRuntimeController.auto_assign_task',
            staticmethod(lambda task, preferred_agent_id=None: called.append(task.id)),
        )
        task = _make_task(TaskStatus.IN_PROGRESS)
        task.id = 7
        assert m.dispatch_auto_run(task, source='test') is False
        assert called == []


class TestFailureIsolation:
    def test_auto_assign_exception_is_swallowed(self, monkeypatch):
        """auto_assign_task 炸了，门面返回 False 而不是把异常抛给建任务的路由。"""
        from models import TaskStatus
        from services import auto_run_dispatch as m

        monkeypatch.setattr(m, '_active_lease_count', lambda tid: 0, raising=True)

        def boom(task, preferred_agent_id=None):
            raise RuntimeError('simulated dispatch explosion')

        monkeypatch.setattr(
            'services.agent_runtime_controller.AgentRuntimeController.auto_assign_task',
            staticmethod(boom),
        )
        task = _make_task(TaskStatus.TODO)
        task.id = 11
        assert m.dispatch_auto_run(task, source='test') is False

    def test_dispatch_by_id_unknown_task(self, monkeypatch):
        from services import auto_run_dispatch as m

        class _Missing:
            def get(self, model, key):
                return None

        monkeypatch.setattr('models.db', type('X', (), {'session': _Missing()})(), raising=False)
        # 直接打补丁到函数内部引用的 db（from models import db 在函数体内）
        import models
        monkeypatch.setattr(models, 'db', type('X', (), {'session': _Missing()})(), raising=False)
        assert m.dispatch_auto_run_by_id(999999, source='test') is False
        assert m.dispatch_auto_run_by_id(None, source='test') is False
