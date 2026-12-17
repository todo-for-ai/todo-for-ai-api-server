# Personal Agent（个人代理）—— 宿主侧接入说明

本仓里的个人代理**不含业务实现**：实现与接口契约都在独立仓库
`todo-for-ai/personal-agent`（包名 `personal_agent`）。本仓只做五件事：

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

- 接口契约：`personal-agent` 仓库 `docs/CONTRACT.md`
- 宿主 ORM 需要提供什么：`docs/ORM.md`
- 迁移与报文兼容：`docs/COMPAT.md`
- 平台现状与取舍：根仓 `docs/PERSONAL_AGENT.md`

## 本地联调

```bash
pip install -e /path/to/personal-agent          # 或用 PYTHONPATH 指向其 src
python3 -m pytest tests/unit/api/test_personal_agent_api.py \
                 tests/unit/api/test_agent_personal_runtime_api.py -q
```
