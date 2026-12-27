# Personal Agent（个人代理）—— 宿主侧接入说明

本仓里的个人代理**不含业务实现**：实现与接口契约都在独立仓库
`todo-for-ai/personal-agent-backend`（原仓库名 `personal-agent`；包名 `personal_agent`）。
本仓只做五件事：

| 文件 | 职责 |
|---|---|
| `models/personal_agent.py` + 2 个迁移 | 表结构（宿主 ORM 契约） |
| `api/personal_agent_host.py` | 绑定 ORM/记忆、认证上下文、SSE/审计 hooks、错误形状 |
| `api/agents/personal.py` | 用户视角路由（`/agents/personal/*`） |
| `api/agent_personal_runtime.py` | 运行时视角路由（`/agent/personal/*`） |
| `services/personal_agent*.py` | 旧 `pa.*` 调用面的兼容薄壳（只转发） |

## 换实现

```python
# 当前：平台默认实现（直连本仓 ORM，零迁移）
from api.personal_agent_host import get_service
service = get_service()

# 将来：独立部署的个人代理服务
from personal_agent import get_service as get_pa_service
service = get_pa_service('remote', base_url='https://pa.example.com', token=...)
```

换成 remote 实现时：宿主只需把令牌带过去（`context_header` / `auth_header`），
不再需要这里的表；路由层调用的是同一组 `PersonalAgentService` 方法。

## 契约与文档

- 接口契约：`personal-agent-backend` 仓库 `docs/CONTRACT.md`
- 宿主 ORM 需要提供什么：`docs/ORM.md`
- 迁移与报文兼容：`docs/COMPAT.md`
- 平台现状与取舍：根仓 `docs/PERSONAL_AGENT.md`

## 本地联调

```bash
pip install -e /path/to/personal-agent-backend          # 或用 PYTHONPATH 指向其 src
python3 -m pytest tests/unit/api/test_personal_agent_api.py \
                 tests/unit/api/test_agent_personal_runtime_api.py -q
```

# 对话能力（v0.2，2026-12-18）

v0.1 的个人代理只有「协作骨架」（画像/记忆/私信/委托）。v0.2 让它成为
**能对话、能动手**的助手。契约在 `personal-agent-backend`（包 `personal_agent`）
的 `contracts_chat.py`，
领域逻辑在 `platform/chat_service.py`；本仓库只做三件宿主适配。

## 端点

