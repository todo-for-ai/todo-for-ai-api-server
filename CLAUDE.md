# CLAUDE.md — todo-for-ai-api-server（后端 API 服务）

## 本仓库说明

- **角色**：Todo for AI 后端 API（独立仓库 `todo-for-ai/todo-for-ai-api-server`，默认分支 `main`；在父仓库 `todo-for-ai` 中以子模块挂载）。
- **技术栈**：Python（Flask 3 + Flask-SQLAlchemy + Flask-Migrate + Flask-JWT-Extended）、MySQL（PyMySQL）、Redis、gunicorn/gevent。API 前缀 `/todo-for-ai/api/v1`，默认端口 `50110`。
- **目录**：`api/`（路由蓝图）、`core/`、`models/`、`services/`、`migrations/`、`agent_system/`、`tests/unit/` 与 `tests/integration/`、`vendor/`（内置 `personal_agent-0.3.0`、`agent_clients-0.3.0` wheel）。
- **常用命令**：
  - 安装依赖：`python -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt`（仓库已有 `.venv`，pm2 脚本使用 `.venv/bin/gunicorn`）
  - 开发启动：`.venv/bin/python app.py`（端口 `50110`）
  - 测试：`.venv/bin/pytest`（`pytest.ini`：`tests/`，带覆盖率，`fail-under=20`；可用 `tests/unit`、`tests/integration` 或 `-m` 标记筛选）
  - 数据库迁移：`migrations/` 下为手写迁移脚本（如 `python migrations/create_database.py`）；新增迁移先读现有 `migrations/*.py` 风格。
- **与其它仓库的关系**：
  - `vendor/personal_agent-*.whl` 来自 `todo-for-ai/personal-agent-backend`；`vendor/agent_clients-*.whl` 来自 `todo-for-ai/agent-clients`。更新 wheel 时先在上游仓库提交并构建，再更新本仓库 `vendor/`。
  - 前端（`todo-for-ai-webpage`）通过 `/todo-for-ai/api/v1` 访问本服务。
  - `agent-runtime` 通过 `AGENT_KEY` 等鉴权访问；`todo-for-ai-mcp` 通过 API token 调用本服务 REST 端点（MCP 唯一入口在 `todo-for-ai-mcp`，本仓库不再提供 `/mcp` 网关）。
- **仓库专属约束**：
  - 历史测试产物（`htmlcov/`、`coverage.xml`、`logs/`、`instance/` 等）不要顺手提交；只 `git add` 本次改动文件。
  - 不提交 `.env`、`instance/` 内的数据库/密钥配置；不打印 token/密钥。
  - `archive/*` 为冻结历史分支；`dev` 与 `main` 分叉时按统一约定在 `dev` 上 `git merge origin/main` 解决（禁止强推）。

<!--
组织统一约定（todo-for-ai）：本文件中的「组织统一约定」一节在 todo-for-ai 组织下所有仓库的 CLAUDE.md 中保持完全一致。
如需修改流程约定，请同步更新组织内全部仓库的 CLAUDE.md（含独立仓库与子模块仓库）。
-->

## 组织统一约定（todo-for-ai，所有仓库一致）

> 本约定优先于 Claude 全局默认偏好；与全局「只基于主分支直接提交」偏好冲突处，以本文件的 **worktree → feat/fix → dev → main** 流程为准。

### 1. 分支与集成路径

本组织接下来会有**大量并发开发任务**，统一采用 **git worktree 隔离开发**，分支集成路径固定为：

```
feat/<topic> / fix/<topic>（worktree 内）
        │  merge（验证通过）
        ▼
       dev（集成分支）
        │  merge（发布/验收）
        ▼
      main（稳定分支）
```

#### 1.1 分支职责（禁止越级）

