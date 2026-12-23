"""Project member management routes."""

from datetime import datetime

from sqlalchemy import func

from models import db, User, Project, ProjectMember, ProjectMemberRole, ProjectMemberStatus
from core.auth import unified_auth_required, get_current_user
from core.cache_invalidation import invalidate_user_caches
from ..base import validate_json_request, ApiResponse

from . import projects_bp
from .shared import _invalidate_project_users


def _role_rank(role):
    return ProjectMember.role_rank(role)


def _can_manage_target(actor_role, target_role):
    """管理成员时要求操作者角色等级严格高于目标角色，避免越权提升/移除同级。"""
    return _role_rank(actor_role) > _role_rank(target_role)


def _serialize_owner_member(project):
    owner = project.owner or User.query.get(project.owner_id)
    if not owner:
        return None
    created_at = project.created_at.isoformat() if project.created_at else None
    return {
        'id': 0,
        'project_id': project.id,
        'user_id': owner.id,
        'role': 'owner',
        'status': 'active',
        'invited_by': None,
        'joined_at': created_at,
        'created_at': created_at,
        'updated_at': project.updated_at.isoformat() if project.updated_at else created_at,
        'created_by': project.created_by,
        'user': owner.to_public_dict(),
    }


@projects_bp.route('/<int:project_id>/members', methods=['GET'])
@unified_auth_required
def list_project_members(project_id):
    """获取项目成员（包含项目所有者）。"""
    try:
        current_user = get_current_user()
        project = Project.query.get(project_id)
        if not project:
            return ApiResponse.not_found("Project not found").to_response()
        if not current_user.can_access_project(project):
            return ApiResponse.forbidden("Access denied").to_response()

        members = ProjectMember.query.filter(
            ProjectMember.project_id == project_id,
            ProjectMember.status != ProjectMemberStatus.REMOVED
        ).order_by(ProjectMember.joined_at.asc()).all()

        items = []
        owner_seen = False
        for member in members:
            item = member.to_dict(include_user=True)
            if member.user_id == project.owner_id:
                item['role'] = 'owner'
                item['status'] = 'active'
                owner_seen = True
            items.append(item)

        if not owner_seen:
            owner_item = _serialize_owner_member(project)
            if owner_item:
                items.insert(0, owner_item)

        return ApiResponse.success(
            {
                'items': items,
                'project_id': project_id,
                'owner_id': project.owner_id,
                'member_count': project.get_member_count(),
            },
            "Project members retrieved successfully"
        ).to_response()
    except Exception as e:
        return ApiResponse.error(f"Failed to retrieve project members: {str(e)}", 500).to_response()


@projects_bp.route('/<int:project_id>/members/invite', methods=['POST'])
@unified_auth_required
def invite_project_member(project_id):
    """邀请项目成员（按邮箱查找已有用户）。"""
    try:
        current_user = get_current_user()
        project = Project.query.get(project_id)
        if not project:
            return ApiResponse.not_found("Project not found").to_response()
        if not current_user.can_manage_project(project):
            return ApiResponse.forbidden("Access denied").to_response()

        data = validate_json_request(
            required_fields=['email'],
            optional_fields=['role']
        )
        if isinstance(data, tuple):
            return data

        email = str(data['email']).strip()
        target_user = User.query.filter(
            func.lower(User.email) == email.lower()
        ).first()
        if not target_user:
            return ApiResponse.not_found("Target user not found").to_response()
        if target_user.id == project.owner_id:
            return ApiResponse.error("Project owner is already a member", 409).to_response()
        if target_user.id == current_user.id:
            return ApiResponse.error("Cannot invite yourself", 400).to_response()

        role_value = data.get('role', 'member')
        try:
            role = ProjectMemberRole(role_value)
        except ValueError:
            return ApiResponse.error(f"Invalid role: {role_value}", 400).to_response()
        if role == ProjectMemberRole.OWNER:
            return ApiResponse.error("Cannot assign owner role via API", 400).to_response()

        actor_role = current_user.get_project_role(project)
        if not _can_manage_target(actor_role, role):
            return ApiResponse.error(
                "Insufficient permissions to assign this role", 403
            ).to_response()

        member = ProjectMember.query.filter_by(
            project_id=project_id,
            user_id=target_user.id
        ).first()
        now = datetime.utcnow()
        if member:
            if member.status != ProjectMemberStatus.REMOVED:
                if not _can_manage_target(actor_role, member.role):
                    return ApiResponse.error(
                        "Insufficient permissions to manage this member", 403
                    ).to_response()
            else:
                # 已移除成员的历史角色也参与权限校验，防止低权限成员重新拉入高权限账号
                if not _can_manage_target(actor_role, member.role):
                    return ApiResponse.error(
                        "Insufficient permissions to manage this member", 403
                    ).to_response()
            member.role = role
            member.status = ProjectMemberStatus.ACTIVE
            member.invited_by = current_user.id
            member.joined_at = now
        else:
            member = ProjectMember.create(
                project_id=project_id,
                user_id=target_user.id,
                role=role,
                status=ProjectMemberStatus.ACTIVE,
                invited_by=current_user.id,
                joined_at=now,
                created_by=current_user.email,
            )

        db.session.commit()
        _invalidate_project_users(project_id)
        invalidate_user_caches(target_user.id, invalidate_dashboard=True)
        return ApiResponse.success(
            member.to_dict(include_user=True),
            "Project member invited successfully"
        ).to_response()
    except Exception as e:
        db.session.rollback()
        return ApiResponse.error(f"Failed to invite project member: {str(e)}", 500).to_response()


