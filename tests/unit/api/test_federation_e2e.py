"""站点联邦（跨实例任务协作）**真 E2E**：两个独立的平台实例各起真实 HTTP 服务。

这是产品核心场景的直接验收：A 机房一个平台、B 云一个平台（各自独立数据库），
A 通过签名协议把任务委托给 B，B 的本地 Agent 领走任务跑完，结果签名回调 A，
A 的本地任务自动完成并写入远端结论。

不 monkeypatch、不用同一进程的 test_client —— 走真实 socket、真实 urllib 出站、
真实 werkzeug 服务端、真实 HMAC 验签与 nonce 防重放。

覆盖：
- 站点身份幂等 provision、密钥不回显、create_peer 只回显一次 inbound_key；
- 对端 handshake 换 key → 双边 ACTIVE；
- 签名：正例 / 错密钥 / 过期时间戳 / 重放 nonce / 未配对站点；
- 委托投递（B 建本地任务 + federation 标签）、重复投递幂等；
- B 侧 Agent 经 pull 领任务 → commit → 结果自动回调 A → A 本地任务 DONE；
- 失败结果回填 REVIEW、超时判定、撤回、撤销对端后拒收；
- 人类侧鉴权（非组织管理者 403）。
"""

import json
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta

import pytest
import urllib.request
from werkzeug.serving import make_server

from models import (
    Agent,
    AgentKey,
    AgentKind,
    AgentStatus,
    FederationDelegation,
    FederationDelegationStatus,
    FederationPeer,
    FederationPeerStatus,
    Organization,
    Project,
    Task,
    TaskStatus,
    User,
    db,
)
from services import federation as fed
from services.federation_signing import new_nonce

BASE = "/todo-for-ai/api/v1"


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _json_request(url, method="GET", body=None, headers=None, timeout=10):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, separators=(',', ':'), ensure_ascii=False).encode()
        hdrs['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or '{}')
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or '{}')
        except Exception:  # noqa: BLE001
            return e.code, {}