| 分支 | 职责 | 谁可以改 |
| --- | --- | --- |
| `main` | 稳定/发布分支，始终可构建、可部署 | **只接受来自 `dev` 的合并**；禁止直接向 `main` 提交功能改动（仓库级文档/配置的明确发布提交除外） |
| `dev` | 集成分支，所有已完成任务的汇合点 | 只接受功能分支的合并，以及 `main` 的同步 |
| `feat/<topic>`、`fix/<topic>`、`chore/<topic>` | 单个任务/需求的开发分支 | 只在对应 worktree 内提交 |

- 新任务**必须从最新的 `dev` 切出分支**，不要从 `main` 切，也不要在 `main` 上直接开发。
- 仓库尚无 `dev` 分支时，先从最新 `main` 创建并推送：`git switch -c dev main && git push -u origin dev`。
- `dev` 落后于 `main` 时先同步：`git switch dev && git merge --ff-only origin/main`；`dev` 与 `main` 分叉时在 `dev` 上 `git merge origin/main` 解决冲突后推送，**禁止强推**。
- 紧急修复同样走 `fix/<topic>` → `dev` → `main`，不走旁路。
- 历史遗留的 `archive/*`、`feature/*` 等旧分支视为冻结历史，不再往上面提交，也不要合并回 `main`（除非用户明确要求）。

### 2. Worktree 位置与创建

- **Worktree 一律放在仓库内部的 `.worktrees/<topic>` 目录**（`.worktrees/` 与 `.claude/worktrees/` 已在本组织各仓库 `.gitignore` 中忽略）。
- **禁止在仓库同级目录或仓库外创建 worktree/clone**（如 `../todo-for-ai-xxx`）；也不要在仓库外另 clone 一份副本。原因：同级目录会堆积大量同名前缀目录，无法辨认来源。
- 每个任务独占一个 worktree + 一个分支，命名保持一致：

```bash
# 1) 同步 dev（仓库尚无 dev 时先按 1.1 创建）
git fetch origin
git switch dev
git pull --ff-only origin dev

# 2) 创建任务 worktree（分支从 dev 切出）
git worktree add .worktrees/<topic> -b feat/<topic> dev

# 3) 进入 worktree 开发（所有编辑、构建、测试都在这里进行）
cd .worktrees/<topic>
```

- 如果使用 Claude Code 自带 worktree 功能，也只允许落在 `.worktrees/` 或 `.claude/worktrees/`，不得落到仓库外。

### 3. 开发与提交

- 主工作目录（仓库根）只用于同步 `main`/`dev`、做集成合并和最终发布；**功能代码不要直接在主目录里改**。
- 在 worktree 内完成实现、构建和测试，通过后再提交。
- 提交时**定向 `git add <具体文件>`**，禁止 `git add -A` / `git add .` / `git commit -a`，避免把无关文件、构建产物、临时文件卷进提交。
- 提交信息用中文简述改动（可用 `feat(scope):` / `fix(scope):` / `docs:` / `chore:` 前缀），结尾附 `Co-Authored-By: Claude Code <noreply@anthropic.com>`。
- 不要把 `.worktrees/`、`.env`、密钥、token、`server-url.txt`、构建产物（`dist/`、`build/`、`node_modules/`、`.venv/`、`target/` 等）、临时日志提交进仓库。
- 并行多会话时只改自己任务相关的文件；不执行 `git checkout -- .`、`git reset --hard`、`git clean -fd` 等会波及其他会话改动的命令。
- 共享 `.git` 目录由 git 自行加锁，不要手动修改 `.git/` 下的文件。

### 4. 子模块

- 新建 worktree 后子模块目录不会自动检出内容，需要时执行：
  `git submodule update --init --recursive <子模块路径>`。
- 子模块有改动时，**先在子模块仓库内按该仓库的 `CLAUDE.md` 约定完成提交并合并到其 `main`**，再在父仓库更新子模块指针（定向 `git add <子模块路径>`）。
- 不在父仓库里直接改子模块文件后只提交父仓；不提交子模块指针倒退。

### 5. 合并流程

#### 5.1 功能分支 → `dev`

