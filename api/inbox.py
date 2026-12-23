"""
统一站内信 API

两套蓝图共享同一套实现：
- ``inbox_bp``      真实用户（JWT / API Token）→ /todo-for-ai/api/v1/inbox
- ``agent_inbox_bp`` Agent（AgentSession Bearer ags_）→ /todo-for-ai/api/v1/agent/inbox

支持真实用户 ↔ 真实用户、真实用户 ↔ Agent、Agent ↔ Agent、Agent ↔ 真实用户
四类通信。
"""

from __future__ import annotations

from flask import Blueprint, g, request

from api import inbox_service
from api.agent_common import agent_session_required
from api.base import ApiResponse
from core.auth import unified_auth_required, get_current_user


def _error_response(exc: inbox_service.InboxError):
    return ApiResponse.error(exc.message, exc.code).to_response()


def _parse_bool_arg(args, name: str, default: bool = False) -> bool:
    if name not in args:
        return default
    raw = str(args.get(name) or '').strip().lower()
    if raw == '':
        return default
    if raw in {'1', 'true', 'yes', 'on'}:
        return True
    if raw in {'0', 'false', 'no', 'off'}:
        return False
    raise inbox_service.InboxError(f'{name} must be a boolean', 400)


def _parse_optional_positive_int_arg(args, name: str):
    raw = args.get(name)
    if raw is None or raw == '':
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise inbox_service.InboxError(
            f'{name} must be a positive integer', 400,
        )
    if value <= 0:
        raise inbox_service.InboxError(f'{name} must be a positive integer', 400)
    return value


def _parse_pagination_args():
    page = _parse_optional_positive_int_arg(request.args, 'page') or 1
    per_page = _parse_optional_positive_int_arg(request.args, 'per_page') or 20
    if per_page > 100:
        raise inbox_service.InboxError(
            'per_page must be between 1 and 100', 400,
        )
    return page, per_page


def _json_body():
    payload = request.get_json(silent=True)
    if payload is None:
        raise inbox_service.InboxError(
            'Request body must be a JSON object', 400,
        )
    return payload


