# 站点联邦：跨机器 / 跨云 / 跨组织的 Agent 任务协作

状态：已实现（2026-12-12 起）
范围：api-server `models/federation.py` + `services/federation*.py` + `api/federation.py`
关联：`docs/ENGINE_RUNTIME_MODEL.md`（执行环境 × 引擎）、`docs/CLOUD_AGENT_RUNTIME_DESIGN.md`

---

## 1. 要解决的产品场景

一个组织的 Agent 平台不会只跑在一台机器上：

- A 机房一个平台实例、B 云一个实例、某位工程师笔记本上又一个实例；
- 或者公司与合作方各有平台，需要互相「把这件事交给你那边的 Agent 跑」。

已有的**执行节点（ExecutionNode）**只解决「同一个平台内，任务派给哪台机器」。
它跨不过实例边界——对端有自己的数据库、账号、任务表。**站点联邦**把
「实例 → 实例」的协作变成显式配对与委托，而不是让 Agent 去猜。

```
   A 站点（发起方）                                   B 站点（对端）
┌────────────────────┐  签名委托  ┌───────────────────────────────┐
│ 本地任务 (tracking) │ ─────────► │ POST /federation/inbound/     │
│ FederationDelegation│            │      delegations              │
│   bundled task snap │            │  → 本地 Task(status=todo,     │
└────────────────────┘            │    tags=[federation, did,      │
        ▲                          │          fed:<siteA>])        │
        │                          │                               │
        │ 结果回调（签名）           │  B 的 Agent 经 pull 领任务     │
┌───────┴────────────┐   ◄───────  │  → commit → notify_origin     │
│ POST /federation/  │            └───────────────────────────────┘
│  delegations/<id>/ │
│      result        │
└────────────────────┘
```

## 2. 三层数据模型

| 表 | 作用 |
|---|---|
| `federation_sites` | 本实例身份（单例行）：`site_id` + 加密主密钥 + 对外可访问 `site_url` |
| `federation_peers` | 已配对对端：`peer_key`（我发给它，验它入站签名）+ `remote_inbound_key_encrypted`（它给我，我出站签名用） |
| `federation_delegations` | 跨站委托账本：任务快照、状态机、结果载荷、领取窗口 |
| `federation_signature_nonces` | 验签防重放：`(peer_site_id, nonce)` 唯一 |

## 3. 配对（双向、两把密钥）

```
A: POST /federation/peers {peer_name, peer_url}  → 201 {inbound_key: K_AB, status: pending}
B: POST /federation/handshake {peer_site_id=B, from_site_key=B的站点密钥}
   → 200 {inbound_key: K_AB, my_site_id: A}       // 注意：A 把 B 的密钥存为出站凭据
```

- **A 侧** `peer_key = K_AB`（B 向我出示），`remote_inbound_key = B 的站点密钥`（我向 B 出示）；
- **B 侧** 需要一条 `FederationPeer(peer_site_id=A)`：
  `peer_key = B 的站点密钥`，`remote_inbound_key = K_AB`；
- 两侧都 ACTIVE 后即可双向调用（A 派活、B 回传结果）。

`inbound_key` 只在 `POST /federation/peers` 创建时回显一次，列表/详情一律不返回明文。

## 4. 签名协议（`services/federation_signing.py`）

```
canonical = METHOD\nPATH\nQUERY\nTIMESTAMP\nNONCE\nsha256(body)
X-Federation-Site      发送方 site_id
X-Federation-Timestamp unix 秒（±5 分钟窗口）
X-Federation-Nonce     随机 nonce（≥16 字符，落库防重放）
X-Federation-Signature hmac_sha256(shared_key, canonical).hexdigest()
```