@projects_bp.route('/<int:project_id>/members/<int:user_id>', methods=['PUT'])
@unified_auth_required
def update_project_member(project_id, user_id):
    """更新项目成员角色或状态。"""
    try:
        current_user = get_current_user()
        project = Project.query.get(project_id)
        if not project:
            return ApiResponse.not_found("Project not found").to_response()
        if not current_user.can_manage_project(project):
            return ApiResponse.forbidden("Access denied").to_response()
        if user_id == project.owner_id:
            return ApiResponse.error("Cannot modify project owner role", 400).to_response()
        if user_id == current_user.id:
            return ApiResponse.error("Cannot modify your own membership", 400).to_response()

        member = ProjectMember.query.filter_by(
            project_id=project_id,
            user_id=user_id
        ).first()
        if not member:
            return ApiResponse.not_found("Project member not found").to_response()

        actor_role = current_user.get_project_role(project)
        if not _can_manage_target(actor_role, member.role):
            return ApiResponse.error(
                "Insufficient permissions to manage this member", 403
            ).to_response()

        data = validate_json_request(optional_fields=['role', 'status'])
        if isinstance(data, tuple):
            return data

        if 'role' in data:
            try:
                new_role = ProjectMemberRole(data['role'])
            except ValueError:
                return ApiResponse.error(f"Invalid role: {data['role']}", 400).to_response()
            if new_role == ProjectMemberRole.OWNER:
                return ApiResponse.error("Cannot assign owner role via API", 400).to_response()
            if not _can_manage_target(actor_role, new_role):
                return ApiResponse.error(
                    "Insufficient permissions to assign this role", 403
                ).to_response()
            member.role = new_role
        if 'status' in data:
            try:
                member.status = ProjectMemberStatus(data['status'])
            except ValueError:
                return ApiResponse.error(f"Invalid status: {data['status']}", 400).to_response()

        db.session.commit()
        _invalidate_project_users(project_id)
        invalidate_user_caches(user_id, invalidate_dashboard=True)
        return ApiResponse.success(
            member.to_dict(include_user=True),
            "Project member updated successfully"
        ).to_response()
    except Exception as e:
        db.session.rollback()
        return ApiResponse.error(f"Failed to update project member: {str(e)}", 500).to_response()


@projects_bp.route('/<int:project_id>/members/<int:user_id>', methods=['DELETE'])
@unified_auth_required
def remove_project_member(project_id, user_id):
    """移除项目成员。"""
    try:
        current_user = get_current_user()
        project = Project.query.get(project_id)
        if not project:
            return ApiResponse.not_found("Project not found").to_response()
        if not current_user.can_manage_project(project):
            return ApiResponse.forbidden("Access denied").to_response()
        if user_id == project.owner_id:
            return ApiResponse.error("Cannot remove project owner", 400).to_response()
        if user_id == current_user.id:
            return ApiResponse.error("Cannot remove your own membership", 400).to_response()

        member = ProjectMember.query.filter_by(
            project_id=project_id,
            user_id=user_id
        ).first()
        if not member:
            return ApiResponse.not_found("Project member not found").to_response()

        actor_role = current_user.get_project_role(project)
        if not _can_manage_target(actor_role, member.role):
            return ApiResponse.error(
                "Insufficient permissions to remove this member", 403
            ).to_response()

        db.session.delete(member)
        db.session.commit()
        _invalidate_project_users(project_id)
        # 被移除成员已不在 _project_member_user_ids 中，需要单独清理其缓存
        invalidate_user_caches(user_id, invalidate_dashboard=True)
        return ApiResponse.success(None, "Project member removed successfully").to_response()
    except Exception as e:
        db.session.rollback()
        return ApiResponse.error(f"Failed to remove project member: {str(e)}", 500).to_response()
