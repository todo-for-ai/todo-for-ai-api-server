"""Workspace（组织）级权限判定的单一入口。

背景：历史上「能不能访问这个工作区」「能不能管理这个工作区」的判定被写在
``api/agent_common.py`` 的 ``ensure_workspace_access`` / ``ensure_workspace_manage_access``
里，属于把业务规则放进 HTTP 层；同时另有若干路由自己拼 ``role in {'owner','admin'}``
的字面量，规则一改就要满仓库找。

本模块把判定收敛成两个纯函数，HTTP 层只做「把布尔结果翻译成 403 响应」：

- ``can_access_workspace``：工作区成员（ACTIVE）或 owner 即可访问；
- ``can_manage_workspace``：owner 或 admin 才能管理。

真相来源仍是 ``User`` 模型的组织角色方法（``can_access_organization`` /
``get_organization_role``），它们读的是 ``organization_member_roles`` 绑定；
本模块只负责把「角色 → 权限」这层策略集中到 services，不自造第二套角色解析。

设计依据：``docs/design/2027-01-02-role-model-redesign.md`` 第四节 4.1。
"""

from typing import Any, Optional

MANAGE_ROLE_KEYS = {'owner', 'admin'}


def _is_owner(user: Any, workspace: Any) -> bool:
    if user is None or workspace is None:
        return False
    owner_id = getattr(workspace, 'owner_id', None)
    user_id = getattr(user, 'id', None)
    return owner_id is not None and user_id is not None and owner_id == user_id


def get_workspace_role(user: Any, workspace: Any) -> Optional[str]:
    """用户在工作区里的主角色键；非成员返回 ``None``。

    owner 直接返回 ``'owner'``，不再查成员表（组织 owner 不一定是成员行）。
    """
    if user is None or workspace is None:
        return None
    if _is_owner(user, workspace):
        return 'owner'
    role = user.get_organization_role(workspace)
    return str(role).strip().lower() if role else None


def can_access_workspace(user: Any, workspace: Any) -> bool:
    """能否访问该工作区：owner 或 ACTIVE 成员。"""
    if user is None or workspace is None:
        return False
    if _is_owner(user, workspace):
        return True
    return bool(user.can_access_organization(workspace))


def can_manage_workspace(user: Any, workspace: Any) -> bool:
    """能否管理工作区（批量操作、成员/角色/Agent 管理等）：owner 或 admin。"""
    return get_workspace_role(user, workspace) in MANAGE_ROLE_KEYS


# ---------------------------------------------------------------------------
# Project 级封装：工作区判权 + 项目判权的组合，供路由按需调用
# ---------------------------------------------------------------------------

def can_manage_workspace_project(user: Any, workspace: Any, project: Any) -> bool:
    """项目挂在某工作区下时，用户能否以工作区管理员身份管理该项目。

    工作区 owner/admin 视为该项目可管理（项目本身仍按 ``services.project_access``
    判断成员维度）；工作区与项目不匹配时一律 False，避免跨工作区越权。
    """
    if project is None:
        return False
    project_org_id = getattr(project, 'organization_id', None)
    workspace_id = getattr(workspace, 'id', None)
    if project_org_id is None or workspace_id is None or project_org_id != workspace_id:
        return False
    return can_manage_workspace(user, workspace)
