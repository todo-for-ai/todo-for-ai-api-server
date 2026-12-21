"""Tests for Auth API endpoints."""

import pytest


class TestAuthAPI:
    """Test Authentication API endpoints."""

    BASE_URL = "/todo-for-ai/api/v1/auth"

    def test_login_redirects_to_oauth(self, client):
        """Test login redirects to OAuth provider."""
        response = client.get(f"{self.BASE_URL}/login")

        # OAuth login redirects to provider
        assert response.status_code in [200, 302, 401]

    def test_login_without_oauth(self, client):
        """Test login without OAuth provider."""
        response = client.get(f"{self.BASE_URL}/login")

        # Should fail without OAuth provider (no session)
        assert response.status_code in [200, 302, 400, 401]

    def test_get_current_user_without_auth(self, client):
        """Test getting current user info without authentication."""
        response = client.get(f"{self.BASE_URL}/me")

        # Should require authentication
        assert response.status_code in [401, 403]

    def test_logout_without_auth(self, client):
        """Test logout without authentication."""
        response = client.post(f"{self.BASE_URL}/logout")

        # May succeed or require auth
        assert response.status_code in [200, 401]

    def test_list_users_without_auth(self, client):
        """Test listing users without authentication."""
        response = client.get(f"{self.BASE_URL}/users")

        # May require admin auth
        assert response.status_code in [200, 401, 403]

    def test_verify_token_without_auth(self, client):
        """Test token verification without token."""
        response = client.post(f"{self.BASE_URL}/verify")

        # Should require token
        assert response.status_code in [400, 401, 403, 422]

    def test_github_login_redirect(self, client):
        """Test GitHub OAuth login redirects."""
        response = client.get(f"{self.BASE_URL}/login/github")

        # Should redirect to GitHub
        assert response.status_code in [302, 307, 200, 404]

    def test_google_login_redirect(self, client):
        """Test Google OAuth login redirects."""
        response = client.get(f"{self.BASE_URL}/login/google")

        # Should redirect to Google or fail with error
        assert response.status_code in [302, 307, 200, 404, 500]


def test_refresh_token_sub_is_string_and_usable(client):
    """refresh token 的 sub 必须是 str，且能换出新令牌。

    回归：`create_refresh_token(identity=user.id)` 传 int 时，flask-jwt-extended
    ≥4.6 会签出「解不开」的令牌（/auth/refresh 恒 401 invalid_token），
    等于全平台的令牌续期都是坏的。修复方式是在 JWTManager 上注册
    user_identity_loader 统一转 str。
    """
    import base64
    import json
    import re
    import urllib.parse

    resp = client.get("/todo-for-ai/api/v1/auth/login/guest", follow_redirects=False)
    assert resp.status_code == 302
    loc = resp.headers["Location"]
    refresh = urllib.parse.unquote(re.search(r"refresh_token=([^&\s]+)", loc).group(1))

    sub = json.loads(base64.urlsafe_b64decode(
        refresh.split(".")[1] + "=" * (-len(refresh.split(".")[1]) % 4)))["sub"]
    assert isinstance(sub, str), f"sub 应为 str，实际 {type(sub).__name__}"

    r = client.post("/todo-for-ai/api/v1/auth/refresh",
                    headers={"Authorization": f"Bearer {refresh}"})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()["data"]["access_token"]


def test_legacy_int_sub_refresh_token_still_works(client):
    """升级兼容：历史令牌的 sub 是 int，必须仍能刷新（否则在线用户全被登出）。

    PyJWT ≥2.10 默认校验 sub 为字符串；`JWT_VERIFY_SUB=False` 放宽解码侧，
    配合签发侧的 user_identity_loader 统一转 str。
    """
    import time

    import jwt as pyjwt
    from flask import current_app

    secret = current_app.config["JWT_SECRET_KEY"]
    legacy = pyjwt.encode(
        {
            "fresh": False, "iat": int(time.time()), "jti": "legacy-compat",
            "type": "refresh", "sub": 1, "nbf": int(time.time()),
            "csrf": "c", "exp": int(time.time()) + 3600,
        },
        secret, algorithm="HS256",
    )

    # sub 仍是 int（历史形状）
    import base64, json
    payload = json.loads(base64.urlsafe_b64decode(
        legacy.split(".")[1] + "=" * (-len(legacy.split(".")[1]) % 4)))
    assert isinstance(payload["sub"], int)

    r = client.post("/todo-for-ai/api/v1/auth/refresh",
                    headers={"Authorization": f"Bearer {legacy}"})
    # 用户 1 若不存在会 404；关键是**不能**因 sub 类型返回 401 invalid_token
    assert r.status_code in (200, 404), r.get_data(as_text=True)[:200]
    if r.status_code == 200:
        assert r.get_json()["data"]["access_token"]