1. 在 worktree 内完成开发并跑通相关测试/构建。
2. 提交并推送任务分支：`git push -u origin feat/<topic>`。
3. 同步 `dev` 后合并：

```bash
git fetch origin
git switch dev
git pull --ff-only origin dev
git merge --no-ff feat/<topic>      # 保留任务边界
git push origin dev
```

4. 与 `dev` 有冲突时，在任务 worktree 内 `git rebase origin/dev`（或合并 `origin/dev` 后解决）并重新验证；不要直接在有冲突的 `dev` 上手工改代码。
5. 合并后确认 `dev` 仍可构建/通过测试。

#### 5.2 `dev` → `main`

- 当 `dev` 上的一批改动经过验证、准备发布时，在主工作目录执行：

```bash
git switch main
git pull --ff-only origin main
git merge --no-ff dev              # 保留合并记录
# 可选：打标签 / 触发发布
git push origin main
```

- 合并后把 `main` 再同步回 `dev`，避免 `dev` 落后：

```bash
git switch dev
git merge --ff-only origin/main
git push origin dev
```

### 6. 清理

任务合并进 `dev` 后，在仓库根目录释放 worktree 和分支：

```bash
git worktree remove .worktrees/<topic>
git branch -d feat/<topic>
git push origin --delete feat/<topic>   # 如已推送远端分支
git worktree prune                       # 清理残留元数据
```

- 任务未合并前不要删除 worktree；需要中断时保留 worktree 和分支，便于恢复。
- 定期用 `git worktree list` 检查是否有孤儿 worktree，发现后及时清理。

### 7. 并发注意事项

- 一个任务 = 一个 worktree + 一个分支，不同任务不要共用同一个 worktree。
- 多个任务同时跑服务时要**错开端口**（前端 dev server、后端 API、数据库容器等），避免端口冲突。
- 注意共享资源：本机数据库、Redis、`node_modules`、构建缓存等在不同 worktree 间可能互相影响；测试尽量使用独立库/独立端口，或在测试前确认环境。
- 任何合并操作前先 `git fetch origin`，避免基于过期的远端状态操作。

### 8. 安全红线

- 禁止 `0.0.0.0` / 公网监听、ngrok、cloudflared、临时 demo server、随手开端口；本地预览/调试只绑 `127.0.0.1`，用完即关。
- 禁止把临时预览/调试地址写进 `server-url.txt` 或任何长期配置。
- 禁止把私钥、口令、token、密钥片段打印到终端/日志/聊天/截图；脚本只输出长度、指纹、是否已设置。
- 禁止把凭据发往外部服务或公开位置；未经用户明确同意，不得修改生产环境、开放端口、发布内容、开隧道。
- 前端页面/文档零外部 CDN 请求（Google Fonts、unpkg、jsdelivr、cdnjs 等禁止引用），只用本地与系统资源。
- `server-url.txt`（如仓库使用）：只收录首页型入口（前端页面、管理后台、可视化控制台、接口文档主页等），不收录纯后端 API base URL；同时加入 `.gitignore`。

### 9. 交付与验证

- 改动必须跑通本仓库对应验证（构建 / 单测 / 冒烟 / 类型检查 / lint）再合并，未验证不进 `dev`/`main`。
- 交付后汇报只讲结果：结论/产出在哪、关键决策及理由、验证证据、遗留风险。
- 面向用户的回复一律使用简体中文（代码、命令、标识符、报错原文保持原样）。

### 10. 禁止事项清单

- ❌ 在仓库同级目录或仓库外新建 worktree/clone 目录。
- ❌ 在 `main` 上直接提交功能代码（只允许 `dev` → `main` 的合并，以及仓库级文档/配置的明确发布提交）。
- ❌ 从 `main` 直接切功能分支后合并回 `main`（必须经过 `dev`）。
- ❌ 使用 `git add -A` / `git add .` / `git commit -a`。
- ❌ 把未通过验证的分支合并进 `dev` 或 `main`。
- ❌ 提交 `.env`、密钥/token、构建产物、临时日志。
