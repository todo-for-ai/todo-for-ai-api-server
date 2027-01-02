"""组织四档 ↔ 项目五档的角色阶梯映射（单一入口）。

项目侧 ``ProjectMemberRole`` 是五档（owner > admin > maintainer > member > viewer），
组织侧只有四档（owner/admin/member/viewer），组织侧**不引入 maintainer**
（原因见 ``docs/design/2027-01-02-role-model-redesign.md`` 4.2 决策记录）。

本模块只做纯映射与档位比较，不查库、不依赖 Flask 上下文，便于单测与跨层复用：

- ``ORGANIZATION_ROLE_TO_PROJECT_ROLE``：四档组织角色 → 项目角色的固定映射；
- ``organization_role_to_project_role(key)``：把组织角色键（字符串/枚举）映射成
  ``ProjectMemberRole``；未知/空值返回 ``None``（调用方负责兜底）；
- ``organization_project_role_floor(user, project)``：取用户在该项目所属组织里的
  组织角色，按映射得到项目角色下限；用户不在组织内、项目不挂组织时返回 ``None``；
- ``max_project_role(*roles)``：按 ``ProjectMemberRole.role_rank`` 取较高档。
"""

from typing import Optional

from models import ProjectMemberRole
from models.project_member import ProjectMember

#: 组织四档 → 项目角色的固定映射。组织侧没有 maintainer 档位。
ORGANIZATION_ROLE_TO_PROJECT_ROLE = {
    'owner': ProjectMemberRole.OWNER,
    'admin': ProjectMemberRole.ADMIN,
    'member': ProjectMemberRole.MEMBER,
    'viewer': ProjectMemberRole.VIEWER,
}


def _normalize_org_role_key(role) -> Optional[str]:
    """把组织角色（字符串 / 枚举 / 其他带 value 的对象）归一成小写键。"""
    if role is None:
        return None
    if isinstance(role, str):
        key = role
    else:
        key = getattr(role, 'value', None) or getattr(role, 'key', None)
        if key is None:
            key = str(role)
    key = str(key).strip().lower()
    return key or None


def organization_role_to_project_role(role) -> Optional[ProjectMemberRole]:
    """组织角色 → 项目角色；未知角色（含自定义角色键）返回 ``None``。"""
    return ORGANIZATION_ROLE_TO_PROJECT_ROLE.get(_normalize_org_role_key(role))


def max_project_role(*roles) -> Optional[ProjectMemberRole]:
    """按 ``ProjectMemberRole.role_rank`` 取最高档；全部无效时返回 ``None``。"""
    best = None
    best_rank = -1
    for role in roles:
        rank = ProjectMember.role_rank(role)
        if rank > best_rank:
            best_rank = rank
            best = role
    return best


def organization_project_role_floor(user, project) -> Optional[ProjectMemberRole]:
    """用户在项目所属组织中的组织角色，按 4.2 映射得到的项目角色下限。

    识别顺序：项目所属组织取 ``project.organization``（缺失时按
    ``project.organization_id`` 查库）；用户在组织中的主角色取
    ``User.get_organization_role()``（owner 优先，其次 admin/member/viewer）。
    项目不挂组织、用户不在组织内或角色无法映射时返回 ``None``。
    """
    if user is None or project is None:
        return None
    organization = getattr(project, 'organization', None)
    if organization is None:
        org_id = getattr(project, 'organization_id', None)
        if org_id is None:
            return None
        from models import Organization, db

        organization = db.session.get(Organization, int(org_id))
    if organization is None:
        return None
    role_keys = user.get_organization_roles(organization) or []
    floor = None
    for key in role_keys:
        floor = max_project_role(floor, organization_role_to_project_role(key))
    return floor
