"""站点联邦业务层 —— 对外门面（实现已按域拆到 `services/federation_pkg/`）。

旧代码从这里 import 的所有名字都保持不变：
::

    from services.federation import create_peer, dispatch_delegation, ...

拆包后的分域：
- `_common`      错误类型 / 常量 / 凭据加解密
- `site`        本实例身份、对端配对与撤销
- `transport`   入站验签（HMAC + 防重放）、出站签名调用
- `delegations` 发起方视角的委托账本与生命周期
- `receiver`    对端执行侧（接收委托、结果回传、手动补推）
"""

from .federation_pkg import _common as _pkg_common  # noqa: F401
from .federation_pkg import site as _pkg_site  # noqa: F401
from .federation_pkg import transport as _pkg_transport  # noqa: F401
from .federation_pkg import delegations as _pkg_delegations  # noqa: F401
from .federation_pkg import receiver as _pkg_receiver  # noqa: F401

from models import (  # noqa: F401 — 路由层历史上从这里取枚举
    FederationDelegationStatus,
    FederationPeerStatus,
    FederationSiteStatus,
)

from .federation_pkg._common import (  # noqa: F401
    DEFAULT_CALL_TIMEOUT,
    FEDERATION_VERSION,
    SITE_ROW_ID,
    FederationAuthError,
    FederationError,
    FederationNotFoundError,
    FederationPointConflictError,
    _decrypt,
    _encrypt,
)

# ── 站点身份与对端 ──
from .federation_pkg.site import (  # noqa: F401
    _normalize_url,
    accept_inbound,
    create_peer,
    get_or_create_site,
    get_peer,
    inbound_status,
    list_peers,
    revoke_peer,
    site_public_dict,
    update_peer,
)

# ── 传输（入站验签 + 出站调用）──
from .federation_pkg.transport import (  # noqa: F401
    CalledSiteResponse,
    _shared_secret_for_inbound,
    _shared_secret_for_outbound,
    authenticate_inbound,
    call_peer,
    check_peer_health,
)

# ── 委托账本（发起方）──
from .federation_pkg.delegations import (  # noqa: F401
    _delegation_public_dict,
    _new_delegation_id,
    _reconcile_local_task,
    cancel_delegation,
    delegation_views,
    dispatch_delegation,
    inbound_pending,
    record_delegation_progress,
    record_delegation_result,
    retry_delegation,
    sweep_timeouts,
)

# ── 对端执行侧 ──
from .federation_pkg.receiver import (  # noqa: F401
    _default_project_id,
    _federation_tags,
    _find_delegation_task,
    callback_delegation_result,
    cancel_local_task_for_delegation,
    create_local_task_for_delegation,
    federation_origin_for_task,
    notify_origin_after_commit,
    report_progress_to_origin,
    resend_origin_result,
)


def sweep_all(now=None):
    """全局调度器的一阶段：过期委托判超时。

    （保留在门面里：它是编排器视角的组合动作，不属于任何单一域。）
    """
    timeouts = sweep_timeouts(now=now)
    return {'delegations_timed_out': timeouts}