前缀 `/todo-for-ai/api/v1`（`agents_bp` 与运行时蓝图）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/agents/personal/chat/status` | 模型是否就绪；**绝不返回密钥** |
| GET/POST | `/agents/personal/conversations` | 会话列表 / 新建 |
| DELETE | `/agents/personal/conversations/<id>` | 删除会话（连带消息） |
| GET | `/agents/personal/conversations/<id>/messages` | 消息（`after_id` 增量） |
| POST | `/agents/personal/chat` | 发言（先落库 → 调模型 → 回包） |
| POST | `/agents/personal/chat/digest` | 手动要一份收件箱摘要（同日去重；响应带推送设置） |
| GET | `/agents/personal/push` | 主动推送是否生效（设置 + 线程状态 + 上次推送时间） |
| POST | `/agent/personal/chat` | agent 会话发言（工具关闭，避免递归动手） |

## 模型配置（两级）

1. **系统设置 `llm_config`（生产推荐）**：管理员在系统设置里配 OpenAI 兼容
   端点；对话与平台其它 AI 功能走 `services.ai.llm_service` 的同一套
   限流/工作区 token 预算/审计，**不会绕开预算**。
2. **环境变量兜底（本地/演示）**：DB 没有 `llm_config` 时用
   `PERSONAL_AGENT_LLM_BASE_URL`（**必须带 `/v1`**）、`PERSONAL_AGENT_LLM_API_KEY`、
   `PERSONAL_AGENT_LLM_MODEL`（可选 `_TEMPERATURE` / `_MAX_TOKENS`）。
   两者都没有时退回回显桩：服务可用，但只会复述。

`llm_service.call` 新增 `tools` / `tool_choice` 透传，并在成功回包里带出
`tool_calls`；不传 `tools` 的既有调用请求形状完全不变。

## 工具（宿主注入）

| 工具 | 行为 | 权限校验 |
|---|---|---|
| `create_task` | 建任务 | 项目可访问（owner/成员）；默认项目来自 profile |
| `update_task` | 改标题/正文/状态/优先级/截止 | 任务必须属于调用者 |
| `list_my_tasks` | 列本人任务（带状态/优先级/截止） | 仅本人 |
| `current_time` | 服务器日期 + 星期 | 无 |
| `inbox_summary` / `recall_memory` | 收件箱/记忆（只读） | 仅本人 |

工具循环最多 4 轮；每次调用的参数、结果、错误都写进助手消息的
`tool_calls`（前端可折叠展示，运维可回溯）。

## 主动推送（默认开启、按用户可配）

推送设置落在 `PersonalAgentProfile.settings`，用 `PUT /agents/personal`
（`settings` 字段，契约层本来就接受）改：

```json
{"settings": {"push": {"enabled": true, "interval_minutes": 30}}}
```

- 缺省即开启、间隔 30 分钟；`enabled=false` 关掉该用户的主动推送；
  `interval_minutes` 取值 1..1440，非法值请求直接 400（不落库）。
- 线程每 `PERSONAL_AGENT_DIGEST_TICK`（默认 60）秒扫一遍，到点的用户才跑
  digest；`GET /agents/personal/push` 看设置、线程状态与上次推送时间。
- 摘要没变就不推（同签名去重）；进程重启后按库里最近一次 digest 的时间
  接上节奏，不会一重启就补推一堆。
- `push.enabled=false` 只是「别主动打扰」：手动
  `POST /agents/personal/chat/digest`（响应带推送设置）仍然可用。
- 运维急停：`PERSONAL_AGENT_DIGEST_ENABLED=0`；`PERSONAL_AGENT_DIGEST_INTERVAL`
  （秒）作为用户没显式设间隔时的默认值，<=0 视为全局关闭（兼容旧部署口径）；
  `PERSONAL_AGENT_DIGEST_LIMIT` 限制单轮处理人数（默认 50）。
- 线程只接单进程部署（本仓库默认）；多 worker 时线程在各进程各起一份，但
  digest 签名去重保证同摘要只落一次，仍是「不重复打扰」。

## 数据表

`personal_agent_conversations`、`personal_agent_chat_messages`（迁移
`20261218_000042_add_personal_agent_chat.py`；启动时 `create_all` 也会建）。

## 部署注意

独立包源码仓库是 `todo-for-ai/personal-agent-backend`（原 `personal-agent`），
`requirements.txt` 仍用**仓库内 vendored wheel**
（`vendor/personal_agent-0.3.2-py3-none-any.whl`，分发包名未变）；两个
Dockerfile 都会把 `vendor/` 复制到 `/app/vendor`。升级流程：在
`personal-agent-backend` 打 tag → `pip wheel --no-deps -w vendor` → 提交新 wheel 并同步 requirements。
0.3.1 起：系统提示改为「护栏 + 用户自述 + 人格预设追加段」，`settings.skills`
控制工具面（关掉的工具不出现在 `specs()`，手工调用返回 `details.code=TOOL_DISABLED`）。
0.3.2 起：`skills.memory=off` 同时停掉三件事——提示不再注入「关于对话者的记忆」、
宿主不再挂对话沉淀抽取器（`_memory_extractor` 返回 None）、`recall_memory` 工具不暴露；
`skills.inbox=off` 时 `inbox_summary` 同理。【工具】提示行只列开启的技能，全关时明说
「本轮没有开启任何工具技能，不要编造」。

## 验证

```bash
# 宿主：46 条（用户 24 + 运行时 12 + 对话 10）
python3 -m pytest tests/unit/api/test_personal_agent_api.py \
                 tests/unit/api/test_agent_personal_runtime_api.py \
                 tests/unit/api/test_personal_agent_chat_api.py -q --no-cov
# 主动推送（开关/间隔/调度/去重）：23 条
python3 -m pytest tests/unit/api/test_personal_agent_digest.py -q --no-cov
# 记忆人工编辑（PATCH /agents/personal/memories/:id）：16 条
python3 -m pytest tests/unit/api/test_personal_agent_memory_edit.py -q --no-cov
# 独立包：71 条（含契约层 edit_memory 探针）
cd ../personal-agent-backend && PYTHONPATH=src python3 -m pytest -q
```

## 个人记忆编辑（纠正回路）

`PATCH /todo-for-ai/api/v1/agents/personal/memories/<id>` 改一条记忆：

```json
{"title": "周报偏好", "content": "先给结论，再给风险，最后给下一步", "kind": "preference", "confidence": 90}
```

- 只改传进来的字段，没传的保持原样；四个字段都不传 → 400（不写库）。
- 成功后该条 `human_edited=true`，去重键按新内容重算（之后用相同内容
  再 `POST` 会命中这一条，而不是新建/撞旧键）。
- 标题/正文不能改成空串（要删就用 `DELETE` 遗忘）；`confidence` 必须是
  0..100 的整数；未知字段（含 `human_edited`）一律 400，不能由客户端伪造标记。
- 记忆不存在 / 不属于本人 / 已遗忘 → 404（不泄漏存在性）。
- 网页端记忆卡片支持就地编辑；CLI 用 `nova memory --edit <id>`。
