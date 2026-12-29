# MyAPI

MyAPI 是一个可自托管的 AI API 网关与团队用量管理系统，面向需要统一管理 API Key、成员/全站预算、模型路由与用量分析的小型团队。项目采用 Python 与 SQLite 实现，单进程运行、无前端构建步骤，可通过 Docker 或 Python 虚拟环境部署。

## 主要功能

- **可删除、可追溯**：成员、API Key、渠道、模型即使已有用量记录也可删除；历史日志、看板、筛选与导出仍保留，并以「名称（已删除）」标记已删除对象。删除模型时，仅绑定该模型的渠道与仅允许该模型的令牌会自动停用。
- **统一 API 接入**：提供 Anthropic 原生（`/v1/messages`）与 OpenAI 兼容（`/v1/chat/completions`、`/v1/models`）接口，按上游协议转发请求。
- **预算管理（5 小时 / 1 天 / 1 个月）**：独立的「预算管理」页可为每位成员分别设置 5 小时、1 天、1 个月预算，也可单独设置全站总预算（同样支持自由添加这三种周期规则）；请求前同时校验成员与全站规则并原子预占额度，任一超限即返回 429（成员超限 `member_budget_exhausted`、全站超限 `global_budget_exhausted`）；所有周期均只由请求闸门拦截，不自动停用令牌；支持按周期重置用量。
- **模型与渠道管理**：维护模型目录、渠道凭证、上游模型映射、优先级/权重与失败熔断；渠道卡片展示剩余额度（DeepSeek 账户余额、MiniMax 周剩余额度百分比，自定义/不可查显示暂无）；模型卡片显示近期性能（最近 20 次成功流式调用同批计算平均首字 TTFT 与解码吞吐 TPS；无可用流式样本时回退非流式吞吐）；支持 OpenAI/Anthropic 兼容上游与自定义计费表达式。
- **令牌管理**：创建、轮换、启停、IP 白名单、模型限制、过期时间与密钥查看审计。
- **数据总览**：按成员、渠道、模型查看消费、调用与 Tokens 趋势；支持今日、昨日、近 7/14/30 天、本月与自定义范围；单日按小时（0–23 时）展示；支持 CSV 导出。顶部「剩余额度」KPI 展示优先级最高/次高启用渠道的剩余额度（DeepSeek 余额、MiniMax 周剩余额度百分比，自定义/不可查显示暂无）；趋势图按 Top 7 + 其他聚合，图例显示「其他（N 人）」，点击可查看逐对象明细。
- **规则中心**：内置 MiniMax 渠道额度降级规则，支持声明式规则与沙箱 JavaScript 规则，提供调度、运行历史与手动执行。预算规则不在规则中心：成员/全站预算由「预算管理」与请求闸门独立执行，所有超限仅返回 429（v1.5.0 起已移除原每日预算封顶、每日订阅重置内置规则，旧自动停用令牌在升级时恢复）。
- **审计与安全**：管理员会话、bcrypt 密码、CSRF 防护、CSP、IP 限制、审计日志与错误脱敏。
- **系统设置与升级**：站点名称、默认预算、计费兜底、时区、熔断、并发与内存预算；支持在启用宿主机升级 worker 的环境内上传发布包升级并自动回滚。
- **数据总览时间维度与成员用量导出（v1.6.1）**：时间维度调整为今日 / 昨日 / 近 7 天 / 近 30 天 / 本月 / 上月 / 自定义（移除「近 14 天」，新增上一自然月「上月」）；「成员用量」右上角新增「导出」，可将当前时间范围内有调用记录的成员按消费金额从高到低导出为 Excel（.xlsx）或 PNG 图片
- **数据维护（v1.6.0）**：新增「数据维护」页（系统与帮助）：展示数据库/日志/升级备份占用与存储构成；可配置保留策略（日志默认保留 90 天、历史日志附加字段 7 天后压缩、规则运行记录 7 天、审计 365 天、每日 04:00 自动维护、清理后整理空间），一键「立即清理并优化」；后端按保留期清理日志、压缩不再读取的 `logs.other`、增量自动回收（首次 VACUUM 转换）并截断 WAL，维护期间新转发请求自动短暂等待；升级 worker 成功升级后自动轮转旧升级备份（保留最近 2 份与当前可回滚备份）。生产实测（2026-12-26，100,658 条日志、209.91 MB）：首次维护 27.6 秒，数据库 209.91 MB → 39.95 MB（释放 169.95 MB）；数据目录 4.4 GB → 约 1.1 GB，其中升级数据库备份 4.2 GB → 417 MB（保留 2 份，含当前可回滚备份）。
- **使用文档**：管理后台内置「系统与帮助 → 使用文档」，覆盖概念、配置、日常操作、升级、备份与排障。
- **清晰的侧栏分组**：用量与预算（数据总览、用量明细、预算管理）、成员与访问（成员管理、令牌管理）、模型与渠道（模型管理、渠道管理、规则中心）、系统与帮助（系统设置、数据维护、系统升级、使用文档）。

