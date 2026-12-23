"""
通知中心 API
"""

from datetime import datetime

from flask import Blueprint, request
from sqlalchemy import func

from api.base import ApiResponse, paginate_query
from core.auth import unified_auth_required, get_current_user
from models import db, UserNotification

from .notification_service import get_notification_event_catalog


notifications_bp = Blueprint('notifications', __name__)


def _parse_bool(value):
    return str(value or '').strip().lower() in {'1', 'true', 'yes', 'on'}


def _unread_stats(user_id):
    """返回 (未读总数, {category: 未读数})，口径与 unread-count 一致。"""
    rows = db.session.query(
        UserNotification.category,
        func.count(UserNotification.id),
    ).filter(
        UserNotification.user_id == user_id,
        UserNotification.archived_at.is_(None),
        UserNotification.read_at.is_(None),
    ).group_by(UserNotification.category).all()
    by_category = {}
    total = 0
    for category, count in rows:
        value = int(count or 0)
        if value <= 0:
            continue
        by_category[str(category or 'other')] = value
        total += value
    return total, by_category


def _find_owned_notification(user_id, notification_id):
    return UserNotification.query.filter_by(
        id=notification_id,
        user_id=user_id,
    ).first()


@notifications_bp.route('', methods=['GET'])
@unified_auth_required
def list_notifications():
    current_user = get_current_user()
    page = max(1, request.args.get('page', 1, type=int) or 1)
    per_page = request.args.get('per_page', 20, type=int) or 20
    per_page = max(1, min(per_page, 100))
    unread_only = _parse_bool(request.args.get('unread_only'))
    include_archived = _parse_bool(request.args.get('include_archived'))
    category = str(request.args.get('category') or '').strip().lower()
    level = str(request.args.get('level') or '').strip().lower()

    query = UserNotification.query.filter(
        UserNotification.user_id == current_user.id,
    )
    if not include_archived:
        query = query.filter(UserNotification.archived_at.is_(None))
    if unread_only:
        query = query.filter(UserNotification.read_at.is_(None))
    if category:
        query = query.filter(UserNotification.category == category)
    if level:
        query = query.filter(UserNotification.level == level)
    query = query.order_by(
        UserNotification.created_at.desc(),
        UserNotification.id.desc(),
    )

    result = paginate_query(query, page=page, per_page=per_page, max_per_page=100)
    unread_count, unread_by_category = _unread_stats(current_user.id)
    result['unread_count'] = unread_count
    result['unread_by_category'] = unread_by_category
    return ApiResponse.success(result, 'Notifications retrieved successfully').to_response()


@notifications_bp.route('/unread-count', methods=['GET'])
@unified_auth_required
def get_unread_count():
    current_user = get_current_user()
    count, by_category = _unread_stats(current_user.id)
    return ApiResponse.success(
        {'count': count, 'by_category': by_category},
        'Unread count retrieved successfully',
    ).to_response()


@notifications_bp.route('/<int:notification_id>/read', methods=['POST'])
@unified_auth_required
def mark_notification_read(notification_id):
    current_user = get_current_user()
    row = _find_owned_notification(current_user.id, notification_id)
    if not row:
        return ApiResponse.not_found('Notification not found').to_response()

    if not row.read_at:
        row.read_at = datetime.utcnow()
        db.session.commit()

    return ApiResponse.success(row.to_dict(), 'Notification marked as read').to_response()


@notifications_bp.route('/<int:notification_id>/unread', methods=['POST'])
@unified_auth_required
def mark_notification_unread(notification_id):
    current_user = get_current_user()
    row = _find_owned_notification(current_user.id, notification_id)
    if not row:
        return ApiResponse.not_found('Notification not found').to_response()

    if row.read_at:
        row.read_at = None
        db.session.commit()

    return ApiResponse.success(row.to_dict(), 'Notification marked as unread').to_response()


@notifications_bp.route('/<int:notification_id>/archive', methods=['POST'])
@notifications_bp.route('/<int:notification_id>', methods=['DELETE'])
@unified_auth_required
def archive_notification(notification_id):
    current_user = get_current_user()
    row = _find_owned_notification(current_user.id, notification_id)
    if not row:
        return ApiResponse.not_found('Notification not found').to_response()

    if not row.archived_at:
        row.archived_at = datetime.utcnow()
        db.session.commit()

    return ApiResponse.success(row.to_dict(), 'Notification archived').to_response()


@notifications_bp.route('/<int:notification_id>/unarchive', methods=['POST'])
@unified_auth_required
def unarchive_notification(notification_id):
    current_user = get_current_user()
    row = _find_owned_notification(current_user.id, notification_id)
    if not row:
        return ApiResponse.not_found('Notification not found').to_response()

    if row.archived_at:
        row.archived_at = None
        db.session.commit()

    return ApiResponse.success(row.to_dict(), 'Notification restored').to_response()


@notifications_bp.route('/read-all', methods=['POST'])
@unified_auth_required
def mark_all_notifications_read():
    current_user = get_current_user()
    now = datetime.utcnow()
    updated = UserNotification.query.filter(
        UserNotification.user_id == current_user.id,
        UserNotification.archived_at.is_(None),
        UserNotification.read_at.is_(None),
    ).update({UserNotification.read_at: now}, synchronize_session=False)
    db.session.commit()

    return ApiResponse.success({'updated': int(updated or 0)}, 'All notifications marked as read').to_response()


@notifications_bp.route('/archive-read', methods=['POST'])
@unified_auth_required
def archive_read_notifications():
    current_user = get_current_user()
    now = datetime.utcnow()
    archived = UserNotification.query.filter(
        UserNotification.user_id == current_user.id,
        UserNotification.archived_at.is_(None),
        UserNotification.read_at.isnot(None),
    ).update({UserNotification.archived_at: now}, synchronize_session=False)
    db.session.commit()

    return ApiResponse.success({'archived': int(archived or 0)}, 'Read notifications archived').to_response()


@notifications_bp.route('/notification-event-catalog', methods=['GET'])
@unified_auth_required
def get_notification_event_catalog_api():
    return ApiResponse.success(
        {'items': get_notification_event_catalog()},
        'Notification event catalog retrieved successfully',
    ).to_response()