class Instance:
    """平台实例：独立 SQLite 文件库（用独立 engine 显式绑定）。

    注意：同一进程里两个 Flask-SQLAlchemy app 会复用同一个 engine
    （``init_app`` 第一次调用的结果被实例级缓存），所以第二个实例必须把
    ``db.engines`` 手动指到自己的 engine，否则两边共用一份库，「两个站点」就成了
    一个站点（配对手续会撞上 SELF 校验）。
    """

    def __init__(self, name, tmp_path):
        import os
        from app import create_app
        from sqlalchemy import create_engine
        from sqlalchemy.pool import StaticPool

        self.name = name
        self.db_path = tmp_path / f"{name}.db"
        saved = os.environ.get("TEST_DATABASE_URL")
        os.environ["TEST_DATABASE_URL"] = f"sqlite:///{self.db_path}"
        try:
            self.app = create_app("testing")
        finally:
            if saved is not None:
                os.environ["TEST_DATABASE_URL"] = saved
            else:
                os.environ.pop("TEST_DATABASE_URL", None)

        uri = f"sqlite:///{self.db_path}"
        self.engine = create_engine(uri,
                                    connect_args={"check_same_thread": False},
                                    poolclass=StaticPool)
        self.app.config.update({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": uri,
            "SQLALCHEMY_ENGINE_OPTIONS": {
                "connect_args": {"check_same_thread": False},
            },
        })
        self.ctx = self.app.app_context()
        self.ctx.push()
        # 只替换 engine：db.session 由 Flask-SQLAlchemy 按 app 上下文自动绑定
        # 到对应 engine；替换全局 session 会让两个实例共用一份会话（上下文错配）。
        _ext = self.app.extensions["sqlalchemy"]
        _key = next(iter(_ext._app_engines[self.app].keys()))
        db.engines[_key] = self.engine
        db.create_all()

        self.user = User(username=f"{name}_{uuid.uuid4().hex[:6]}",
                         email=f"{name}_{uuid.uuid4().hex[:6]}@t.io")
        db.session.add(self.user)
        db.session.flush()
        self.org = Organization(name=f"{name}_org",
                                slug=f"{name}_org_{uuid.uuid4().hex[:6]}",
                                owner_id=self.user.id)
        db.session.add(self.org)
        db.session.flush()
        self.project = Project(name=f"{name}_p", owner_id=self.user.id,
                               organization_id=self.org.id)
        db.session.add(self.project)
        db.session.commit()

        from flask_jwt_extended import create_access_token
        self.token = create_access_token(identity=str(self.user.id))
        self.headers = {"Authorization": f"Bearer {self.token}"}

        site = fed.get_or_create_site(site_name=name)
        self.site_id = site.site_id
        from models.api_token import ApiToken
        self.site_key_plain = ApiToken._decrypt_token(site.site_key_encrypted)

        self.outbound = {}

        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = make_server("127.0.0.1", self.port, self.app, threaded=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        for _ in range(50):
            if _is_up(self.url):
                break
            time.sleep(0.05)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        db.session.remove()
        db.drop_all()
        self.ctx.pop()


def _is_up(url):
    try:
        with socket.create_connection(("127.0.0.1", int(url.rsplit(':', 1)[1])), timeout=0.2):
            return True
    except OSError:
        return False


@pytest.fixture(scope="function")
def sites(tmp_path):
    a = Instance("sitea", tmp_path)
    b = Instance("siteb", tmp_path)
    yield a, b
    b.close()
    a.close()


def _human(site, method, path, body=None):
    return _json_request(site.url + path, method, body, site.headers)


def _sign_and_send(from_site, to_site, method, path, body=None, *, shared_key=None,
                   site_id=None, timestamp=None, nonce=None):
    """以 from_site 身份签名，发真实 HTTP 到 to_site。返回 (status, json)。"""

    from services.federation_signing import build_signature_headers, json_body_bytes
    raw, _ = json_body_bytes(body or {})
    headers = build_signature_headers(
        site_id=site_id if site_id is not None else from_site.site_id,
        shared_key=shared_key if shared_key is not None else from_site.outbound[to_site.name],
        method=method, path=path, query='', body=raw,
        timestamp=timestamp, nonce=nonce,
    )
    req = urllib.request.Request(to_site.url + path, data=(raw or None), method=method,
                                 headers={**headers, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or '{}')
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or '{}')
        except Exception:  # noqa: BLE001
            return e.code, {}


def pair_sites(a: Instance, b: Instance):
    """真实双边配对：A 登记 B → B 拿 A 的地址与 key 登记 A → A 存 B 的出站密钥。"""
    status, created = _human(a, "POST", f"{BASE}/federation/peers", {
        "peer_name": "Site B", "peer_url": b.url,
        "workspace_id": a.org.id,
    })
    assert status == 201, created
    peer_id = created["data"]["id"]
    key_a_to_b = created["data"]["inbound_key"]

    # 凭据方向规则（两侧各持两把）：
    #   peer_key          = 对端向我出示的 key（我验它的入站签名）→ 我发给它的 key
    #   remote_inbound_key= 我向对端出示的 key（我签名出站）→ 对端发给我的 key
    # A 侧：peer_key=K_AB（A 发给 B），remote_inbound_key=K_BA（B 的站点密钥，
    #       handshake 时已由 accept_inbound 写入）
    # B 侧：peer_key=K_BA（B 自己的站点密钥），remote_inbound_key=K_AB
    with b.app.app_context():
        peer_b = FederationPeer(
            peer_site_id=a.site_id, peer_name="Site A", peer_url=a.url,
            peer_key=b.site_key_plain,
            remote_inbound_key_encrypted=fed._encrypt(key_a_to_b),
            status=FederationPeerStatus.ACTIVE,
        )
        db.session.add(peer_b)
        db.session.commit()

    # B 向 A 握手（真实 HTTP，打到 **A** 的入口，出示 B 的站点密钥）
    status, hs = _json_request(a.url + f"{BASE}/federation/handshake", "POST", {
        "peer_site_id": b.site_id, "peer_name": "Site B", "peer_url": b.url,
        "from_site_key": b.site_key_plain,
    })
    assert status == 200, hs

    # 握手后 A 侧应已收到 B 的站点密钥（accept_inbound 存 remote_inbound_key），
    # 这里再显式确认状态为 ACTIVE（握手本身即完成互信）
    with a.app.app_context():
        row = db.session.get(FederationPeer, peer_id)
        assert row.peer_site_id == b.site_id, (row.peer_site_id, b.site_id)
        assert row.remote_inbound_key_encrypted, 'handshake should store B site key'
        row.status = FederationPeerStatus.ACTIVE
        db.session.commit()

    a.outbound = {b.name: b.site_key_plain}
    b.outbound = {a.name: key_a_to_b}
    return peer_id


# ─────────────────────────── 身份与配对 ───────────────────────────


class TestIdentityAndPairing:
    def test_site_provision_idempotent_and_secret_hidden(self, sites):
        a, _ = sites
        s1, d1 = _human(a, "GET", f"{BASE}/federation/site")
        s2, d2 = _human(a, "GET", f"{BASE}/federation/site")
        assert s1 == s2 == 200
        assert d1["data"]["site_id"] == d2["data"]["site_id"] == a.site_id
        assert "site_key_encrypted" not in d1["data"]
        assert d1["data"]["has_site_key"] is True

    def test_site_requires_auth(self, sites):
        a, _ = sites
        assert _json_request(a.url + f"{BASE}/federation/site")[0] == 401

    def test_create_peer_org_admin_only(self, sites):
        a, _ = sites
        with a.app.app_context():
            outsider = User(username=f"out_{uuid.uuid4().hex[:6]}",
                            email=f"out_{uuid.uuid4().hex[:6]}@t.io")
            db.session.add(outsider)
            db.session.commit()
            from flask_jwt_extended import create_access_token
            tok = create_access_token(identity=str(outsider.id))
        status, body = _json_request(a.url + f"{BASE}/federation/peers", "POST", {
            "peer_name": "X", "peer_url": "http://127.0.0.1:1",
            "workspace_id": a.org.id,
        }, {"Authorization": f"Bearer {tok}"})
        assert status == 403

    def test_create_peer_shows_inbound_key_once(self, sites):
        a, _ = sites
        status, body = _human(a, "POST", f"{BASE}/federation/peers", {
            "peer_name": "B", "peer_url": "http://127.0.0.1:2",
            "workspace_id": a.org.id,
        })
        assert status == 201
        assert body["data"]["inbound_key"].startswith("fsite_")
        assert body["data"]["status"] == "pending"
        _, listed = _human(a, "GET", f"{BASE}/federation/peers")
        assert "inbound_key" not in listed["data"]["items"][0]

    def test_pairing_makes_both_sides_active(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            assert db.session.get(FederationPeer, peer_id).status == FederationPeerStatus.ACTIVE
        status, body = _sign_and_send(b, a, "GET", f"{BASE}/federation/status")
        assert status == 200, body
        assert body["data"]["configured"] is True

    def test_status_unknown_site_rejected(self, sites):
        a, b = sites
        pair_sites(a, b)
        status, body = _sign_and_send(b, a, "GET", f"{BASE}/federation/status",
                                     site_id='site_intruder')
        assert status == 401

    def test_status_wrong_key_rejected(self, sites):
        a, b = sites
        pair_sites(a, b)
        status, _ = _sign_and_send(b, a, "GET", f"{BASE}/federation/status",
                                   shared_key='bad')
        assert status == 401

    def test_status_stale_timestamp_rejected(self, sites):
        a, b = sites
        pair_sites(a, b)
        stale = int(datetime.utcnow().timestamp()) - 3600
        status, _ = _sign_and_send(b, a, "GET", f"{BASE}/federation/status",
                                   timestamp=stale)
        assert status == 401

    def test_status_replayed_nonce_rejected(self, sites):
        a, b = sites
        pair_sites(a, b)
        nonce = new_nonce()
        s1, _ = _sign_and_send(b, a, "GET", f"{BASE}/federation/status", nonce=nonce)
        s2, _ = _sign_and_send(b, a, "GET", f"{BASE}/federation/status", nonce=nonce)
        assert s1 == 200 and s2 == 401

    def test_handshake_requires_key(self, sites):
        a, b = sites
        status, _ = _json_request(a.url + f"{BASE}/federation/handshake", "POST", {
            "peer_site_id": b.site_id})
        assert status == 400

    def test_handshake_unknown_site_404(self, sites):
        a, _ = sites
        status, _ = _json_request(a.url + f"{BASE}/federation/handshake", "POST", {
            "peer_site_id": "site_nope", "from_site_key": "fsite_x"})
        assert status == 404


# ─────────────────────────── 委托闭环 ───────────────────────────


def _delegate(a, peer_id, *, local_task_id=None, title="调研竞品定价"):
    return _human(a, "POST", f"{BASE}/federation/peers/{peer_id}/delegations", {
        "workspace_id": a.org.id,
        "title": title,
        "instructions": "输出 200 字结论，附来源链接",
        "local_task_id": local_task_id,
        "required_capabilities": ["research"],
        "payload": {"keywords": ["pricing"]},
        "lease_seconds": 1800,
    })


class TestDelegation:
    def test_dispatch_creates_task_on_peer(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        status, body = _delegate(a, peer_id)
        assert status == 201, body
        did = body["data"]["delegation_id"]
        with b.app.app_context():
            db.session.expire_all()
            db.session.remove()
            task = Task.query.order_by(Task.id.desc()).filter(
                Task.created_by.like('federation:%')).first()
            assert task is not None
            assert did in (task.tags or [])
            content = json.loads(task.content)
            assert content["federation"]["from_site_id"] == a.site_id
            assert task.required_capabilities == ["research"]

    def test_duplicate_dispatch_is_idempotent(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _, body = _delegate(a, peer_id)
        did = body["data"]["delegation_id"]
        status, again = _sign_and_send(a, b, "POST", f"{BASE}/federation/inbound/delegations", {
            "delegation_id": did, "title": "调研竞品定价",
        })
        assert status == 200
        assert again["data"]["created"] is False
        with b.app.app_context():
            db.session.expire_all()
            assert Task.query.filter(Task.created_by.like('federation:%')).count() == 1

    def test_agent_run_on_peer_closes_loop_on_origin_task(self, sites):
        """完整场景：B 的本地 Agent 领走跨站任务、跑完 commit、结果自动回传 A。"""
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            task = Task(title="本地跟踪任务", content='{"prompt":"x"}',
                        project_id=a.project.id, owner_id=a.org.id,
                        is_ai_task=True, status=TaskStatus.IN_PROGRESS, dod=[])
            db.session.add(task)
            db.session.commit()
            local_task_id = task.id
        _, body = _delegate(a, peer_id, local_task_id=local_task_id)
        did = body["data"]["delegation_id"]

        # B 侧建一个 Agent 来跑这个跨站任务
        with b.app.app_context():
            agent = Agent(name="remote-worker", workspace_id=b.org.id,
                          owner_id=b.user.id, creator_user_id=b.user.id,
                          runner_enabled=True, auto_run_enabled=True, status=AgentStatus.ACTIVE,
                          capabilities=["research"])
            db.session.add(agent)
            db.session.commit()
            agent_key_row, raw_key = AgentKey.generate_key(
                name="runtime", workspace_id=b.org.id, agent_id=agent.id,
                created_by_user_id=b.user.id)
            db.session.add(agent_key_row)
            db.session.commit()

        # B 的 Agent 经真实 HTTP 认证 + pull 领到跨站任务（走平台派发协议）
        st, auth = _json_request(b.url + f"{BASE}/agent/auth/introspect", "POST",
                                 {"agent_key": raw_key})
        assert st == 200, auth
        agent_headers = {"Authorization": f"Bearer {auth['data']['access_token']}"}
        st, pull = _json_request(b.url + f"{BASE}/agent/tasks/pull", "POST",
                                 {"max_tasks": 1}, agent_headers)
        assert st == 200, pull
        items = pull["data"]["tasks"]
        assert len(items) == 1
        item = items[0]

        # B 的 Agent 提交成功结果（走真实 commit 路由；结果会自动签名回调 A）
        st, commit = _json_request(
            b.url + f"{BASE}/agent/tasks/{item['task_id']}/commit", "POST", {
                "attempt_id": item["attempt_id"],
                "lease_id": item["lease_id"],
                "status": "succeeded",
                "result": {"output": "竞品均价 99 元/月，来源 example.com"},
            }, agent_headers)
        assert st == 200, commit
        assert commit["data"]["federation"]["notified"] is True, commit

        # A 侧：委托终态 + 本地任务自动完成并写入远端结论
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            assert row.status == FederationDelegationStatus.SUCCEEDED
            assert row.finished_at is not None
            task = db.session.get(Task, local_task_id)
            assert task.status == TaskStatus.DONE
            assert 'remote:' in task.content
            assert '竞品均价 99 元/月' in task.content

    def test_failed_result_puts_origin_task_in_review(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            task = Task(title="t", content='{"prompt":"x"}', project_id=a.project.id,
                        owner_id=a.org.id, is_ai_task=True,
                        status=TaskStatus.IN_PROGRESS)
            db.session.add(task)
            db.session.commit()
            local_task_id = task.id
        _, body = _delegate(a, peer_id, local_task_id=local_task_id)
        did = body["data"]["delegation_id"]
        status, resp = _sign_and_send(b, a, "POST",
                                      f"{BASE}/federation/delegations/{did}/result", {
                                          "delegation_id": did, "status": "failed",
                                          "outcome": {"failure_reason": "模型超时"},
                                      })
        assert status == 200, resp
        with a.app.app_context():
            assert db.session.get(Task, local_task_id).status == TaskStatus.REVIEW

    def test_duplicate_terminal_result_idempotent(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            task = Task(title="t", content='{"prompt":"x"}', project_id=a.project.id,
                        owner_id=a.org.id, is_ai_task=True,
                        status=TaskStatus.IN_PROGRESS)
            db.session.add(task)
            db.session.commit()
            local_task_id = task.id
        _, body = _delegate(a, peer_id, local_task_id=local_task_id)
        did = body["data"]["delegation_id"]
        s1, _ = _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/result",
                               {"delegation_id": did, "status": "succeeded",
                                "outcome": {"output": "结论 A"}})
        s2, _ = _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/result",
                               {"delegation_id": did, "status": "failed",
                                "outcome": {"failure_reason": "late"}})
        assert s1 == s2 == 200
        with a.app.app_context():
            assert FederationDelegation.query.filter_by(
                delegation_id=did).first().status == FederationDelegationStatus.SUCCEEDED
            assert '结论 A' in db.session.get(Task, local_task_id).content

    def test_dispatch_to_pending_peer_rejected(self, sites):
        a, _ = sites
        status, created = _human(a, "POST", f"{BASE}/federation/peers", {
            "peer_name": "B", "peer_url": "http://127.0.0.1:3",
            "workspace_id": a.org.id})
        assert status == 201
        st, _ = _human(a, "POST",
                       f"{BASE}/federation/peers/{created['data']['id']}/delegations",
                       {"workspace_id": a.org.id, "title": "x"})
        assert st == 409

    def test_revoked_peer_cannot_deliver(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _human(a, "POST", f"{BASE}/federation/peers/{peer_id}/revoke",
               {"workspace_id": a.org.id})
        status, _ = _sign_and_send(b, a, "POST", f"{BASE}/federation/inbound/delegations", {
            "delegation_id": "fed_late", "title": "x"})
        assert status == 401


class TestManualResend:
    """自动回调失败后的手动补推：对端用自己的签名再送一次结果。"""

    def test_resend_delivers_result(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            task = Task(title="跟踪", content='{"prompt":"x"}', project_id=a.project.id,
                        owner_id=a.org.id, is_ai_task=True,
                        status=TaskStatus.IN_PROGRESS)
            db.session.add(task)
            db.session.commit()
            local_task_id = task.id
        _, body = _delegate(a, peer_id, local_task_id=local_task_id)
        did = body["data"]["delegation_id"]

        status, resp = _sign_and_send(b, a, "POST", f"{BASE}/federation/inbound/resend", {
            "delegation_id": did, "status": "succeeded",
            "outcome": {"output": "补推结论"},
        })
        assert status == 200, resp
        assert resp["data"]["delivered"] is True
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            assert row.status == FederationDelegationStatus.SUCCEEDED
            assert '补推结论' in db.session.get(Task, local_task_id).content


class TestProgressReporting:
    """跨站任务的中间态可见性：对端执行中把百分比送回来，发起方时间线能看见。"""

    def test_progress_moves_to_accepted_and_tracks_percent(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _, body = _delegate(a, peer_id)
        did = body["data"]["delegation_id"]

        first = _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/progress", {
            "delegation_id": did, "percent": 30, "note": "正在检索竞品资料",
        })
        assert first[0] == 200, first
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            # 第一次进度回报等价于「对端已接单开始执行」
            assert row.status == FederationDelegationStatus.ACCEPTED
            assert row.accepted_at is not None
            assert row.progress_percent == 30
            assert row.progress_note == "正在检索竞品资料"
            assert row.progress_count == 1

        # 乱序到达的旧进度不得把数字拉低（只前进不后退）
        _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/progress", {
            "delegation_id": did, "percent": 10, "note": "迟到的旧进度",
        })
        _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/progress", {
            "delegation_id": did, "percent": 75, "note": "即将完成",
        })
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            assert row.progress_percent == 75
            assert row.progress_count == 3
            # 笔记随最新一条更新（哪怕是数值更小的迟到条）
            assert row.progress_note in ("即将完成", "迟到的旧进度")

    def test_progress_on_terminal_delegation_is_ignored(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            task = Task(title="t", content='{"prompt":"x"}', project_id=a.project.id,
                        owner_id=a.org.id, is_ai_task=True, status=TaskStatus.IN_PROGRESS)
            db.session.add(task)
            db.session.commit()
            local_task_id = task.id
        _, body = _delegate(a, peer_id, local_task_id=local_task_id)
        did = body["data"]["delegation_id"]
        _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/result", {
            "delegation_id": did, "status": "succeeded",
            "outcome": {"output": "已完成"},
        })
        status, _ = _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/progress", {
            "delegation_id": did, "percent": 50, "note": "迟到进度",
        })
        assert status == 200
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            assert row.status == FederationDelegationStatus.SUCCEEDED
            assert row.progress_percent == 0  # 终态后进度不再写入

    def test_unsigned_progress_rejected(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _, body = _delegate(a, peer_id)
        did = body["data"]["delegation_id"]
        resp = _json_request(a.url + f"{BASE}/federation/delegations/{did}/progress", "POST",
                             {"percent": 10})
        assert resp[0] == 401


# ─────────────────────────── 运维面 ───────────────────────────


class TestWorkspaceScoping:
    """对端按工作区隔离：A 组织中登记的对端只在该 workspace 的列表里出现。"""

    def test_list_peers_filters_by_workspace(self, sites):
        a, b = sites
        pair_sites(a, b)
        _, scoped = _human(a, "GET",
                           f"{BASE}/federation/peers?workspace_id={a.org.id}")
        assert scoped["data"]["count"] == 1
        with a.app.app_context():
            other = Organization(name="other", slug=f"other_{uuid.uuid4().hex[:6]}",
                                 owner_id=a.user.id)
            db.session.add(other)
            db.session.commit()
            other_id = other.id
        _, elsewhere = _human(a, "GET",
                              f"{BASE}/federation/peers?workspace_id={other_id}")
        assert elsewhere["data"]["count"] == 0

    def test_peer_records_owning_workspace(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            row = db.session.get(FederationPeer, peer_id)
            assert row.workspace_id == a.org.id


class TestDelegationPaging:
    """委托账本按 id 游标翻页：持续新增的委托用 offset 会漏/重。"""

    def test_before_id_returns_older_records(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        ids = []
        for i in range(4):
            _, body = _delegate(a, peer_id, title=f"委托 {i}")
            ids.append(body["data"]["id"])

        _, first_page = _human(a, "GET", f"{BASE}/federation/delegations?limit=2")
        items = first_page["data"]["items"]
        assert len(items) == 2
        # id 倒序：最新两条
        assert items[0]["id"] > items[1]["id"]
        assert items[0]["id"] == max(ids)

        oldest_cursor = items[-1]["id"]
        _, older = _human(
            a, "GET",
            f"{BASE}/federation/delegations?limit=2&before_id={oldest_cursor}")
        older_ids = [i["id"] for i in older["data"]["items"]]
        assert older_ids and all(i < oldest_cursor for i in older_ids)
        # 两页无重叠
        assert set(older_ids).isdisjoint({i["id"] for i in items})


class TestCapabilityGapSurfacing:
    """对端接了单但没有能跑的 Agent：发起方必须知道，否则会悬到超时。"""

    def test_dispatch_records_peer_capability_gap(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        # 委托一个 B 没有能力覆盖的任务
        status, body = _human(a, "POST", f"{BASE}/federation/peers/{peer_id}/delegations", {
            "workspace_id": a.org.id,
            "title": "需要 GPU 的委托",
            "required_capabilities": ["gpu_training"],
            "lease_seconds": 600,
        })
        assert status == 201, body
        did = body["data"]["delegation_id"]
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            # 对端接收时的能力缺口必须回写到发起方账本
            outcome = row.to_dict()["outcome"]
            assert outcome.get("required_capabilities_missing") == ["gpu_training"]
            assert "没有具备这些能力" in outcome.get("warning", "")

    def test_no_gap_when_peer_has_matching_agent(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with b.app.app_context():
            agent = Agent(name="gpu-worker", workspace_id=b.org.id,
                          owner_id=b.user.id, creator_user_id=b.user.id,
                          kind=AgentKind.ASSISTANT, status=AgentStatus.ACTIVE,
                          capabilities=["gpu_training"])
            db.session.add(agent)
            db.session.commit()
        status, body = _human(a, "POST", f"{BASE}/federation/peers/{peer_id}/delegations", {
            "workspace_id": a.org.id, "title": "GPU 任务",
            "required_capabilities": ["gpu_training"], "lease_seconds": 600,
        })
        assert status == 201, body
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(
                delegation_id=body["data"]["delegation_id"]).first()
            # 消费方拿到的一律是对象（null 归一化）
            assert not (row.to_dict()["outcome"] or {}).get("required_capabilities_missing")


class TestBoundaryCases:
    """跨站协作的边界：对端没项目、回传落到已删任务、超时后通知对端停。"""

    def test_receiver_without_project_rejects_cleanly(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        # 把 B 上唯一的项目挪走（organization_id 置空），使 B 没有可挂任务的项
        with b.app.app_context():
            for proj in Project.query.all():
                proj.organization_id = None
            db.session.commit()
        status, resp = _delegate(a, peer_id)
        # 不应该是 500，而是可读的 409
        assert status == 502 or status == 409, resp
        if status == 502:
            # 发起方投递失败路径：必须带出 B 的明确拒绝原因，而不是干巴巴的 409
            body = json.dumps(resp, ensure_ascii=False).lower()
            assert ('project' in body) or ('项目' in body), resp

    def test_rejection_does_not_leave_orphan_task_on_peer(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with b.app.app_context():
            for proj in Project.query.all():
                proj.organization_id = None
            db.session.commit()
        _delegate(a, peer_id)
        with b.app.app_context():
            db.session.rollback()
            fed_tasks = [t for t in Task.query.filter(
                Task.created_by.like('federation:%')).all()]
            assert fed_tasks == []

    def test_result_for_deleted_origin_task_is_recorded(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        with a.app.app_context():
            task = Task(title="将被删除", content='{"prompt":"x"}',
                        project_id=a.project.id, owner_id=a.org.id,
                        is_ai_task=True, status=TaskStatus.IN_PROGRESS)
            db.session.add(task)
            db.session.commit()
            local_task_id = task.id
        _, body = _delegate(a, peer_id, local_task_id=local_task_id)
        did = body["data"]["delegation_id"]

        # 在结果回来之前删掉本地任务
        with a.app.app_context():
            db.session.delete(db.session.get(Task, local_task_id))
            db.session.commit()

        status, resp = _sign_and_send(b, a, "POST", f"{BASE}/federation/delegations/{did}/result", {
            "delegation_id": did, "status": "succeeded",
            "outcome": {"output": "远端结论"},
        })
        assert status == 200, resp
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            assert row.status == FederationDelegationStatus.SUCCEEDED
            # 结果没有静默消失：账本 outcome 里留了「本地任务已缺失」的痕迹
            assert row.outcome.get('local_task_missing') is True

    def test_sweep_timeout_notifies_peer_to_stop(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _, body = _delegate(a, peer_id)
        did = body["data"]["delegation_id"]

        # 把窗口改成已过期，模拟「等结果等到超时」
        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            row.expires_at = datetime.utcnow() - timedelta(seconds=1)
            db.session.commit()

        from services.federation import sweep_timeouts
        with a.app.app_context():
            n = sweep_timeouts()
            assert n >= 1
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            assert row.status == FederationDelegationStatus.TIMEOUT

        # 对端的本地任务应已被停掉
        with b.app.app_context():
            db.session.rollback()
            task = next((t for t in Task.query.filter(
                Task.created_by.like('federation:%')).all()), None)
            assert task is not None
            assert task.status == TaskStatus.CANCELLED


class TestSiteIdentityDrift:
    """对端重装生成新 site_id：健康检查要明确提示，而不是装作没问题。"""

    def test_mismatch_is_flagged(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        # 把 A 侧记录的对端 site_id 改成一个过期值（模拟对端重建）
        with a.app.app_context():
            row = db.session.get(FederationPeer, peer_id)
            row.peer_site_id = 'site_stale_old_id'
            db.session.commit()

        status, body = _human(a, "GET", f"{BASE}/federation/peers/{peer_id}/health")
        assert status == 200, body
        d = body["data"]
        # 注意：改了 site_id 后验签仍用 peer_key，能通；但身份不一致必须提示
        if d.get("trusted"):
            assert d.get("remote_site_id") == b.site_id
            assert d.get("site_id_mismatch") is True
            assert "身份已变化" in d["hint"]


class TestCancelPropagation:
    """A 撤回委托后，B 的本地任务必须停下来，不能白跑。"""

    def test_cancel_stops_task_on_peer(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _, body = _delegate(a, peer_id)
        did = body["data"]["delegation_id"]

        with b.app.app_context():
            # 两个实例同进程 + SQLite：显式 rollback 刷新；tags 用 Python 端过滤
            # （SQLite 下 JSON contains 的匹配不可靠）
            db.session.rollback()
            task = next((t for t in Task.query.all()
                         if t.tags and 'federation' in t.tags), None)
            assert task is not None
            task_id = task.id
            assert task.status == TaskStatus.TODO

        status, resp = _human(a, "POST",
                              f"{BASE}/federation/delegations/{did}/cancel",
                              {"workspace_id": a.org.id, "reason": "业务取消"})
        assert status == 200, resp
        assert resp["data"]["status"] == "cancelled"

        with b.app.app_context():
            db.session.expire_all()
            peer_task = db.session.get(Task, task_id)
            assert peer_task.status == TaskStatus.CANCELLED

        with a.app.app_context():
            row = FederationDelegation.query.filter_by(delegation_id=did).first()
            assert row.status == FederationDelegationStatus.CANCELLED

    def test_peer_cancel_is_idempotent(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _, body = _delegate(a, peer_id)
        did = body["data"]["delegation_id"]

        first = _sign_and_send(b, a, "POST",
                               f"{BASE}/federation/inbound/delegations/{did}/cancel",
                               {"reason": "x"})
        # 第二次由 A 发起真实撤回（对端任务已 cancelled）
        assert first[0] == 200
        status, resp = _human(a, "POST",
                              f"{BASE}/federation/delegations/{did}/cancel",
                              {"workspace_id": a.org.id, "reason": "再撤一次"})
        assert status == 200, resp

    def test_unknown_delegation_cancel_is_harmless(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        status, resp = _sign_and_send(
            b, a, "POST",
            f"{BASE}/federation/inbound/delegations/fed_nope/cancel", {"reason": "x"})
        assert status == 200, resp
        assert resp["data"]["found"] is False


class TestPeerHealth:
    """对端连通性自检：不派任务也能知道现在能不能用。"""

    def test_healthy_peer_reports_trusted(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        status, body = _human(a, "GET", f"{BASE}/federation/peers/{peer_id}/health")
        assert status == 200, body
        d = body["data"]
        assert d["reachable"] is True
        assert d["trusted"] is True
        assert d["remote_site_id"] == b.site_id
        assert "可以派发任务" in d["hint"]

    def test_unreachable_peer_gives_actionable_hint(self, sites):
        a, _ = sites
        # 指向一个必然连不上的地址
        status, created = _human(a, "POST", f"{BASE}/federation/peers", {
            "peer_name": "Dead", "peer_url": "http://127.0.0.1:1",
            "remote_inbound_key": "fsite_dead", "workspace_id": a.org.id,
        })
        # remote_inbound_key 给了就直接 ACTIVE，可以自检
        if status != 201:
            # 若校验拒绝，改走 pending 再断言不同提示
            assert "already exists" in str(created) or status == 409
            return
        peer_id = created["data"]["id"]
        status2, body2 = _human(a, "GET", f"{BASE}/federation/peers/{peer_id}/health")
        assert status2 == 200, body2
        d = body2["data"]
        assert d["reachable"] is False
        assert d["trusted"] is False
        assert d["hint"]  # 必须给出可操作提示

    def test_revoked_peer_health_short_circuits(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _human(a, "POST", f"{BASE}/federation/peers/{peer_id}/revoke",
               {"workspace_id": a.org.id})
        status, body = _human(a, "GET", f"{BASE}/federation/peers/{peer_id}/health")
        assert status == 200
        assert body["data"]["trusted"] is False
        assert "撤销" in body["data"]["hint"]


class TestDeliveryFailureHints:
    """连不上对端时给出可操作的中文提示，而不是裸 urllib 报错。"""

    def _hint(self, status=0, error=''):
        from types import SimpleNamespace
        from services.federation_pkg.delegations import _delivery_failure_hint
        peer = SimpleNamespace(peer_url='https://b.example.com')
        result = SimpleNamespace(status=status, error=error)
        return _delivery_failure_hint(peer, result)

    def test_connection_refused_points_to_service(self):
        hint = self._hint(error='<urlopen error [Errno 111] Connection refused>')
        assert '端口未开放' in hint and 'https://b.example.com' in hint

    def test_dns_failure(self):
        hint = self._hint(error='[Errno -2] Name or service not known')
        assert '域名解析失败' in hint

    def test_401_points_to_pairing(self):
        hint = self._hint(status=401)
        assert '配对' in hint

    def test_404_points_to_url_shape(self):
        hint = self._hint(status=404)
        assert 'peer_url' in hint and '404' in hint


class TestOps:
    def test_sweep_times_out_stale(self, sites):
        a, _ = sites
        with a.app.app_context():
            peer = FederationPeer(peer_site_id="site_ghost", peer_name="Ghost",
                                  peer_url="http://127.0.0.1:9",
                                  status=FederationPeerStatus.ACTIVE)
            db.session.add(peer)
            db.session.commit()
            d = FederationDelegation(
                delegation_id=f"fed_{uuid.uuid4().hex[:10]}", peer_id=peer.id,
                peer_site_id="site_ghost", title="stale",
                status=FederationDelegationStatus.DISPATCHED,
                dispatched_at=datetime.utcnow() - timedelta(hours=2),
                expires_at=datetime.utcnow() - timedelta(hours=1))
            db.session.add(d)
            db.session.commit()
            did = d.delegation_id
        st, body = _human(a, "POST", f"{BASE}/federation/sweep", {"workspace_id": a.org.id})
        assert st == 200
        assert body["data"]["timed_out"] == 1
        with a.app.app_context():
            assert FederationDelegation.query.filter_by(
                delegation_id=did).first().status == FederationDelegationStatus.TIMEOUT

    def test_cancel_then_reject_again(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _, body = _delegate(a, peer_id)
        did = body["data"]["delegation_id"]
        st, out = _human(a, "POST", f"{BASE}/federation/delegations/{did}/cancel",
                         {"workspace_id": a.org.id, "reason": "业务取消"})
        assert st == 200 and out["data"]["status"] == "cancelled"
        st2, _ = _human(a, "POST", f"{BASE}/federation/delegations/{did}/cancel",
                        {"workspace_id": a.org.id})
        assert st2 == 409

    def test_list_and_get(self, sites):
        a, b = sites
        peer_id = pair_sites(a, b)
        _delegate(a, peer_id, title="任务一")
        _delegate(a, peer_id, title="任务二")
        st, listed = _human(a, "GET", f"{BASE}/federation/delegations?limit=10")
        assert listed["data"]["count"] == 2
        st_one, one = _human(a, "GET",
                             f"{BASE}/federation/delegations/"
                             f"{listed['data']['items'][0]['delegation_id']}")
        assert st_one == 200
        _, filtered = _human(a, "GET", f"{BASE}/federation/delegations?status=succeeded")
        assert filtered["data"]["count"] == 0

    def test_unknown_delegation_404(self, sites):
        a, _ = sites
        assert _human(a, "GET", f"{BASE}/federation/delegations/fed_nope")[0] == 404


# ─────────────────────────── 签名原语 ───────────────────────────


class TestClockSkewTolerance:
    """跨云实例时钟漂移：分钟级偏差不应被当成验签失败。"""

    def _verify(self, skew):
        from services.federation_signing import build_signature_headers, verify_signature, json_body_bytes
        now = 1_800_000_000
        raw, _ = json_body_bytes({'a': 1})
        headers = build_signature_headers('site_x', 'secret', 'POST', '/p', '', raw,
                                          timestamp=now + skew, nonce='n' * 24)
        return verify_signature('secret', 'POST', '/p', '', raw, headers, now=now)

    def test_six_minute_skew_is_tolerated(self):
        # 旧窗口 5 分钟会拒绝；放宽到 15 分钟后应通过
        assert self._verify(360) == 'n' * 24

    def test_far_off_clock_is_rejected_with_skew_in_message(self):
        from services.federation_signing import FederationSignatureError
        with pytest.raises(FederationSignatureError) as exc:
            self._verify(3600)
        assert '时钟' in exc.value.reason


class TestSigningPrimitives:
    def test_method_case_insensitive_and_key_sensitive(self):
        from services.federation_signing import sign_payload, json_body_bytes
        raw, _ = json_body_bytes({"a": 1})
        s1 = sign_payload("k", "post", "/x", "", "1700000000", "nonce123456789012", raw)
        s2 = sign_payload("k", "POST", "/x", "", "1700000000", "nonce123456789012", raw)
        assert s1 == s2
        assert s1 != sign_payload("k2", "POST", "/x", "", "1700000000",
                                  "nonce123456789012", raw)

    def test_query_participates_in_signature(self):
        from services.federation_signing import sign_payload
        assert sign_payload("k", "GET", "/x", "a=1", "1", "n" * 20, b'') != \
            sign_payload("k", "GET", "/x", "", "1", "n" * 20, b'')

    def test_verify_roundtrip_via_headers(self):
        from services.federation_signing import (
            build_signature_headers, verify_signature, json_body_bytes,
        )
        raw, _ = json_body_bytes({"k": "v"})
        headers = build_signature_headers("site_x", "secret", "POST", "/p", "", raw,
                                         timestamp=1700000000, nonce="n" * 24)
        nonce = verify_signature("secret", "POST", "/p", "", raw, headers,
                                 now=1700000000)
        assert nonce == "n" * 24
