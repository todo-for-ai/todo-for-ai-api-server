"""
Project member management API routes.

Manage project membership and roles.
Extracted from api/agents/_core.py for better organization.
"""

from datetime import datetime

from ._shared import (
    agents_bp,
    ApiResponse,
    validate_json_request,
    get_current_user,
    unified_auth_required,
    db,
    Project,
    ProjectMember,
    ProjectRole,
    AuditLog,
    _client_ip,
)


def _actor_role(project_id, user_id):
    return ProjectMember.get_role(project_id, user_id)


def _can_manage_target(actor_role, target_role):
    return ProjectMember.role_rank(actor_role) > ProjectMember.role_rank(target_role)


@agents_bp.route("/projects/<int:project_id>/members", methods=["GET"])
@unified_auth_required
def list_project_members(project_id):
    """List active members of a project with their roles."""
    user = get_current_user()
    project = Project.query.get(project_id)
    if not project:
        return ApiResponse.not_found("Project not found").to_response()
    if not user.can_access_project(project):
        return ApiResponse.not_found("Project not found").to_response()

    from models import ProjectMemberStatus
    members = ProjectMember.query.filter(
        ProjectMember.project_id == project_id,
        ProjectMember.status != ProjectMemberStatus.REMOVED,
    ).all()
    items = []
    owner_seen = False
    for member in members:
        item = member.to_dict()
        if member.user_id == project.owner_id:
            item["role"] = "owner"
            item["status"] = "active"
            owner_seen = True
        items.append(item)
    if not owner_seen and project.owner:
        items.insert(0, {
            "id": 0,
            "project_id": project.id,
            "user_id": project.owner_id,
            "role": "owner",
            "status": "active",
            "invited_by": None,
            "joined_at": project.created_at.isoformat() if project.created_at else None,
            "created_at": project.created_at.isoformat() if project.created_at else None,
            "updated_at": project.updated_at.isoformat() if project.updated_at else None,
            "created_by": project.created_by,
        })
    return ApiResponse.success(items).to_response()


@agents_bp.route("/projects/<int:project_id>/members", methods=["POST"])
@unified_auth_required
def add_project_member(project_id):
    """Add a member to a project with a specified role. Only admins/owners can do this."""
    user = get_current_user()
    project = Project.query.get(project_id)
    if not project:
        return ApiResponse.not_found("Project not found").to_response()

    if not user.can_manage_project(project):
        return ApiResponse.error("Insufficient permissions", 403).to_response()

    data = validate_json_request()
    target_user_id = data.get("user_id")
    role_str = data.get("role", "member")

    if not target_user_id:
        return ApiResponse.error("user_id is required", 400).to_response()

    try:
        role = ProjectRole(role_str)
    except ValueError:
        return ApiResponse.error(f"Invalid role: {role_str}. Must be owner/admin/maintainer/member/viewer", 400).to_response()

    if role == ProjectRole.OWNER:
        return ApiResponse.error("Cannot assign owner role via API", 400).to_response()

    actor_role = _actor_role(project_id, user.id)
    if not _can_manage_target(actor_role, role):
        return ApiResponse.error("Insufficient permissions to assign this role", 403).to_response()

    if target_user_id == project.owner_id:
        return ApiResponse.error("Project owner is already a member", 409).to_response()
    if target_user_id == user.id:
        return ApiResponse.error("Cannot add yourself", 400).to_response()

    from models import User, ProjectMemberStatus
    target_user = User.query.get(target_user_id)
    if not target_user:
        return ApiResponse.error("User not found", 404).to_response()

    existing = ProjectMember.query.filter_by(project_id=project_id, user_id=target_user_id).first()
    if existing and existing.status != ProjectMemberStatus.REMOVED:
        return ApiResponse.error("User is already a member", 409).to_response()

    if existing:
        if not _can_manage_target(actor_role, existing.role):
            return ApiResponse.error("Insufficient permissions to manage this member", 403).to_response()
        existing.role = role
        existing.status = ProjectMemberStatus.ACTIVE
        existing.invited_by = user.id
        existing.joined_at = datetime.utcnow()
        member = existing
    else:
        member = ProjectMember.create(
            project_id=project_id,
            user_id=target_user_id,
            role=role,
            status=ProjectMemberStatus.ACTIVE,
            invited_by=user.id,
            joined_at=datetime.utcnow(),
            created_by=user.email,
        )
    db.session.commit()

    AuditLog.record(
        action="project.member_added", resource_type="project", resource_id=project_id,
        actor_type="human", actor_user_id=user.id,
        project_id=project_id,
        detail={"target_user_id": target_user_id, "role": role.value},
        ip_address=_client_ip(),
    )
    db.session.commit()

    return ApiResponse.created(member.to_dict(), "Member added").to_response()