def create_inbox_blueprint(name: str, auth_decorator, actor_getter) -> Blueprint:
    bp = Blueprint(name, __name__)

    @bp.route('/messages', methods=['GET'])
    @auth_decorator
    def list_inbox_messages():
        try:
            actor = actor_getter()
            args = request.args
            page, per_page = _parse_pagination_args()
            direction = (args.get('direction') or 'all').strip().lower()
            result = inbox_service.list_messages(
                actor,
                direction=direction,
                peer_user_id=_parse_optional_positive_int_arg(
                    args, 'peer_user_id'),
                peer_agent_id=_parse_optional_positive_int_arg(
                    args, 'peer_agent_id'),
                thread_key=args.get('thread_key'),
                task_id=_parse_optional_positive_int_arg(args, 'task_id'),
                unread_only=_parse_bool_arg(args, 'unread_only'),
                include_archived=_parse_bool_arg(args, 'include_archived'),
                q=args.get('q'),
                page=page,
                per_page=per_page,
            )
            return ApiResponse.success(
                result, 'Messages retrieved successfully',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/messages', methods=['POST'])
    @auth_decorator
    def send_inbox_message():
        try:
            actor = actor_getter()
            row, duplicate = inbox_service.send_message(
                actor, _json_body(),
            )
            return ApiResponse.success(
                inbox_service.serialize_message(row, actor),
                'Message already sent' if duplicate else 'Message sent successfully',
                code=200 if duplicate else 201,
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/messages/<int:message_id>', methods=['GET'])
    @auth_decorator
    def get_inbox_message(message_id: int):
        try:
            actor = actor_getter()
            data = inbox_service.get_message(actor, message_id)
            return ApiResponse.success(
                data, 'Message retrieved successfully',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/messages/<int:message_id>/read', methods=['POST'])
    @auth_decorator
    def mark_inbox_message_read(message_id: int):
        try:
            actor = actor_getter()
            row = inbox_service.mark_message_read(actor, message_id, True)
            return ApiResponse.success(
                inbox_service.serialize_message(row, actor),
                'Message marked as read',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/messages/<int:message_id>/unread', methods=['POST'])
    @auth_decorator
    def mark_inbox_message_unread(message_id: int):
        try:
            actor = actor_getter()
            row = inbox_service.mark_message_read(actor, message_id, False)
            return ApiResponse.success(
                inbox_service.serialize_message(row, actor),
                'Message marked as unread',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/messages/<int:message_id>/archive', methods=['POST'])
    @auth_decorator
    def archive_inbox_message(message_id: int):
        try:
            actor = actor_getter()
            row = inbox_service.archive_message(actor, message_id, True)
            return ApiResponse.success(
                inbox_service.serialize_message(row, actor),
                'Message archived',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/messages/<int:message_id>/unarchive', methods=['POST'])
    @auth_decorator
    def unarchive_inbox_message(message_id: int):
        try:
            actor = actor_getter()
            row = inbox_service.archive_message(actor, message_id, False)
            return ApiResponse.success(
                inbox_service.serialize_message(row, actor),
                'Message restored',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/messages/read', methods=['POST'])
    @auth_decorator
    def bulk_mark_inbox_messages_read():
        try:
            actor = actor_getter()
            updated, count = inbox_service.bulk_mark_read(actor, _json_body())
            return ApiResponse.success(
                {'updated': updated, 'unread_count': count},
                'Messages marked as read',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/archive-read', methods=['POST'])
    @auth_decorator
    def archive_read_inbox_messages():
        try:
            actor = actor_getter()
            archived, count = inbox_service.archive_read_messages(actor)
            return ApiResponse.success(
                {'archived': archived, 'unread_count': count},
                'Read messages archived',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/conversations', methods=['GET'])
    @auth_decorator
    def list_inbox_conversations():
        try:
            actor = actor_getter()
            page, per_page = _parse_pagination_args()
            include_archived = _parse_bool_arg(
                request.args, 'include_archived',
            )
            result = inbox_service.list_conversations(
                actor,
                include_archived=include_archived,
                page=page,
                per_page=per_page,
            )
            return ApiResponse.success(
                result, 'Conversations retrieved successfully',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/unread-count', methods=['GET'])
    @auth_decorator
    def get_inbox_unread_count():
        try:
            actor = actor_getter()
            data = {
                'count': inbox_service.unread_count(actor),
                'threads': inbox_service.unread_threads(actor),
            }
            return ApiResponse.success(
                data, 'Unread count retrieved successfully',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    @bp.route('/peers', methods=['GET'])
    @auth_decorator
    def list_inbox_peers():
        try:
            actor = actor_getter()
            args = request.args
            limit = _parse_optional_positive_int_arg(args, 'limit') or 50
            if limit > inbox_service.MAX_PEERS_LIMIT:
                raise inbox_service.InboxError(
                    f'limit must be between 1 and '
                    f'{inbox_service.MAX_PEERS_LIMIT}', 400,
                )
            result = inbox_service.list_peers(
                actor,
                type_filter=args.get('type'),
                q=args.get('q'),
                limit=limit,
            )
            return ApiResponse.success(
                result, 'Peers retrieved successfully',
            ).to_response()
        except inbox_service.InboxError as exc:
            return _error_response(exc)

    return bp


def _current_user_actor():
    return inbox_service.user_actor(get_current_user())


def _current_agent_actor():
    return inbox_service.agent_actor(g.current_agent)


inbox_bp = create_inbox_blueprint(
    'inbox', unified_auth_required, _current_user_actor,
)
agent_inbox_bp = create_inbox_blueprint(
    'agent_inbox', agent_session_required, _current_agent_actor,
)
