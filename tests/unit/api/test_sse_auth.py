"""SSE 认证回归：允许 EventSource 用查询参数携带登录 JWT。"""

from datetime import timedelta
import uuid

import pytest
from flask_jwt_extended import create_access_token

from models import ApiToken, User, db

SSE_URL = '/todo-for-ai/api/v1/sse/collaboration'


@pytest.fixture
def sse_user(db_session):
    suffix = uuid.uuid4().hex[:8]
    user = User(
        username=f'sse_auth_user_{suffix}',
        email=f'sse_auth_user_{suffix}@example.com',
    )
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture(autouse=True)
def stub_sse_stream(monkeypatch):
    """避免测试客户端消费无限事件流。"""
    monkeypatch.setattr(
        'api.sse._sse_stream',
        lambda user_id, last_event_id: iter([': test\n\n']),
    )


def _sse_get(client, **params):
    return client.get(SSE_URL, query_string=params, buffered=False)


def test_sse_accepts_query_jwt(client, sse_user):
    token = create_access_token(identity=str(sse_user.id))
    resp = _sse_get(client, token=token)
    assert resp.status_code == 200
    assert resp.mimetype == 'text/event-stream'
    resp.close()


def test_sse_rejects_missing_token(client, sse_user):
    resp = _sse_get(client)
    assert resp.status_code == 401
    resp.close()


def test_sse_rejects_invalid_query_jwt(client, sse_user):
    resp = _sse_get(client, token='not-a-valid-jwt')
    assert resp.status_code == 401
    resp.close()


def test_sse_rejects_expired_query_jwt(client, sse_user):
    token = create_access_token(
        identity=str(sse_user.id),
        expires_delta=timedelta(seconds=-10),
    )
    resp = _sse_get(client, token=token)
    assert resp.status_code == 401
    resp.close()


def test_sse_still_accepts_query_api_token(client, db_session, sse_user):
    api_token, raw_token = ApiToken.generate_token('sse-query-api-token')
    api_token.user_id = sse_user.id
    db_session.add(api_token)
    db_session.commit()

    resp = _sse_get(client, token=raw_token)
    assert resp.status_code == 200
    assert resp.mimetype == 'text/event-stream'
    resp.close()


def test_regular_endpoint_does_not_accept_query_jwt(client, sse_user):
    token = create_access_token(identity=str(sse_user.id))
    resp = client.get('/todo-for-ai/api/v1/auth/me', query_string={'token': token})
    assert resp.status_code == 401


def test_regular_endpoint_still_accepts_header_jwt(client, sse_user):
    token = create_access_token(identity=str(sse_user.id))
    resp = client.get(
        '/todo-for-ai/api/v1/auth/me',
        headers={'Authorization': f'Bearer {token}'},
    )
    assert resp.status_code == 200