为什么不用 JWT/mTLS：对端可能是一台家用笔记本上的小实例，**共享密钥 + 每次请求签名**
部署成本最低且足够安全——密钥从不随请求传输，签名覆盖方法/路径/查询/时间戳/**原样字节**的
body 摘要，任何一位被改动都会验签失败。查询串以 **wire 形态**（`request.query_string`
原始字节）参与签名，避免 urlencode 的 `+`/`%20` 编码差异破坏签名。

## 5. 委托生命周期

```
dispatched ──► accepted ──► succeeded / failed / rejected
     │             │
     └─────────────┴──► timeout（sweep 判逾期）
任意非终态 ──► cancelled（人工撤回）
```

- 发起方 `POST /federation/peers/<id>/delegations`：
  先落本地账本，再签名投递到对端；可选 `local_task_id` 绑定本地任务（结果回填目标）。
- 对端 `POST /federation/inbound/delegations`（签名鉴权）：
  身份以**签名站点**为准（不信请求体里自报的 `from_site_id`），本地建任务：
  `tags=['federation', <delegation_id>, 'fed:<from_site_id>']`。
- 对端 Agent 正常 `pull → commit` 跑完，commit 尾部调用
  `federation.notify_origin_after_commit` → 签名 POST 结果回发起方。
- 发起方 `POST /federation/delegations/<id>/result`（签名鉴权）：
  `succeeded` → 本地任务 DONE + 把远端产出以「remote:<site>」分节追加进任务文档；
  `failed` → 本地任务进 REVIEW。重复终态回报幂等（不会二次回填）。
- 超时：`POST /federation/sweep` 或全局编排调度器每周期 `sweep_timeouts`，
  超时后**同样签名通知对端停止**（否则发起方已判超时，对端还在白跑）。
- 对端没有可用项目时返回 409 并说明原因，发起方会在失败提示里原样带出。
- 接收委托时对端会回报 `required_capabilities_missing`；发起方把它写进账本
  `outcome.required_capabilities_missing` 并附一条 `warning`，前端在委托行显示
  「对端缺能力: …」——否则委托会一直悬到超时，用户不知道对端没有能跑的 Agent。
- `outcome` 在 `to_dict()` 里统一把 null 归一化为 `{}`，消费方永远拿到对象。
- 补推：自动回调因网络短暂不可达失败时，对端可经 `POST /federation/inbound/resend`
  （同样签名鉴权）再送一次结果，语义与自动回传一致。

## 6. 与执行节点（placement）的关系

两个层面互补：

| 层 | 范围 | 决定什么 |
|---|---|---|
| ExecutionNode + placement | 同一实例内 | 任务派给哪台机器（region/labels/node_key） |
| FederationDelegation | 跨实例 | 任务交给哪个站点，由对端自己的节点/Agent 去跑 |

pull 派发现在真正应用了 `placement`（此前只有 `placement_fit` 预览、派发路径未接线）：
不满足硬约束的候选被跳过，并在 pull 响应里返回 `placement_gate`
（`reasons` 分布 + `agent_node`），让「明明有 TODO 却没派到」可解释。

## 7. 测试与验证

- `tests/unit/api/test_federation_e2e.py`：**两个真实 HTTP 服务实例**（独立 SQLite 文件库，
  真实 socket/urllib/werkzeug/HMAC），25 例覆盖配对、签名正反例、委托投递、
  **B 的 Agent 经真实 pull/commit 跑完任务后结果自动回填 A 本地任务**、失败回填、
  幂等、超时、撤销。
- `tests/unit/api/test_execution_nodes_placement.py`：节点注册/心跳/列表/编辑 +
  placement 在真实 pull 中的过滤与 `placement_gate` 可观测性，19 例。
- 迁移 `migrations/add_site_federation.py`（SQLite/MySQL 幂等建表 + 降级），
  已在 SQLite 实机验证建表/二次执行/降级。
- 服务实现按域拆在 `services/federation_pkg/`（`_common`/`site`/`transport`/`delegations`/`receiver`），
  `services/federation.py` 只做门面 re-export（旧 import 面不变）。

## 8. 已知边界

- 出站调用用 stdlib `urllib`（不引额外依赖），超时 8s，暂不支持重试退避（`retry` 端点手动重投）。
- 签名时间窗 15 分钟（跨云时钟漂移容差），超窗报错会给出本机与对方相差的秒数；重放防护由 nonce 唯一性兜底。
- 对端重装会导致 `site_id` 变化：`/federation/peers/<id>/health` 会返回 `site_id_mismatch` 与提示，不会静默用旧身份。
- 当前为**单向派活**模型（发起方→对端）；双向对等需两侧各建 peer（已在实现中支持）。
- 对端接收委托时归属工作区取 `FEDERATION_DEFAULT_WORKSPACE_ID` 或第一个组织，
  未做按对端的 workspace 映射。
- 对端任务的 `required_capabilities` 缺口只回报 `required_capabilities_missing`
  供发起方参考，暂不据此自动拒绝（对端可能后续才接上 Agent）。