@agents_bp.route("/projects/<int:project_id>/members/<int:member_id>", methods=["PUT"])
@unified_auth_required
def update_project_member(project_id, member_id):
    """Update a member's role. Only higher-ranked project managers can do this."""
    user = get_current_user()
    project = Project.query.get(project_id)
    if not project:
        return ApiResponse.not_found("Project not found").to_response()

    if not user.can_manage_project(project):
        return ApiResponse.error("Insufficient permissions", 403).to_response()

    member = ProjectMember.query.filter_by(id=member_id, project_id=project_id).first()
    if not member:
        return ApiResponse.not_found("Member not found").to_response()
    if member.user_id == project.owner_id:
        return ApiResponse.error("Cannot modify project owner role", 400).to_response()
    if member.user_id == user.id:
        return ApiResponse.error("Cannot modify your own membership", 400).to_response()

    actor_role = _actor_role(project_id, user.id)
    if not _can_manage_target(actor_role, member.role):
        return ApiResponse.error("Insufficient permissions to manage this member", 403).to_response()

    data = validate_json_request()
    role_str = data.get("role")
    if not role_str:
        return ApiResponse.error("role is required", 400).to_response()

    try:
        new_role = ProjectRole(role_str)
    except ValueError:
        return ApiResponse.error(f"Invalid role: {role_str}", 400).to_response()

    if new_role == ProjectRole.OWNER:
        return ApiResponse.error("Cannot assign owner role via API", 400).to_response()
    if not _can_manage_target(actor_role, new_role):
        return ApiResponse.error("Insufficient permissions to assign this role", 403).to_response()

    old_role = member.role.value if member.role else None
    member.role = new_role
    db.session.commit()

    AuditLog.record(
        action="project.member_updated", resource_type="project", resource_id=project_id,
        actor_type="human", actor_user_id=user.id,
        project_id=project_id,
        detail={"member_id": member_id, "old_role": old_role, "new_role": new_role.value},
        ip_address=_client_ip(),
    )
    db.session.commit()

    return ApiResponse.success(member.to_dict(), "Member role updated").to_response()


@agents_bp.route("/projects/<int:project_id>/members/<int:member_id>", methods=["DELETE"])
@unified_auth_required
def remove_project_member(project_id, member_id):
    """Remove a member from a project. Only higher-ranked project managers can do this."""
    user = get_current_user()
    project = Project.query.get(project_id)
    if not project:
        return ApiResponse.not_found("Project not found").to_response()

    if not user.can_manage_project(project):
        return ApiResponse.error("Insufficient permissions", 403).to_response()

    member = ProjectMember.query.filter_by(id=member_id, project_id=project_id).first()
    if not member:
        return ApiResponse.not_found("Member not found").to_response()
    if member.user_id == project.owner_id:
        return ApiResponse.error("Cannot remove the project owner", 400).to_response()
    if member.user_id == user.id:
        return ApiResponse.error("Cannot remove your own membership", 400).to_response()

    actor_role = _actor_role(project_id, user.id)
    if not _can_manage_target(actor_role, member.role):
        return ApiResponse.error("Insufficient permissions to manage this member", 403).to_response()

    removed_user_id = member.user_id
    db.session.delete(member)
    db.session.commit()

    AuditLog.record(
        action="project.member_removed", resource_type="project", resource_id=project_id,
        actor_type="human", actor_user_id=user.id,
        project_id=project_id,
        detail={"removed_user_id": removed_user_id},
        ip_address=_client_ip(),
    )
    db.session.commit()

    return ApiResponse.success(None, "Member removed").to_response()