## 技术栈

- Python 3.8+、FastAPI、Uvicorn、SQLite（WAL）
- 原生 ES Modules 前端、Jinja2 模板，无前端构建依赖
- Docker / Docker Compose 部署

## 部署方式

### 方式一：Docker Compose（推荐）

前置条件：已安装 Docker 20.10+ 与 Docker Compose v2。

1. 克隆本项目并进入项目根目录：

   ```bash
   git clone https://github.com/YiZhiQvQ/MyAPI.git
   cd MyAPI
   ```

   也可直接下载仓库压缩包并解压。
2. 创建配置文件并生成随机密钥：

   ```bash
   cp .env.example .env
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

3. 编辑 `.env`：填写 `MYAPI_SECRET_KEY`（上一步生成的随机值）与 `MYAPI_ADMIN_PASSWORD`（首次启动创建管理员账号使用；也可留空，由系统生成随机密码并写入数据目录的 `initial_admin.txt`）。按实际访问方式设置 `MYAPI_COOKIE_SECURE=1`（HTTPS）与 `MYAPI_TRUST_PROXY`。
4. 启动服务（数据持久化在 Docker 命名卷 `myapi-data` 中，无需手动创建宿主机目录）：

   ```bash
   docker compose up -d --build
   ```

5. 浏览器访问 `http://localhost:3000`。Compose 使用 `network_mode: host`，应用直接监听宿主机 `3000` 端口（不经过 Docker 端口映射，`allow_ips` 等可按真实客户端 IP 判断）；启动前请确认宿主机 `3000` 端口空闲。
6. 使用 `MYAPI_ADMIN_USERNAME`（默认 `root`）与设置的密码登录管理后台。首次登录后，在「模型管理」「渠道管理」「成员管理」「令牌管理」中完成基础配置。

常用命令：

```bash
docker compose logs -f myapi     # 查看日志
docker compose restart myapi     # 重启
docker compose down              # 停止（数据保留在挂载的数据目录）
docker compose up -d --build     # 更新代码后重新构建并启动
```

### 方式二：Python 直接运行

前置条件：Python 3.8+。生产环境请使用 Python 3.10+ 或受支持的版本并配置虚拟环境。

```bash
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows PowerShell
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
cp .env.example .env
# 编辑 .env：设置 MYAPI_SECRET_KEY、MYAPI_ADMIN_PASSWORD 等
python run.py
```

示例 `.env` 已配置 `MYAPI_PORT=3000`，`python run.py` 读取 `.env` 后监听 `0.0.0.0:3000`；可通过 `.env` 的 `MYAPI_HOST`、`MYAPI_PORT` 或 `python run.py --host 127.0.0.1 --port 3000` 调整（未配置 `MYAPI_PORT` 时默认 `3001`）。

### 配置说明

所有配置通过环境变量或 `.env` 文件提供；`.env.example` 包含完整列表与注释。核心配置：

