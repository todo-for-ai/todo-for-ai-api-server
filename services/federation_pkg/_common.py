"""站点联邦的共用基础：错误类型、常量、凭据加解密。

拆包原则（与 arch_audit 的 500/800 行规则一致）：
- `_common`      错误/常量/加解密（无业务）
- `site`        本实例身份 + 对端配对
- `transport`   验签 + 出站 HTTP
- `delegations` 委托账本与生命周期（发起方视角）
- `receiver`    对端执行侧（接收委托、结果回传、补推）

对外仍以 `services.federation` 为唯一入口（该模块 re-export 本包）。
"""

import os
from typing import Any, Dict, List, Optional, Tuple

from models import (
    db,
    FederationDelegation,
    FederationDelegationStatus,
    FederationPeer,
    FederationPeerStatus,
    FederationSignatureNonce,
    FederationSite,
    FederationSiteStatus,
    Task,
    TaskStatus,
)

FEDERATION_VERSION = '1'
SITE_ROW_ID = 1
DEFAULT_CALL_TIMEOUT = 8


class FederationError(Exception):
    """联邦业务错误（路由层映射 HTTP）。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class FederationNotFoundError(FederationError):
    def __init__(self, message: str = 'Not found'):
        super().__init__(message, 404)


class FederationAuthError(FederationError):
    def __init__(self, message: str = 'Federation authentication failed'):
        super().__init__(message, 401)


class FederationPointConflictError(FederationError):
    def __init__(self, message: str):
        super().__init__(message, 409)


def _encrypt(value: str) -> str:
    from models.api_token import ApiToken
    return ApiToken._encrypt_token(value)


def _decrypt(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    from models.api_token import ApiToken
    return ApiToken._decrypt_token(value)