| 变量 | 说明 |
|---|---|
| `MYAPI_ENV` | `production`（默认）或 `development`；生产模式拒绝加载演示数据库 |
| `MYAPI_SECRET_KEY` | 会话与加密用随机密钥；生产必须使用独立强随机值，不要复用或提交到仓库 |
| `MYAPI_ADMIN_USERNAME` / `MYAPI_ADMIN_PASSWORD` | 空库首次启动时创建管理员的凭据 |
| `MYAPI_PORT` | 应用监听端口（`.env.example` 与 Compose 中为 `3000`，host 网络直接监听宿主机 3000；未配置时代码默认 3001） |
| `MYAPI_DATA_DIR` / `MYAPI_DB_PATH` / `MYAPI_BACKUP_DIR` | 数据目录、SQLite 数据库与备份目录 |
| `MYAPI_COOKIE_SECURE` / `MYAPI_TRUST_PROXY` | HTTPS 会话 Cookie 与可信反向代理设置 |
| `MYAPI_TIMEZONE_OFFSET` | 时区偏移（小时，默认 8） |
| `MYAPI_DEFAULT_DAILY_BUDGET` | 新成员默认每日预算（元，默认 50） |
| `MYAPI_MEMORY_BUDGET_MB` / `MYAPI_ADMIN_SQLITE_CACHE_KB` | 内存软预算与 SQLite 页缓存（按部署资源调整） |
| `MYAPI_MAX_CONCURRENT_GLOBAL` / `MYAPI_MAX_CONCURRENT_PER_TOKEN` / `MYAPI_CONCURRENCY_QUEUE_TIMEOUT_SEC` | 并发准入与排队设置 |

## 首次使用

1. 登录管理后台。
2. 在「模型管理」创建对外模型并配置计费，在「渠道管理」添加上游连接与模型映射。
3. 在「成员管理」创建成员并创建 API Key（新成员默认预算由默认方案决定）；在「预算管理」为成员设置 5 小时 / 1 天 / 1 个月预算，并按需设置全站总预算。
4. 在「规则中心」确认 MiniMax 渠道额度降级规则；在「系统设置」核对时区、新成员默认预算与计费兜底。
5. 成员使用 `sk-` API Key 调用 `/v1/messages`、`/v1/chat/completions` 或 `/v1/models`（Base URL 为部署地址）。

详细操作说明见管理后台「系统与帮助 → 使用文档」（内容源为 [docs/USER_GUIDE.md](docs/USER_GUIDE.md)）。

## 安全与运维建议

- 不要将 `.env`、数据库、备份、密钥或真实成员 API Key 提交到版本库或发送给他人。
- 生产部署请设置唯一的 `MYAPI_SECRET_KEY` 与强管理员密码；通过 HTTPS 提供服务并启用 `MYAPI_COOKIE_SECURE=1`；建议在可信反向代理后运行并正确配置 `MYAPI_TRUST_PROXY`。
- 定期备份数据库（`scripts/backup.py`）；升级前备份并验证回滚方案。
- 仅在低峰期进行镜像升级或重启；变更后检查 `/health`、`/api/health` 与管理后台。
- 如使用系统升级功能，请确保宿主机升级 worker 与部署目录权限正确，并在升级后使用真实浏览器验证前端页面与接口。

## 目录结构

```text
myapi/                  应用代码（FastAPI、模型/渠道/成员/令牌/规则/看板、静态资源与模板）
docs/USER_GUIDE.md      使用文档（同时作为应用内「使用文档」的内容源）
scripts/                运维脚本（数据库备份、管理员密码重置等）
run.py                  本地 / 直接运行入口
Dockerfile              容器镜像构建
docker-compose.yml      Docker Compose 部署配置
.env.example            配置模板
requirements.txt        运行依赖
```

## 开发与升级说明

- 版本号唯一来源为 `myapi/__init__.py` 的 `__version__`；页面标题、登录页、侧栏、使用文档与健康检查读取同一版本。
- 展示品牌取系统设置「站点名」（默认 `MyAPI`）；技术标识（`myapi` 包、`MYAPI_*` 环境变量、镜像名、发布包名等）保持稳定，不随展示品牌变化。
- 发布前请确保示例配置、文档与代码不包含任何真实凭据、内部域名、内网地址或个人部署信息。
