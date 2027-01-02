# Sextans 部署与运维手册

本目录包含首版 Docker Compose 离线交付与运维所需的全部配置与脚本：

| 路径 | 说明 |
| --- | --- |
| `compose/nginx/nginx.conf` | nginx 统一入口：`/` → 前端静态资源，`/api/` → 控制面（SSE 关闭缓冲、长读超时），`/healthz` `/readyz` → 控制面 |
| `compose/initdb/` | PostgreSQL 初始化：角色、共享 `sextans` 库 schema 与各 MCP 独立数据库/角色/最小权限 |
| `compose/entrypoint-*.sh` | 各服务容器启动脚本（迁移、种子数据） |
| `postgres/Dockerfile` | 基于 `pgvector/pgvector:pg16` 加装 pgBackRest |
| `backup/` | pgBackRest 配置、备份/恢复脚本与恢复演练文档 |
| `upgrade/` | 升级/回滚/冒烟验证脚本 |
| `offline/` | 离线交付包打包/安装脚本、版本清单与健康检查工具 |
| `monitoring/` | 可选 Prometheus + Grafana profile 配置与预置 dashboard |

## 服务与端口

| 服务 | 内部端口 | 暴露 | 说明 |
| --- | --- | --- | --- |
| `web` | 80 | `127.0.0.1:8080` | nginx 统一入口（工作台前端 + `/api` 反代） |
| `admin` | 80 | `127.0.0.1:8081` | 管理端 nginx 入口（管理端前端 + `/api/admin` 反代） |
| `control-plane` | 8000 | `127.0.0.1:8000` | Django 控制面（REST + SSE） |
| `control-plane-celery-worker` | 无 | 内部 | Celery worker（审计留存清理、Outbox 补发） |
| `agent-runtime` | 8001 | 内部 | FastAPI + LangGraph |
| `compound-library` | 8002 | 内部 | 化合物库 MCP |
| `molecule-properties` | 8003 | 内部 | 物性数据库 MCP（无状态） |
| `knowledge` | 8004 | 内部 | 知识库 MCP |
| `formulation-rules` | 8005 | 内部 | 配方规则库 MCP |
| `experiment-templates` | 8006 | 内部 | 实验模板库 MCP |
| `numerics` | 8014 | 内部 | 数值计算 MCP（`mcp:numerics` JWT，仅 `edge` 与 `solver-net`） |
| `planning` | 8015 | 内部 | 实验规划 MCP（`mcp:planning` JWT，仅 `edge`） |
| `solver-worker` | 8016 | 仅容器内（`solver-net`） | 数值求解 worker 池副本（复用 `sextans-numerics` 镜像，仅 `/healthz`，无 JWT/DB/宿主端口） |
| `knowledge-ingest` | 8010 | 内部 | 知识库入库 worker（单副本） |
| `control-plane-consumer` | 8012 | 内部 | 事件落库 worker |
| `postgres` | 5432 | `127.0.0.1:5432` | PostgreSQL 16 + pgvector + pgBackRest |
| `redis` | 6379 | `127.0.0.1:6379` | Redis 7（AOF） |
| `minio` | 9000 / 9001 | `127.0.0.1:9000/9001` | MinIO（artifacts / corpus bucket，启用版本化） |
| `prometheus` | 9090 | `127.0.0.1:9090` | 可选 `monitoring` profile |
| `grafana` | 3000 | `127.0.0.1:3000` | 可选 `monitoring` profile |

启动顺序由 `depends_on: condition: service_healthy` 保证：基础设施（PostgreSQL、Redis、MinIO 含 bucket 初始化）先行，随后 MCP 服务、agent-runtime、control-plane、worker、web 与 admin。全部常驻服务均配置 healthcheck，并统一使用 Docker `json-file` 日志驱动（单文件 50MB、保留 5 个）。

## HTTPS 与反向代理

内置 `web`（nginx）已为 `/api/` 请求设置 `X-Forwarded-Proto $scheme`，但控制面默认不信任该请求头（避免客户端伪造）。当在 nginx 前终止 TLS 或由受信反向代理转发 HTTPS 时，在 `.env` 中启用：

```dotenv
SECURE_PROXY_SSL_HEADER=X-Forwarded-Proto:https
SESSION_COOKIE_SECURE=true
CSRF_TRUSTED_ORIGINS=https://sextans.example.com
```

### 支持的代理拓扑（客户端 IP 与登录限流）

| 拓扑 | 入口路径 | 客户端 IP 解析 | 配置 |
| --- | --- | --- | --- |
| 仅内置 nginx（默认） | 客户端 → nginx → control-plane | nginx 在 `X-Forwarded-For` 后追加客户端地址，控制面从右向左取第一个不可信跳 | 默认即可：只信任内置 nginx 的静态地址 `<WEB_EDGE_IP>/32` 与 `<ADMIN_EDGE_IP>/32`（默认 `172.28.0.2/32,172.28.0.3/32`） |
| 一层外部可信负载均衡 | 客户端 → 外部 L7 LB → nginx → control-plane | LB 必须写入或追加 `X-Forwarded-For`；nginx 用 `$proxy_add_x_forwarded_for` 追加 LB 地址；控制面逐跳跳过可信代理后取客户端 | 在 `TRUSTED_PROXY_CIDRS` 中同时列出 nginx 静态地址与 LB 的 CIDR，例如 `172.28.0.2/32,172.28.0.3/32,10.8.0.10/32` |

解析规则：

- nginx 以 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 追加自己看到的对端地址（`X-Real-IP` 为 `$remote_addr`），不再把客户端自带的 `X-Forwarded-For` 当作可信来源。
- compose 在固定子网的 `edge` 网络上为工作台 nginx 指定静态地址 `WEB_EDGE_IP`（默认 `172.28.0.2`）、为管理端 nginx 指定静态地址 `ADMIN_EDGE_IP`（默认 `172.28.0.3`），并在 `edge.ipam.config` 中声明动态地址范围 `COMPOSE_IP_RANGE`（默认 `172.28.0.128/25`，排除默认 `.2` 与 `.3`），因此直接 `docker compose up`（`make up`、`docker compose --profile vllm up` 等开发流程）也不会把静态地址动态分给其他容器；`postgres` initdb 自动执行 `01-schemas.sql`、幂等的 `03-existing-database-provisioning.sql` 与 `04-mcp-databases.sql`（依赖业务表的 `02-runtime-least-privilege.sql` 由安装/升级脚本在迁移后重放；安装/升级/恢复脚本在迁移前也会重放幂等的 `03` 与 `04`，确保已有数据卷创建缺失的 MCP 独立数据库；控制面基线迁移的授权段也由 schema owner 授予 runtime 所需的 session 表权限，因此仅用 compose 启动的新库同样具备所需权限），且 `agent-runtime` 在 `control-plane` 健康后启动，全新数据库也能由普通 `docker compose up` 正常启动；控制面的默认信任值由 `WEB_EDGE_IP` 与 `ADMIN_EDGE_IP` 分别推导为两个 `/32`，避免 Docker 动态分配地址变化导致信任失效或被迫放宽整段网段。非 compose（独立进程）部署时控制面的 `TRUSTED_PROXY_CIDRS` 默认为空，即只使用 `REMOTE_ADDR`、不信任任何转发头；请显式填写实际 nginx 地址的 `/32` 或最小 CIDR。
- 升级、回滚与全新安装时的网络拓扑重建：本版本把固定子网从 `default` 网络移到 `edge` 并为 `web` 与 `admin` 分别指定静态地址 `WEB_EDGE_IP` 与 `ADMIN_EDGE_IP`，`edge` 网络同时通过 `COMPOSE_IP_RANGE` 声明排除这些静态地址的动态 `ip_range`。`upgrade.sh` 与 `rollback.sh` 会比较已安装与目标 `docker-compose.yml` 的网络拓扑（网络、IPAM `subnet`/`ip_range`、服务网络归属与静态 `ipv4_address`）；检测到变化时按旧定义执行 `docker compose down --remove-orphans`（保留命名数据卷，会有短暂停服），并由 `network_topology.py web-address` 采用显式 `COMPOSE_IP_RANGE` 或计算排除静态 `WEB_EDGE_IP` 的动态范围，预建 Compose 复用的 `edge` 网络后再启动基础设施、继续迁移或重启；`install.sh` 全新安装同样预建该网络并校验已有网络的 `subnet`/`ip_range`（见下文安装流程）。
- 控制面只信任 `TRUSTED_PROXY_CIDRS` 中的代理：`REMOTE_ADDR` 不在其中时直接返回 `REMOTE_ADDR` 并忽略所有转发头（直接访问 `control-plane` 的 `127.0.0.1:8000` 或业务容器直连都走这条路径）。
- `REMOTE_ADDR` 是可信代理时，控制面从右向左逐跳验证 `X-Forwarded-For`：只有仍在名单中的代理才继续向左，第一个不可信地址即客户端；左侧客户端伪造的跳不会被采纳；遇到无法解析的跳时失败闭合，停在最后一个可信代理。`X-Forwarded-For` 为空时才回退到 `X-Real-IP`。
- 登录限流键与审计 IP 复用同一次解析结果（登录同时按客户端 IP 与用户名限流）。
- IPv4-mapped IPv6（如 `::ffff:203.0.113.9`）先归一化为 IPv4（`203.0.113.9`），再判断可信代理、写入审计 IP 并生成限流键；因此与同地址的 IPv4 客户端共享限流窗口，`::ffff:172.28.0.2` 也与 `172.28.0.2` 等价。

不在支持矩阵内：

- 两层及以上 L7 代理/CDN 链（例如 CDN → WAF → LB → nginx）默认不承诺支持。只有每一层都按顺序追加 `X-Forwarded-For` 且全部显式列入 `TRUSTED_PROXY_CIDRS` 时才可能还原真实客户端，否则客户端地址会折叠为最近的未知中间跳。
- 覆盖或清空 `X-Forwarded-For`、或只设置 `X-Real-IP` 的外部代理不保证还原客户端 IP（会退化为该代理地址）。
- 不要将 `COMPOSE_SUBNET`（整个 compose 边缘网络）或业务容器网段写入 `TRUSTED_PROXY_CIDRS`。业务容器与 nginx 同在 `edge` 网络，而控制面默认只信任两个 nginx 的静态地址 `WEB_EDGE_IP/32` 与 `ADMIN_EDGE_IP/32`；因此普通业务容器即使能访问控制面，也不能伪造客户端 IP 来绕过登录限流或污染审计。

配置示例：

```dotenv
# 默认（仅内置 nginx），等价于：
COMPOSE_SUBNET=172.28.0.0/24
COMPOSE_IP_RANGE=172.28.0.128/25
WEB_EDGE_IP=172.28.0.2
ADMIN_EDGE_IP=172.28.0.3
# TRUSTED_PROXY_CIDRS=172.28.0.2/32,172.28.0.3/32

# 修改 compose 边缘子网以避免宿主机网段冲突：同步调整 nginx 静态地址。
# TRUSTED_PROXY_CIDRS 留空时自动推导为 <WEB_EDGE_IP>/32,<ADMIN_EDGE_IP>/32。
COMPOSE_SUBNET=10.50.0.0/24
COMPOSE_IP_RANGE=10.50.0.128/25
WEB_EDGE_IP=10.50.0.2
ADMIN_EDGE_IP=10.50.0.3

# 内置 nginx 前再加一层可信 L7 负载均衡：
TRUSTED_PROXY_CIDRS=172.28.0.2/32,172.28.0.3/32,10.8.0.10/32
```

- `SECURE_PROXY_SSL_HEADER` 格式为 `Header-Name:value`（默认关闭/留空）。仅当控制面只能经由受信反代访问时启用；`X-Forwarded-Proto: https` 会被识别为安全请求（`request.is_secure() == True`）。
- 对外提供 HTTPS 时同时开启 `SESSION_COOKIE_SECURE` 并把实际访问来源写入 `CSRF_TRUSTED_ORIGINS`。
- 输入长度上限通过 `MAX_SESSION_TITLE_LENGTH`（默认 200）与 `MAX_MESSAGE_CONTENT_LENGTH`（默认 10000）配置，超限请求返回 `400 INVALID_INPUT` 错误信封。
- 控制面启动时要求 `SESSION_RUN_LEASE_SECONDS > RUN_TIMEOUT_SECONDS > 0`。租约取正整数秒，默认 600 秒。整轮超时取有限正数秒，默认 300 秒。租约从领取运行开始计时，运行中的状态事件会刷新租约。请为启动调度和状态事件投递预留时间，例如将整轮超时调到 900 秒时可将租约设为 1200 秒，保留默认的 300 秒余量。
- Compose 从同一份 `.env` 将整轮超时传给 `agent-runtime` 与所有控制面进程，并将租约传给所有控制面进程。独立部署时也应同步这些值。配置不合法时，控制面会报告两个值并拒绝启动。
- `agent-runtime` 的 MCP 工具整次调用预算 `MCP_CALL_BUDGET_SECONDS`（默认 40 秒）必须不小于各 MCP server 的单次超时且小于 `RUN_TIMEOUT_SECONDS`；单次 MCP 工具调用最坏耗时为该预算加 1 秒调度余量（默认 41 秒）。超时与重试含义见根目录 `README.md` 的「超时配置」。

## 凭据与 .env 配置

以下凭据统一在 `.env` 中配置，并由 compose 透传到所有相关服务（无需修改 `docker-compose.yml`）：

- **OIDC**：`OIDC_ISSUER`、`OIDC_CLIENT_ID`、`OIDC_CLIENT_SECRET`、`OIDC_REDIRECT_URI`、`OIDC_SCOPES`、`OIDC_PROVIDER_NAME`、`OIDC_POST_LOGIN_REDIRECT`、`OIDC_HTTP_TIMEOUT` 透传给 `control-plane`；全部留空时禁用 OIDC，仅使用本地账号。
- **MinIO**：`MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` 同时用于 `minio` 根用户、`minio-init` bucket 初始化、`minio-mirror` / `minio-restore` 备份镜像，以及 `control-plane`、`knowledge`、`knowledge-ingest` 的读写。非开发部署请替换默认的 `minioadmin`（用户名至少 3 字符、密码至少 8 字符）。
- **LLM 模型协议**：`LLM_PROVIDER` 选择默认协议（`scripted` / `openai_compatible` / `openai_responses` / `anthropic`）；对应协议凭据与端点使用 `API_KEY`（OpenAI-compatible）、`OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL`（Responses）或 `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` / `ANTHROPIC_MODEL`（Anthropic），并可按用途用 `<PURPOSE>_PROVIDER` / `_BASE_URL` / `_API_KEY` / `_MODEL` 覆盖。默认部署仍为自托管 OpenAI-compatible 端点；选择 Responses / Anthropic 属于显式启用，需要配置密钥并完成出网评估。
- **PostgreSQL**：
  - `POSTGRES_USER` / `POSTGRES_PASSWORD`：数据库超级用户（也通过 `PGBACKREST_PG1_USER` 传给 pgBackRest，`restore.sh` 使用容器内环境探测就绪）。
  - 各业务角色：`CONTROL_PLANE_DB_USER` / `CONTROL_PLANE_DB_PASSWORD`、`AGENT_RUNTIME_DB_USER` / `AGENT_RUNTIME_DB_PASSWORD`、`MCP_COMPOUND_DB_USER` / `MCP_COMPOUND_DB_PASSWORD`、`MCP_KNOWLEDGE_DB_USER` / `MCP_KNOWLEDGE_DB_PASSWORD`、`MCP_FORMULATION_DB_USER` / `MCP_FORMULATION_DB_PASSWORD`、`MCP_TEMPLATES_DB_USER` / `MCP_TEMPLATES_DB_PASSWORD`、`MCP_NUMERICS_DB_USER` / `MCP_NUMERICS_DB_PASSWORD`、`MCP_PLANNING_DB_USER` / `MCP_PLANNING_DB_PASSWORD`，分别注入 `initdb/01-schemas.sql`、`03-existing-database-provisioning.sql` 与 `04-mcp-databases.sql` 的角色创建及各服务的 `DATABASE_URL` / `POSTGRES_*` 环境变量。
  - 这些凭据只在 `pgdata` 卷**首次初始化**时由 `initdb` 写入数据库；对已有数据卷修改 `.env` 不会自动更新角色口令，需要重建卷或手动执行 `ALTER ROLE ... PASSWORD`。
  - `.env` 中的 `*_DB_PASSWORD` 是**原始值**，不要预先做 URL 编码：`initdb/01-schemas.sql`（以及幂等重放的 `03`/`04`）按原始值创建角色，`control-plane` 通过独立的 `POSTGRES_PASSWORD` 按原始值连接（不经过 URL 解析）。
  - 其他服务的 `DATABASE_URL` 由 `docker-compose.yml` 把同一原始值直接拼入：`agent-runtime` 连接共享库 `sextans`（与 `control-plane` 同库、按 schema 隔离）；7 个有数据库的 MCP 服务（`knowledge-ingest` 与 `knowledge` 共用）各自连接本服务独立数据库：`compound-library` → `sextans_mcp_compound`、`molecule-properties` → `sextans_mcp_properties`、`knowledge` / `knowledge-ingest` → `sextans_mcp_knowledge`、`formulation-rules` → `sextans_mcp_formulation`、`experiment-templates` → `sextans_mcp_templates`、`numerics` → `sextans_mcp_numerics`、`planning` → `sextans_mcp_planning`。每个 MCP 登录角色拥有并只连接自己的数据库，表建在该库 `public` schema；共享 `sextans` 库不承载任何 MCP schema、表或授权。因此 compose 部署的业务角色口令请仅使用 URL 非保留字符 `A-Z a-z 0-9 - . _ ~`（示例：`Sextans-Db_2026~acme`），不要使用 `@`、`:`、`/`、`?`、`#`、`%`、`[`、`]` 或空白。在 `.env` 里提前写成 `%40` 之类的编码值无效：`initdb` 会把 `%40` 当字面口令，而 URL 解析得到的却是 `@`，两边不一致。
  - 如果确实需要含保留字符的口令，请改用不使用 compose 模板拼装 `DATABASE_URL` 的独立部署：`.env`/initdb 与 `control-plane` 的 `POSTGRES_PASSWORD` 保持原始值，仅在**手动编写的完整 `DATABASE_URL`** 中对口令部分做 URL 编码（例如原始值 `p@ss:word` 写作 `DATABASE_URL=postgresql://agent_runtime:p%40ss%3Aword@postgres:5432/sextans`）。运行时解析器会解码该 URL；不要把原始值与编码值混用到同一变量。
  - 数据库拓扑：`sextans` 共享库仅服务 `control_plane`（`identity`/`session` schema）与 `agent_runtime`（`runtime_checkpoint`/`runtime_memory` schema），包内扩展 `pg_trgm`；`04-mcp-databases.sql` 幂等创建 7 个 MCP 数据库（各自 owner 为对应 `mcp_*` 角色）、撤销 `PUBLIC` 连接并仅授予 owner 角色 `CONNECT`，`vector` 扩展只建在 `sextans_mcp_knowledge`；`mcp_numerics` 与 `mcp_planning` 为 `NOINHERIT`。升级/恢复脚本在迁移前重放 `03` 与 `04`，因此已有安装升级后同样会创建这些数据库并按新拓扑迁移。
  - `agent_runtime` 在 `sextans` 内只保留有真实读者的授权：`session.session` 只读（研发任务归属校验）、`session.raw_archive_record` 与 `session.raw_archive_search_entry` 读写、`session.complete_raw_archive_record(uuid)` 执行，以及 `session` schema 的 `USAGE`（无 update/delete/truncate/trigger）；`session.tool_call` / `session.artifact` 的 runtime SELECT 已随数值证据门移除而回收（无运行时读者）。
  - 数据库边界守卫：`tests/test_database_boundary_guard.py`（`make test-app` / `uv run pytest tests/test_database_boundary_guard.py`）扫描 MCP 迁移、部署 SQL 与 compose/连接配置，出现跨 schema 的 view / GRANT / FK / schema 限定引用或某个 MCP 服务连接配置指向非自身 database 即失败并给出路径；`deploy/offline/tests/test_mcp_owned_databases.py` 在全新集群上行为验证同一拓扑（独立数据库/角色、连接隔离、最小权限与 owner 迁移）。决策记录见 `docs/adr/0020-mcp-owned-databases.md`。

## 生成式界面与 CDN 出站

自 #178 起，新生成的界面只使用本地 `web` 容器静态资源中的受控组件渲染（三维分子视图使用受控 `Molecule3D` 的纯本地内联 SVG 投影，不加载 three.js / 3Dmol / WebGL 脚本）。新界面：

- **无 iframe 沙箱、无严格自由视图 CSP 依赖、无 `dataRef` 宿主数据注入**（从不创建 `window.__SEXTANS_DATA__`），**完全不依赖任何 CDN 白名单或 CDN 出网**，也无需为 CDN 出站配置代理或防火墙放行。
- 程序中出现 `HtmlView` 或 `dataRef`/`__SEXTANS_DATA__` 会被后端 `FreeViewForbiddenRule` 与前端 `validateProgram` 确定性拒绝；拒绝、解析/校验失败或渲染异常时回退原生只读展示（启发式结果表或产物卡片）并附中文业务理由。
- **安装/构建/运行时遥测**：镜像构建在 `apps/web/Dockerfile` 中设置 `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1`，根 `package.json` 的 `pnpm.onlyBuiltDependencies` 为空不运行依赖安装脚本；生产构建不包含 OpenUI devtools 引导（`make openui-build-check` 扫描验证）；不需要为遥测开放任何出站。

只有**历史归档中的旧自由视图界面**（`archived === true` 的旧 `HtmlView` 程序，走 `apps/web/src/generative-ui/legacy/` 只读回放）仍可能在其 `sandbox="allow-scripts"`（无同源）iframe 内访问用户浏览器到下列固定版本第三方库 URL 的请求（固定 URL、SRI 与 CSP 策略见 `legacy/policy.ts`；`agent-runtime`/`control-plane`/`web` 容器本身不访问这些 CDN）：

  - `cdn.jsdelivr.net`：`three@0.160.0/build/three.module.js`、`3dmol@2.4.2/build/3Dmol-min.js`
  - `unpkg.com`：`three@0.160.0/build/three.module.js`、`3dmol@2.4.2/build/3Dmol-min.js`
  - `cdnjs.cloudflare.com`：`three.js/0.160.0/three.module.min.js`、`3Dmol/2.4.2/3Dmol-min.js`
  - `esm.sh`：`three@0.160.0`、`three@0.160.0/es2022/three.mjs`（3Dmol 不在 esm.sh 白名单内）

- 旧归档回放沿用精确 URL 匹配与 SRI 注入：SRI 只覆盖模型 HTML 中字面出现的 `<script src>` / `<link href>` 固定 URL 标签（自动加 `integrity`/`crossorigin`），内联 `ES module` `import ... from "<固定 URL>"` 的模块抓取不带 SRI（无 SRI），仅靠精确 URL 的 CSP `script-src` 白名单与前后端预检约束；旧回放同时沿用严格 CSP（`connect-src 'none'` 等）、Trusted Types 与受保护水槽护栏（详见 `docs/agents/generative-ui.md`「自由视图退役与旧归档只读回放」）。残余风险同前：CSP 源匹配忽略 query string，同源世界内运行时构造 URL 无法完全拦截，因此不宣称旧 iframe 具备“完整外联保证”；注入数据仅限用户本就可查看的当前任务权威记录且剥离凭据字段。
- **无出站/被代理拦截时**：仅影响旧归档自由视图 iframe 内依赖外部 three.js/3Dmol 脚本的渲染（iframe 内显示失败状态或占位）；所有新受控界面、受控 `Molecule3D`、普通文本说明与原生降级展示完全不受影响。

## 健康检查、指标与日志

- 每个服务暴露：
  - `GET /healthz`：存活探针（进程可响应即 200）。
  - `GET /readyz`：依赖就绪检查（PostgreSQL / Redis / MinIO / vLLM / worker 循环等，按服务适用；任一失败返回 503 与 `checks` 明细）。
  - `GET /metrics`：Prometheus 文本格式指标，包含：
    - `sextans_http_requests_total{service,method,route,status}`、`sextans_http_errors_total`、`sextans_http_request_duration_seconds`
    - `sextans_sse_connections{service}`
    - `sextans_tool_call_duration_seconds{service,status,tool}`
    - `sextans_llm_tokens_total{service,model,purpose,kind}`（只记 token 用量与模型名）
    - `sextans_queue_depth{service,queue}`（`knowledge_ingest` 为知识入库队列）
    - `sextans_outbox_backlog{service}`
    - `sextans_build_info{service,version}`
- 日志：全部服务向 stdout 输出单行 JSON（`timestamp`、`level`、`service`、`logger`、`message`，以及请求上下文 `request_id`、`tenant_id`、`session_id`），统一经过 `sextans.common.RedactingFilter` 脱敏（凭据、Bearer token、数据库 URL 密码、邮箱、手机号）。nginx 访问日志同样为 JSON 格式。审计日志在 PostgreSQL `audit_log` 表，与运行日志分离。
- 可选接入客户日志系统：采集容器 stdout（Docker json-file）即可。

## 监控（可选）

```bash
docker compose --profile monitoring up -d
```

- Prometheus：<http://127.0.0.1:9090>，抓取配置见 `deploy/monitoring/prometheus.yml`，覆盖全部 10 个暴露 `/metrics` 的服务。
- Grafana：<http://127.0.0.1:3000>（默认 `admin` / `admin`，通过 `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` 覆盖），自动预置 Prometheus 数据源与「Sextans 运维总览」dashboard（请求量、错误率、延迟、SSE 连接数、工具调用耗时、LLM token 用量、队列深度、Outbox 积压）。
- 告警：`deploy/monitoring/alerts.yml` 仅提供规则接口（默认无内置规则），按注释中的指标族与示例表达式配置客户自己的阈值与通知路由。

## 离线交付包

### 构建（联网/构建机）

```bash
./deploy/offline/build_package.sh --version 0.1.0
# 可选：--include-vllm 一并打包 vLLM 镜像；--output DIR 指定输出目录（默认 dist/）
```

产物：

- `dist/sextans-offline-<version>.tar.gz` 及 `.sha256`
- 包内包含：`images.tar`（全部镜像 `docker save`）、`docker-compose.yml`、`.env.example`（`SEXTANS_VERSION` 写成所构建的版本）、`deploy/`、`VERSION`、`CHANGELOG.md`、`manifest.json`（版本、镜像列表、每个文件的 SHA256 与大小）与 `SHA256SUMS`。

说明：

- Python/Node 依赖在镜像构建阶段打入镜像，内网无需联网安装依赖。
- LLM 与 embedding 模型权重单独打包或由客户提供，通过 `VLLM_MODEL_DIR` 挂载到 `vllm` / `vllm-embedding` 服务（`--profile vllm`）。
- 基础镜像可直接 `docker load`，或先同步到客户内网 Harbor 后修改 compose 镜像地址。

### 安装（内网离线主机）

```bash
sha256sum -c sextans-offline-0.1.0.tar.gz.sha256
sudo ./deploy/offline/install.sh --package sextans-offline-0.1.0.tar.gz
```

安装脚本依次执行：解压（如需）→ 只读子网预检 → 校验 `SHA256SUMS` 与 `manifest.json` → 持久安装到安装目录 → 初始化 `.env` → `docker load -i images.tar` → 用 `deploy/upgrade/network_topology.py web-address` 按目标 compose 解析静态 `WEB_EDGE_IP` 与生效的动态 `COMPOSE_IP_RANGE`（并导出同子网相邻的 `ADMIN_EDGE_IP`）（显式值优先，否则计算排除 `.2` 的 `.128/25` 半段；默认 compose 已声明该范围），导出生效的 `COMPOSE_SUBNET`/`COMPOSE_IP_RANGE`/`WEB_EDGE_IP`/`ADMIN_EDGE_IP` 供后续 compose 调用使用；若本项目的 `<project>_edge` 网络尚不存在则以 `docker network create --driver bridge --subnet ... --ip-range ... --label com.docker.compose.project=... --label com.docker.compose.network=edge ...` 预建 Compose 将复用的 `edge` 网络，若已存在则先通过 `network_topology.py check-network-ipam` 校验其 `subnet`/`ip_range` 与目标一致，不一致时失败闭合并提示 `docker network rm` 或对齐 `.env` → 执行 `docker compose -p "$COMPOSE_PROJECT_NAME" up -d --no-build --pull never --no-deps postgres redis minio-permissions minio`（`web` 不放入基础设施批次，动态地址均避开静态 `WEB_EDGE_IP`；`minio-init` 也不放入该批）→ 用 `deploy/offline/healthcheck.py --services postgres,redis,minio` 等待基础设施健康 → 单独执行 `up -d --no-build --pull never --no-deps minio-init` → 校验 bind mount、执行数据库初始化/迁移 → `docker compose -p "$COMPOSE_PROJECT_NAME" up -d --no-build --pull never` 启动其余服务（`web` 以静态 `WEB_EDGE_IP` 加入）→ 依次执行 `up -d --no-build --pull never --no-deps --force-recreate web` 与 `--force-recreate admin`（让两个 nginx 在控制面启动后重新解析上游）→ 等待全部服务健康（`deploy/offline/healthcheck.py`）→ operations preflight。`--dry-run` 只打印将执行的命令（预检仍会运行，但只做只读探测）；`--skip-health` 跳过基础设施与最终健康检查等待。

- 启动任何容器前会运行 `deploy/offline/subnet_preflight.py`：按 `<install-dir>/.env`（不存在时用包内 `.env.example`）→ `--env-file` 覆盖文件 → 当前 shell 环境的优先级解析 `COMPOSE_SUBNET` / `COMPOSE_IP_RANGE` / `WEB_EDGE_IP`，校验三者均为合法 IPv4 CIDR/地址、`COMPOSE_IP_RANGE` 位于 `COMPOSE_SUBNET` 内且不包含 `WEB_EDGE_IP`、`WEB_EDGE_IP` 在子网内且不是网络/广播地址，并只读探测 Docker 已有网络、Docker daemon 默认 address pool 与宿主机路由表。非法配置、与已有 Docker 网络或宿主路由的冲突会在加载镜像和启动容器前失败（与 daemon 默认 address pool 的重叠，如默认 `172.28.0.0/24` 落在标准 daemon 池 `172.17.0.0/12` 内，只输出 `preflight notice` 并给出建议而不阻止安装，因为显式 compose 子网仍可正常创建），并提示应修改的 `.env` 路径、冲突对象及可用的示例值（如 `COMPOSE_SUBNET=10.50.0.0/24`、`COMPOSE_IP_RANGE=10.50.0.128/25`、`WEB_EDGE_IP=10.50.0.2`）；自定义 `COMPOSE_SUBNET` 但未设置 `COMPOSE_IP_RANGE` 时默认的 `172.28.0.128/25` 会因不在子网内被拒绝，错误信息会给出精确的 `COMPOSE_IP_RANGE=<目标子网半段>` 修复值。同一 `COMPOSE_PROJECT_NAME` 已存在且 `subnet` 与 `ip_range` 均一致的 `edge` 网络才视为可复用；缺少或不匹配 `ip_range` 的网络会被拒绝并提示 `docker network rm` 或对齐 `.env`。Docker daemon 不可达或宿主机路由表无法读取时只输出 `preflight notice` 并继续，不会误报冲突。

- 安装目录默认为 `/opt/sextans/<version>`（例如 `/opt/sextans/0.1.0`），可通过 `--install-dir DIR` 或环境变量 `SEXTANS_INSTALL_DIR` 覆盖；需要对该目录有写权限（默认路径通常以 `sudo` 执行）。
- 包内的 `docker-compose.yml` 与 `deploy/` 保留在安装目录中，compose 的相对 bind mount（`deploy/compose/initdb`、`deploy/backup/pgbackrest.conf`、`deploy/monitoring/*`）在容器重建与宿主机重启后仍然存在，pgBackRest WAL 归档可继续工作。不要删除安装目录。
- `<install-dir>/.env` 是稳定的配置文件：首次安装时从 `.env.example` 生成；重复安装到同一目录时保留已有配置值，只把 `SEXTANS_VERSION` 更新为当前版本。后续的 `docker compose`、备份/恢复与升级脚本请在安装目录下执行（`cd /opt/sextans/<version>`），并显式设置 `COMPOSE_PROJECT_NAME`。演练或多实例部署必须为每个项目配置独立容器、网络、数据卷、端口和子网。
- **安装到新的版本目录不会自动继承旧 `.env`**。默认安装路径 `/opt/sextans/<version>` 随版本变化；`install.sh` 在新目录只会从包内 `.env.example` 生成开发默认值的 `.env`，旧版本目录的 `.env`、数据卷与数据都不会自动迁移。推荐在旧安装目录中按「升级与回滚」执行 `upgrade.sh` 原地升级；确需切换到新版本目录时，按以下安全步骤迁移配置：
  1. 先在旧目录完成全量备份并停止旧栈写入；确认新目录使用与旧目录相同的 `COMPOSE_PROJECT_NAME` 才会复用同一组数据卷、网络与端口。旧栈未停止前不要在新目录对同一项目启动服务。
  2. 创建新目录并复制旧生产配置：`install -d -m 750 /opt/sextans/<new>`，`install -m 600 /opt/sextans/<old>/.env /opt/sextans/<new>/.env`。禁止把包内 `.env.example` 直接当作生产 `.env` 使用，也不要改成 `DJANGO_DEBUG=true` 或 `ALLOW_DEV_DEFAULTS=true`（保持两者为 `false`）；保留真实密钥与已替换的 PostgreSQL / MinIO 凭据。
  3. 对照新包的 `docker-compose.yml` 与 `.env.example` 检查新增配置键（如 `TRUSTED_PROXY_CIDRS`、`COMPOSE_SUBNET`、`COMPOSE_IP_RANGE`、`RATE_LIMIT_*`），把需要的键和值补进新 `.env`；自定义了 `COMPOSE_SUBNET` 的旧安装必须补入位于该子网内且不包含 `WEB_EDGE_IP` 的 `COMPOSE_IP_RANGE`。
  4. 执行 `install.sh --package <新包> --install-dir /opt/sextans/<new>`：安装脚本保留已有 `.env` 值，只更新 `SEXTANS_VERSION`，随后使用新版本的 compose 启动同一项目。

非开发部署请在 `<install-dir>/.env` 中设置 `DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false`、真实的 `DJANGO_SECRET_KEY`、`INTERNAL_JWT_SECRET`，并关闭 `SEED_DEMO`；同时替换默认的 PostgreSQL 与 MinIO 凭据（见上文「凭据与 .env 配置」）。

## 初始化租户与管理员账号

关闭 `SEED_DEMO` 后不会自动创建演示租户与账号。首次部署或需要新建租户时，在安装目录下通过控制面容器执行 `create_tenant_admin` 管理命令，一次创建处于 `active` 状态的租户和一个管理员账号（独立于工作台用户表，不占用工作台角色）：

```bash
docker compose -p "$COMPOSE_PROJECT_NAME" exec control-plane python manage.py create_tenant_admin \
  --tenant-name "示例电池材料有限公司" \
  --tenant-slug acme \
  --username admin \
  --email admin@example.com \
  --display-name "管理员"
```

- 租户 slug 全局唯一，用户名全局唯一且不区分大小写；重复时命令失败且不会留下半成品记录。
- 口令策略由身份用例 `CreateTenantAdmin` 统一执行，所有创建路径一致：
  - 长度至少 15 个 Unicode 码点、最多 1024 个码点；这是单因子本地口令，下限取 NIST SP 800-63B-4 §3.1.1.2 的 15 码点要求（并满足至少允许 64 码点的上限建议）；不要求大小写、数字或符号组合。允许空格与 Unicode，但拒绝空白口令和控制字符。
  - 口令不得与用户名、租户 slug 或租户名称相同（忽略大小写），并与内置常见/泄露口令基线比较（整条口令、忽略大小写；基线来自 SecLists `Pwdb_top-1000.txt`，MIT）。内置 1000 条只是基线；可设置 `SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE` 指向每行一个口令的本地文件，追加更大的本地泄露口令列表（文件不可读时命令失败）。
  - 存储使用 Django 5.2 内置 Argon2id（Django 默认参数 `m=102400 KiB, t=2, p=8`，高于 OWASP Password Storage Cheat Sheet 的最低参数；每个口令使用独立随机盐）。既有 PBKDF2-SHA256 哈希仍可校验与登录，不强制重置。
- 口令输入方式与优先级：显式输入选项（`--password-stdin` 或兼容的 `--password`，两者互斥）> `SEXTANS_ADMIN_PASSWORD` > 交互隐藏输入。
  1. **交互终端（推荐）**：直接运行上面的命令（保留默认 TTY）。命令使用 `getpass` 隐藏回显并再次输入确认；口令不进入 shell 历史、进程参数或环境变量。
  2. **非交互自动化**：`--password-stdin` 从标准输入读取一行口令（仅去掉行尾换行，不裁剪前后空格），配合 `docker compose exec -T` 从权限受控的文件或密码管理器管道输入。示例（先在宿主机用编辑器或密码管理器把口令写入仅本人可读的文件，不要把口令写进命令行；完成后删除该文件）：
     ```bash
     install -m 0600 /dev/null "$HOME/sextans_admin_password"
     # 写入口令后：
     docker compose -p "$COMPOSE_PROJECT_NAME" exec -T control-plane \
       python manage.py create_tenant_admin \
       --tenant-name "示例电池材料有限公司" --tenant-slug acme --username admin \
       --email admin@example.com --display-name "管理员" \
       --password-stdin < "$HOME/sextans_admin_password"
     ```
     也可从密码管理器管道输入：`pass show sextans/admin | docker compose -p "$COMPOSE_PROJECT_NAME" exec -T control-plane python manage.py create_tenant_admin ... --password-stdin`。`--password-stdin` 在终端 TTY 下会拒绝执行，避免口令回显。
  3. **环境变量 `SEXTANS_ADMIN_PASSWORD`**：优先级低于显式选项、高于交互提示，适合由容器编排器的秘密机制注入。注意进程环境对同用户进程可见（Linux `/proc/<pid>/environ`、`ps e` 等）并会继承给子进程；`docker compose exec -e SEXTANS_ADMIN_PASSWORD=...` 会把口令写入 shell 历史并出现在宿主进程参数中，**不能避免 shell 历史**，请勿使用该形式。
  4. **`--password`**：仅为兼容保留；口令会进入 shell 历史、进程参数与进程列表，不安全，文档示例与自动化均不建议使用。
- 依据与决策记录（核查日期 2026-12-27）：NIST SP 800-63B-4（2025-07-31，https://doi.org/10.6028/NIST.SP.800-63B-4）、OWASP Authentication Cheat Sheet 与 Password Storage Cheat Sheet；Anthropic 公开的 Claude Code Security/Authentication 文档与 API key 最佳实践；OpenAI 公开的 `Keeping your OpenAI account secure`、`Advanced Account Security`（2026-04-30）与 `openai/skills` 安全基线；SecLists（MIT）。Anthropic 与 OpenAI 均未公开面向第三方的专用口令散列算法，本实现采用 NIST/OWASP 通用基线 + Django Argon2id；仓库 `docs/security/admin-credential-policy.md` 记录了事实、厂商特定方案与本项目建议的区分。
- 管理端入口为 `http://localhost:8081`（`ADMIN_HOST_PORT` 默认 `8081`，绑定 `127.0.0.1`），与工作台入口 `http://localhost:8080` 分开；管理端 nginx 同源转发 `/api/` 到 `control-plane`，登录与管理 API 位于 `/api/admin/*`。创建完成后可使用该管理员账号登录管理端；管理端使用独立的 `admin_sessionid` 会话 cookie，不能登录工作台。
- 首次创建管理员也可以通过管理端引导流程完成：控制面容器启动时在日志打印一次性引导口令（可用 `ADMIN_SETUP_TOKEN` 预先指定，否则每次启动生成并持久化到 `admin_setup` 表），在管理端引导页提交该口令创建首个管理员账号；首个管理员创建成功后引导关闭，后续请求返回「已初始化」（409 CONFLICT）。
- 获取一次性引导口令：
  - 查看控制面启动日志：`docker compose -p "$COMPOSE_PROJECT_NAME" logs control-plane | grep "一次性引导口令"`（日志行形如「管理员引导一次性 setup 口令：<口令>」；若已配置 `ADMIN_SETUP_TOKEN`，直接使用该值）。
  - 或运行管理命令：`docker compose -p "$COMPOSE_PROJECT_NAME" exec control-plane python manage.py admin_setup_token`（已存在管理员时输出 `administrator already initialized; bootstrap is closed`）。
- 管理端服务与工作台共用 `edge` 网络静态地址分配与超时配置，但使用独立镜像 `sextans-admin`（离线包 `BUILT_IMAGES` 包含 `sextans-admin:${SEXTANS_VERSION}`）和独立 nginx 配置 `deploy/compose/nginx/admin.conf`；镜像构建与 `web` 一样在离线构建阶段完成。

## 备份与恢复

- PostgreSQL：`postgres` 服务启用 `archive_mode=on`，`archive_command` 调用 `pgbackrest --stanza=sextans archive-push %p`（WAL 归档，支持 PITR）；`pgbackrest.conf` 默认保留 30 天全量备份（`repo1-retention-full=30`，可配置）。备份仓库位于 Docker volume `pgbackrest-repo`（`/var/lib/pgbackrest`）。
- MinIO：`minio-init` 对 `artifacts`、`corpus` 两个 bucket 启用版本化；`backup.sh` 通过 `minio-mirror`（`backup` profile）把 bucket 镜像到 `BACKUP_DIR`（默认 `./backups/minio`）。
- Redis：仅 AOF（`--appendonly yes`），不是权威数据源（权威数据在 PostgreSQL 与 Outbox）。

```bash
# 每日全量（可配合 cron/systemd timer）
./deploy/backup/backup.sh --type full

# 增量 / 差异备份
./deploy/backup/backup.sh --type incr
./deploy/backup/backup.sh --type diff

# 恢复到最新备份
./deploy/backup/restore.sh

# 时间点恢复（PITR）
./deploy/backup/restore.sh --target-time "2026-12-19 08:30:00+00"
```

`restore.sh` 在停止任何服务前先校验目标时间格式与 pgBackRest 备份（`restore_validation.py`）；随后停止全部应用服务（含 `control-plane-celery-worker`）、PostgreSQL 与 Redis，把 `pgdata` 与 Redis 数据快照到 `SNAPSHOT_PARENT/<时间戳>`（默认 `./restore-snapshots/<时间戳>`），执行 manifest 指定的精确 backup label 执行 `pgbackrest --delta restore`，等待 PostgreSQL 就绪（有超时）后清空 Redis 中的过期 Streams/队列状态并恢复 MinIO，再重启全栈并等待健康检查。成功完成校验后会按保留策略清理旧快照；若恢复失败、PostgreSQL/Redis 未在超时内就绪、MinIO 恢复或健康检查失败，会从快照恢复 `pgdata` 与 Redis 并重启原栈，且不自动裁剪快照（见“预恢复快照保留与清理”）。`backup.sh` 与 WAL 归档均以 `postgres` 用户运行 `pgbackrest`，避免备份仓库目录属主冲突。

### 预恢复快照权限模型与回滚校验

`restore.sh` 的 `pgdata` 预恢复快照不依赖容器内 uid 对宿主目录的写权限，并保证回滚只在归档验证通过后才删除 `pgdata`：

- 快照由宿主侧重定向写入：容器只以 `postgres` 用户读取 `/var/lib/postgresql/data`，把归档流写到 stdout（`docker compose ... run -T --pull never --rm --no-deps --user postgres --entrypoint tar postgres -czf - -C /var/lib/postgresql/data .`），由宿主调用者写入 `SNAPSHOT_DIR/pgdata.tar.gz.partial`。标准 rootful Docker 下宿主目录为调用者所有的 0755 也可成功，不再出现容器 uid（postgres）无法写入宿主目录的失败。
- `SNAPSHOT_DIR`（默认 `SNAPSHOT_PARENT/<UTC 时间戳>`，即 `./restore-snapshots/<时间戳>`）以 `0700` 创建，已存在的目录会收紧为 `0700`；归档在 `umask 077` 下创建为 `0600`，只有调用者（`sudo` 时为 root）可读写，权限不扩大到无关用户。
- 快照先写 `.partial`，再以 `--user postgres --entrypoint tar postgres -tzf -` 完整读取校验，通过后才 `mv` 为 `pgdata.tar.gz`；任一步失败都会删除 `.partial`，不留被误认为有效的半成品，脚本重启已停止的原栈并返回非零。
- 回滚时先检查 `pgdata.tar.gz` 存在且调用者可读，再执行同样的 `tar -tzf -` 可读性校验；通过后才在容器内删除并解包 `pgdata`。解包以 `postgres` 用户执行，`pgdata` 文件属主保持为 PostgreSQL 预期用户，数据库可正常启动。归档缺失或损坏时，回滚在删除 `pgdata` 之前中止并返回非零，`pgdata` 原样保留，诊断信息写入 `SNAPSHOT_PARENT/restore-diagnostics/<时间戳>`。

### 预恢复快照保留与清理

恢复快照用于恢复失败时的回滚和短期审计，**不是长期备份**；长期保留仍由 pgBackRest 策略（`repo1-retention-full=30`，见 `deploy/backup/pgbackrest.conf`）与 `BACKUP_DIR` 下的封存备份负责。自动清理仅以 `SNAPSHOT_PARENT`（默认 `./restore-snapshots`）为快照根目录，不会越过该目录删除其他文件。

配置（`restore.sh` 与 `prune_snapshots.py` 从环境变量读取，默认值如下）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SNAPSHOT_PARENT` | `<安装目录>/restore-snapshots` | 快照根目录，也是保留与清理的唯一边界；`SNAPSHOT_DIR` 默认 `SNAPSHOT_PARENT/<UTC 时间戳>` |
| `SNAPSHOT_RETENTION_COUNT` | `3` | 至少保留最近若干个已完成的预恢复快照 |
| `SNAPSHOT_RETENTION_DAYS` | `30` | 保留未超过该天数的已完成快照 |
| `SNAPSHOT_MIN_FREE_MB` | `1024` | 快照预检要求 `SNAPSHOT_DIR` 所在文件系统至少剩余的空间（MB） |

- 保留规则（保守）：已完成快照若属于最近 `SNAPSHOT_RETENTION_COUNT` 个，**或**创建时间未超过 `SNAPSHOT_RETENTION_DAYS` 天，则保留；只有既不在最近 N 个内、又早于 D 天的快照才会被自动清理。三个数值都按非负整数解析，非法值会在停止任何服务前报错退出。
- 清理时机：
  - **恢复成功**：在健康检查（以及可选的公开恢复校验）通过后执行 `prune_snapshots.py prune`，并把本次 `SNAPSHOT_DIR` 作为 `--keep-dir` 保护，当前快照和仍保留的快照不会被删除。
  - **恢复失败 / 回滚**：不执行保留裁剪；回滚正在使用的当前快照会写入 `.keep` 标记并保留诊断目录 `SNAPSHOT_PARENT/restore-diagnostics/<时间戳>`，避免后续自动清理删除回滚与诊断现场。
  - **快照写入失败**：`pgdata`/Redis 快照失败时删除本次 `.partial`，保留失败现场目录并写入 `.keep`；不会自动清理该现场。
  - **正在写入 / 不完整**：带 `.partial`、`.in-progress` 或 `.lock` 的目录、缺少非空 `pgdata.tar.gz` 的目录、非 `YYYYMMDDTHHMMSSZ` 命名的条目和符号链接一律跳过。
  - 手工标记保留：`touch ./restore-snapshots/<时间戳>/.keep`，标记过的快照不会被自动清理（包括成功恢复后的裁剪）。
- 清理路径安全边界：只删除 `SNAPSHOT_PARENT` 的直接子目录中名称严格匹配 UTC 时间戳 `YYYYMMDDTHHMMSSZ` 的快照目录；符号链接不跟随，非目录、无效时间戳或时间戳命名的符号链接跳过。空的 `SNAPSHOT_PARENT`、空白路径、文件系统根 `/` 或非目录路径会直接报错拒绝，不会扩大删除范围。`SNAPSHOT_DIR` 建议保持在 `SNAPSHOT_PARENT` 下；若显式指到其他目录，本次恢复会以 `--keep-dir` 保护它，但不会纳入 `SNAPSHOT_PARENT` 的保留计数与自动清理。
- 磁盘需求：预检在停止服务前要求 `SNAPSHOT_DIR` 所在文件系统至少有 `SNAPSHOT_MIN_FREE_MB` MB 可用，不足时输出 `insufficient disk space for restore snapshot` 并以非零退出（不会停止服务）。实际占用约为每份快照的 `pgdata.tar.gz` + `redis.tar.gz` 大小，按保留数量预留；建议同时为临时文件、日志与 pgBackRest 仓库留出额外空间。
- 手工清理：

  ```bash
  # 预览将删除 / 保留哪些快照（不删除任何文件）
  python3 ./deploy/backup/prune_snapshots.py prune --snapshot-parent ./restore-snapshots --dry-run
  # 按默认策略或自定义数量/期限清理
  python3 ./deploy/backup/prune_snapshots.py prune --snapshot-parent ./restore-snapshots \
    --retention-count 3 --retention-days 30
  # 人工确认后删除指定快照（只删快照根目录下的时间戳目录）与旧诊断目录
  rm -rf ./restore-snapshots/<时间戳>
  rm -rf ./restore-snapshots/restore-diagnostics/<时间戳>
  ```

  清理命令会打印 `removed snapshot ...` / `kept snapshot ...` 与汇总；手工清理前先用 `--dry-run` 或 `ls ./restore-snapshots` 核对路径，不要对 `SNAPSHOT_PARENT` 以外的路径执行删除。恢复前也可用 `--dry-run` 查看即将执行的清理命令：`./deploy/backup/restore.sh --dry-run ...` 会打印 `prune_snapshots.py prune ... --dry-run` 行。

在标准 rootful Docker 上，`restore.sh` 推荐以 `sudo` 运行（调用用户需能访问 Docker socket）；具备 `docker` 组权限的普通用户也可直接运行，脚本不依赖调用者 uid：

```bash
sudo ./deploy/backup/restore.sh --target-time "2026-12-19 08:30:00+00"
# 或 docker 组普通用户：
./deploy/backup/restore.sh --target-time "2026-12-19 08:30:00+00"
```

实际验证的权限模型与命令记录（预恢复快照成功、快照损坏时回滚中止、解包后属主与可启动性）见 [`deploy/backup/restore-drill.md`](backup/restore-drill.md) 的「预恢复快照权限模型与真实演练记录」。

恢复演练步骤与验收标准见 [`deploy/backup/restore-drill.md`](backup/restore-drill.md)。不内置异地备份，客户可将 `BACKUP_DIR` 与 `pgbackrest-repo` 同步到指定存储。

最终合并树在独立项目上的离线构建、安装、真实备份恢复、继续消费与真实 E2E 联合验收可执行 `./deploy/acceptance/run_final_tree_acceptance.sh`（`--dry-run` 仅打印隔离计划；默认拒绝共享 `sextans` 项目与共享卷，不自动删除隔离栈）。步骤与清理方式见 [`deploy/backup/restore-drill.md`](backup/restore-drill.md) 的“最终树隔离验收脚本”。

## 升级与回滚

版本号遵循语义化版本（`VERSION` 文件），每次发布在 [`CHANGELOG.md`](../CHANGELOG.md) 记录条目与升级注意事项（迁移、部署配置同步、备份恢复和人工步骤）。升级前请先阅读目标版本的「Upgrade notes」，并按其中的步骤同步部署配置。迁移通常只做向后兼容变更（先加列/双写、再切换、后删列），因此这类发布的回滚只需切回上一版镜像，无需 down migration；#115 的会话模型切换属于例外，必须遵循下方「研发任务数据库升级与回滚」。以下命令在安装目录（默认 `/opt/sextans/<version>`，见「离线交付包」）下执行；安装目录中的 bind mount 目标与 `.env` 会持续保留。

```bash
# 升级到新离线包
./deploy/upgrade/upgrade.sh --package sextans-offline-0.2.0.tar.gz

# 回滚到上一版离线包
./deploy/upgrade/rollback.sh --package sextans-offline-0.1.0.tar.gz
```

`upgrade.sh` 步骤：

1. 校验目标版本大于当前 `VERSION` 且包内 `CHANGELOG.md` 有对应条目，校验离线包 manifest。manifest 校验通过后，若安装目录存在 `.env` 且目标包含 `docker-compose.yml`，先运行 `deploy/upgrade/network_topology.py compare` 比较安装目录与目标 compose 的网络拓扑：用安装目录 `.env` 与当前 shell 环境解析 `COMPOSE_SUBNET` / `COMPOSE_IP_RANGE` / `WEB_EDGE_IP`，只投影顶层网络（`internal` 与 IPAM `subnet`、`ip_range`）和每个服务的网络归属与静态 `ipv4_address`（没有 `networks` 的服务按 compose 语义归入 `default`）。读取或解析失败（退出码 2）会直接失败闭合中止；检测到拓扑变化时、仍在备份与加载镜像之前，再用 `subnet_preflight.py --ignore-project-networks` 只读校验目标 `COMPOSE_SUBNET`/`COMPOSE_IP_RANGE`/`WEB_EDGE_IP`（忽略本项目将被重建的网络，其他网络与宿主机路由仍按安装预检规则检查，daemon address pool 重叠只输出 notice）。任一步失败都不会改动安装目录、`.env` 或运行中的服务。
2. 全量备份（`deploy/backup/backup.sh --type full`）。
3. `docker load -i images.tar` 加载新镜像。
4. 在迁移与重启前，把已校验包中的部署定义同步到安装目录：`docker-compose.yml`、`deploy/`（nginx、initdb、pgBackRest 配置、entrypoint 等 bind mount 文件）、`VERSION`、`CHANGELOG.md`、`README.md`、`.env.example`。同步先写入安装目录内的临时目录并逐个校验 SHA256，再原子替换；旧部署定义保存在 `<install-dir>/.sextans-previous-deploy/`。`.env` 不会被包覆盖，生产值保持不变，只按现有规则更新 `SEXTANS_VERSION`；安装目录缺少 `.env` 时拒绝继续，避免回退到开发默认值。
5. 若上一步前检测到 compose 网络拓扑变化：升级/回滚脚本已在同步与备份前用 `deploy/upgrade/network_topology.py web-address` 解析目标静态 `WEB_EDGE_IP` 与动态范围（优先采用目标 compose/`.env` 的显式 `COMPOSE_IP_RANGE`，否则计算排除该地址的半段并校验范围位于子网内且不含静态地址；回滚包为动态 `web` 的旧拓扑时退出码 4，跳过网络预建），并导出对应的 `COMPOSE_SUBNET`/`COMPOSE_IP_RANGE`/`WEB_EDGE_IP` 供后续 compose 调用使用。先用同步保存的旧定义 `<install-dir>/.sextans-previous-deploy/docker-compose.yml` 执行 `docker compose -p "$COMPOSE_PROJECT_NAME" -f ... down --remove-orphans`（不带 `-v`，命名数据卷保留；现有容器会停止，带来一次短暂停服），随后以 `docker network create --driver bridge --subnet <目标子网> --ip-range <生效动态范围> --label com.docker.compose.project="$COMPOSE_PROJECT_NAME" --label com.docker.compose.network=edge <project>_edge` 预建 Compose 将复用的 `edge` 网络，再用新 compose 执行 `up -d --no-build --pull never --no-deps postgres redis minio-permissions minio`（所有动态地址落在静态 `WEB_EDGE_IP` 之外；`web` 不放入基础设施批次；`minio-init` 也不放入该批，避免在 `minio` 健康前启动），再运行 `deploy/offline/healthcheck.py --services postgres,redis,minio` 等待基础设施健康，之后单独执行 `up -d --no-build --pull never --no-deps minio-init`。拓扑无变化时跳过本步，原有流程完全不变。
6. 之后所有步骤（initdb SQL、数据库迁移、健康检查、operations preflight、冒烟）都使用同步后的 compose 与部署文件：在迁移前重放 `03-existing-database-provisioning.sql` 与 `04-mcp-databases.sql`，控制面 `python manage.py migrate`（default + session），随后各 MCP 服务 `alembic upgrade head`（compound-library、molecule-properties、knowledge、formulation-rules、experiment-templates、numerics、planning；`solver-worker` 复用 numerics 镜像但绝不执行迁移）。
7. 按依赖顺序滚动重启应用服务（MCP → agent-runtime → control-plane → worker → web → admin；基础设施保持运行）。若拓扑变化，滚动重启跳过 `web` 与 `admin`，结束后再依次执行 `up -d --no-build --pull never --no-deps --force-recreate web` 与 `--force-recreate admin`：此时 `control-plane` 已恢复，两个 nginx 才以各自的静态地址启动并让 nginx 在启动时解析当前 `control-plane` 上游，正常代理 `/healthz`、`/readyz` 与 `/api/`。
8. 等待全部服务健康（`deploy/offline/healthcheck.py`）。
9. 冒烟验证（`deploy/upgrade/smoke.sh`：web `/healthz` `/readyz` `/`、控制面 `/metrics`）。

失败与恢复：

- manifest/校验失败、`.env` 缺失或复制/替换失败时脚本以非零退出并打印 `package verification failed` 或 `deploy sync failed`，已安装的部署定义、`.env` 与运行中服务保持原样（同步失败会回滚已移动的文件，不留下半套配置）。
- 同步成功后若迁移、服务启动、健康检查或冒烟失败，脚本明确报告 deployment definitions 已被替换为目标版本；安装目录保持目标版本的全套定义（不会静默混用新旧 compose），并给出恢复路径：重跑 `upgrade.sh`、用上一版离线包运行 `rollback.sh`，或需要回退数据时使用 `deploy/backup/restore.sh --target-time <ISO8601>`。旧部署定义仍保存在 `<install-dir>/.sextans-previous-deploy/`。
- 若拓扑变化并已执行 `down --remove-orphans`，同一恢复提示会说明现有容器已被停止且命名数据卷保留（没有 `-v`）；重跑 `upgrade.sh` 或回滚都会重新创建网络并启动服务，已写入的数据仍在命名卷中。
- 升级完成后 `SEXTANS_VERSION=<新版本>` 已自动写入 `<install-dir>/.env`，无需手工修改；后续 `docker compose` 命令在安装目录执行并显式设置 `COMPOSE_PROJECT_NAME`。

`rollback.sh --package <上一版离线包>` 先校验包 manifest；与升级相同，若安装目录存在 `.env` 且回滚包包含 `docker-compose.yml`，会先比较已安装与回滚包的网络拓扑（读取/解析失败直接中止），拓扑变化时用 `subnet_preflight.py --ignore-project-networks` 做只读子网预检。回滚包是尚未包含这些脚本的旧版本时，`network_topology.py` 与 `subnet_preflight.py` 从安装目录（升级后同步的新版本部署树）解析。随后加载上一版镜像，并在重启前把该包的 `docker-compose.yml`、`deploy/` 与版本元数据同步回安装目录，同时把 `.env` 中的 `SEXTANS_VERSION` 改回上一版：镜像与部署配置始终属于同一匹配版本，不会把新版本 compose、nginx/initdb/pgBackRest 配置留给旧镜像。若检测到拓扑变化，同步成功后按旧定义执行 `down --remove-orphans`（不带 `-v`，命名数据卷保留）；若回滚包目标 `web` 带静态 `WEB_EDGE_IP`，先按与升级相同的 `web-address` 预解析结果（显式 `COMPOSE_IP_RANGE` 优先，否则排除静态地址的半段）导出并预建匹配的 `edge` 网络（回滚到类似 `0.3.1` 的动态 `web` 旧拓扑时无静态地址/`COMPOSE_IP_RANGE`，跳过预建），再用回滚包 compose 执行 `up -d --no-build --pull never --no-deps postgres redis minio-permissions minio`（`web` 与 `minio-init` 不在该批，后者在基础设施健康后单独启动）并等待基础设施健康；随后按逆序重启应用服务（拓扑变化时跳过 `web` 与 `admin`），并在重启结束后依次执行 `--force-recreate web` 与 `--force-recreate admin`（此时控制面已恢复，两个 nginx 解析当前上游），再做健康检查与冒烟验证，不执行 down migration，也不修改数据卷。回滚中途失败时同样给出恢复路径（拓扑重建后还会说明容器已被停止、数据卷保留），并把回滚前（较新版本）的定义保存在 `<install-dir>/.sextans-previous-deploy/`。若新版本迁移不兼容、数据需要回退，使用 `deploy/backup/restore.sh --target-time ...` 做 PITR。首版不做蓝绿/灰度。

从尚未包含部署定义同步的旧版本升级时（安装目录中的旧 `upgrade.sh` 不会读取新包 compose），先校验新包并把新包中的升级脚本一次性更新到安装目录，再按上面的方式执行升级；此后升级与回滚自动同步，无需重复：

```bash
tar -xzf sextans-offline-<version>.tar.gz -C /tmp/sextans-package
PKG_DIR=/tmp/sextans-package/sextans-offline-<version>
python3 "${PKG_DIR}/deploy/offline/manifest.py" verify --directory "${PKG_DIR}"
for script in upgrade.sh rollback.sh; do
  install -m 755 "${PKG_DIR}/deploy/upgrade/${script}" "<install-dir>/deploy/upgrade/${script}"
done
install -m 644 "${PKG_DIR}/deploy/upgrade/deployment_sync.py" \
  "<install-dir>/deploy/upgrade/deployment_sync.py"
install -m 644 "${PKG_DIR}/deploy/upgrade/network_topology.py" \
  "<install-dir>/deploy/upgrade/network_topology.py"
cd "<install-dir>" && ./deploy/upgrade/upgrade.sh --package /path/to/sextans-offline-<version>.tar.gz
```

真实 Docker 升级与回滚演练步骤及最近一次记录见 [`deploy/upgrade/upgrade-drill.md`](upgrade/upgrade-drill.md)。

## 研发任务数据库升级与回滚

控制面 `session` 数据库的迁移链只有干净基线迁移 `session_db.0001_initial`：空库执行一次 `python manage.py migrate --database=session` 即可得到研发任务基线 schema，不含阶段会话、交接文档或交接专用 Outbox 表。

### 升级

1. 先完成可恢复的数据库备份，并记录当前版本与迁移状态。备份与 PITR 操作沿用本文前述 `backup/` 流程。
2. 停止 `control-plane`、`control-plane-consumer` 与 `agent-runtime` 的写入流量。不要只停 Web 后继续消费迟到事件。
3. 使用新版本镜像执行 `python manage.py migrate`，确认 `default` 与 `session` 两个数据库均完成；不需要 MCP 数据库迁移。
4. 部署新版 runtime、控制面、consumer 与 Web，再恢复流量。
5. 验证空 body 的研发任务创建、同一 `session_id` 连续消息与产物新版本；`history_completeness=not_declared` 应原样可见。

### 回滚

- 控制面 `session` 迁移链没有兼容阶段的回退路径：停写后使用升级前备份做 PITR/恢复，只启动与备份时间点匹配的旧版服务，并核对备份时间点之后写入的处置。
- 回滚不会恢复升级前不存在的原始运行轨迹，也不应把消息表或 Redis 副本当作完整档案。Redis/进程内 checkpoint 的兼容性与备份恢复不在本手册的验证范围，回滚前应按部署环境另行处理。

## 记忆

- agent-runtime 拥有独立的 `runtime_memory` schema（角色 `agent_runtime` 独占，运行时由 runtime 迁移器创建与升级），内建 `memory_search`、`memory_read`、`memory_query`、`memory_write`、`memory_forget` 五个 session-scoped 记忆卡片工具；L2 复用现有原始运行记录，不复制、不引入 embedding。不存在独立的 memory MCP 服务、独立的记忆 schema / scope 或旧的热点笔记 / 记忆索引工具。
- 记忆卡片写入必须带 refs 且引用当前会话可见的完整原始记录；同 key 再写把旧卡片标 superseded 而不删除；`memory_forget` 写墓碑，之后不再检索、返回或注入。active 且 pinned 的卡片在每次模型调用前只读自动注入（按 kind 再按 key 排序）；L0 只读注入的 token 预算由 `MEMORY_L0_MAX_TOKENS` 配置（正整数，默认 `2000`，compose 直接注入 `agent-runtime`，写入时校验、不在注入时截断），pinned 卡片总量超过该预算时 `memory_write` 拒绝写入。
- 每次卡片变更产生 `memory.card.written` / `memory.card.tombstoned` 事件供审计与面板消费；上下文面板经 runtime internal API 读取记忆卡片（控制面 `GET /api/sessions/<id>/memory-cards`），权限复用研发任务访问策略。

## 数值计算、实验规划 MCP 与 solver-worker 沙箱（#194 / ADR-0010 / ADR-0017）

- **服务与鉴权**：`numerics`（8014，scope `mcp:numerics`，独立数据库 `sextans_mcp_numerics`，角色 `mcp_numerics`）与 `planning`（8015，scope `mcp:planning`，独立数据库 `sextans_mcp_planning`，角色 `mcp_planning`）均为带 `InternalJwtVerifier` 的 FastMCP Streamable HTTP 服务（`/mcp`），公开端点仅 `/healthz`、`/readyz`、`/metrics`。两个服务的独立 Alembic 迁移包含在 `install.sh` / `upgrade.sh` / `restore.sh` 的 `MCP_MIGRATION_SERVICES` 中，在最小权限 SQL 之前执行。
- **网络隔离**：Compose 新增内部网络 `solver-net`（`internal: true`）。`solver-worker` 只接 `solver-net`、没有宿主 `ports`、以非 root（`10001:10001`）运行，`read_only: true`、`cap_drop: [ALL]`、`no-new-privileges:true`，配置 `cpus` / `mem_limit` / `pids_limit` 与 `tmpfs` scratch，副本数由 `SOLVER_WORKER_REPLICAS`（默认 4）控制；环境变量不含 `DATABASE_URL` / `REDIS_URL` / `INTERNAL_JWT_SECRET` / 云密钥，只含 `SOLVER_WORKER_TOKEN` 与非敏感配置。`solver-worker` 复用 `sextans-numerics:${SEXTANS_VERSION}` 镜像（离线包 `BUILT_IMAGES` 只打包 numerics 与 planning 镜像），镜像本身无 `ENTRYPOINT` 且 compose 显式 `entrypoint: []`，只启动 `numerics.worker:app` 的 8016 `/healthz` 服务。
- **滚动/回滚与备份恢复清单**：`solver-worker` 纳入 `ROLLING_ORDER`、逆序 `ROLLBACK_ORDER`、`APP_SERVICES`（`restore.sh`）与 `DEFAULT_SERVICES`（`healthcheck.py`），但不纳入任何 `MCP_MIGRATION_SERVICES` 或 `MCP_SERVICES`。Prometheus 只抓取 `numerics:8014` 和 `planning:8015`（worker 不暴露 `/metrics`）。
- **草稿代码沙箱与 Linux KVM（D9）**：`agent-runtime` 的 `DRAFT_SANDBOX_PROVIDER` 默认 `microsandbox`。macOS 上 microsandbox 使用宿主机 Hypervisor.framework 原生运行，因此默认 `docker-compose.yml` **不**写死 `/dev/kvm` 或 `devices`。Linux 主机需要 KVM 微虚拟机时：
  1. 用 `getent group kvm` 查询宿主机 KVM 组 GID，在 `.env` 中设置 `KVM_GID=<gid>`（`kvm` 组用户读取权限由该 GID 决定）；
  2. 叠加覆盖文件启动：`docker compose -f docker-compose.yml -f deploy/compose/docker-compose.kvm.yml up -d`（或离线脚本透传该 `-f`）。覆盖文件仅为 `agent-runtime` 增加 `/dev/kvm` 设备映射与 `group_add: ["${KVM_GID}"]`，不开启任何额外特权。
- **离线安装/升级/恢复**：升级前安装目录中的旧 `docker-compose.yml` 不含 `numerics`/`planning`/`solver-worker` 与 `solver-net`；升级脚本检测到拓扑变化时会按既有流程重建网络，随后执行含 `numerics planning` 的 `alembic upgrade head` 并滚动重启（含 `solver-worker`）。

### 草稿代码沙箱离线物料与宿主加固（#195）

- **后端选择与失败关闭**：`DRAFT_SANDBOX_PROVIDER=microsandbox`（默认）或 `gvisor`，在 runtime 组合根显式选择适配器；所选后端初始化失败（如缺少本地离线镜像、runsc 哈希不符）会直接报错，绝不静默切换到另一后端。沙箱全部断网（`Network.none()` / `--network=none`）、非 root（`10001:10001`）、只读根、零业务凭据，镜像预装锁定 Python 3.12 科学栈，不支持运行时在线 `pip install`；`Bash` 草稿试跑结果标记为探索性数据，不作为正式证据。
- **离线物料打包**：`build_package.sh` 在生成 `PackageManifest` 前调用 `deploy/offline/sandbox_materials.py stage`，把构建机上的三类离线物料收入包内 `sandbox-materials/`（并逐文件生成 `SHA256SUMS` 与 `sandbox-materials.json`，全部纳入 `manifest.json` 校验）：
  - `DRAFT_RUNSC_BINARY`：固定版本静态 `runsc` 二进制；设置 `DRAFT_RUNSC_SHA256` 后若与实文件哈希不符会拒绝打包；
  - `DRAFT_GVISOR_ROOTFS_ARCHIVE`：取自同一锁定 Python 3.12 科学栈镜像导出的 rootfs `.tar.gz`（只读模板）；
  - `DRAFT_MSB_OCI_ARCHIVE`：预先在有镜像的机器上用 `msb image save <ref> --format oci`（或 docker 兼容格式）导出的沙箱 OCI 归档（`msb` 不依赖 `dockerd`，`sextans-numerics:${VERSION}` 镜像导出后供离线 `msb load` 使用）。
  三类物料为离线包必需内容：构建机缺任一物料（环境变量或默认 `deploy/sandbox/dist` 路径无对应文件）时 `stage` 直接报错退出，`build_package.sh` 随之失败，绝不写入 `bundled=false` 或生成缺项清单。`sandbox-materials/` 下的物料文件、`sandbox-materials.json` 与 `sandbox-materials/SHA256SUMS` 全部纳入 `manifest.json`（`PackageManifest`）与包级 `SHA256SUMS` 校验。
- **离线安装**：`install.sh` 在 `docker load` 之后、任何 `docker compose up` 之前执行 `sandbox_materials.py install`：
  - 缺 `sandbox-materials/` 目录、清单缺项或 `bundled != true`、SHA-256 与清单不符，均在落盘前立即报错中止安装（绝不静默跳过）；
  - 落盘 `runsc` 到 `<install_dir>/sandbox/bin/runsc`（`0755` 可执行权限，安装后再次校验哈希），安全解压 rootfs 到 `<install_dir>/sandbox/rootfs`（拒绝路径穿越与设备节点）；默认 `docker-compose.yml` 将 `./sandbox/bin` 与 `./sandbox/rootfs` 以只读 bind mount 挂载到容器 `/opt/sextans-sandbox/bin` 与 `/opt/sextans-sandbox/rootfs`；
  - 经 `msb load -i <归档> -t <镜像引用>` 离线装载沙箱镜像到共享缓存目录 `<install_dir>/sandbox/msb-home`（子进程显式 `MSB_HOME` 指向该目录）：先以 `msb doctor`（Linux 另查 `/dev/kvm`）检测宿主虚拟机能力，找不到 `msb` 或宿主能力缺失时明确报错并中止安装（全程绝不联网下载或拉取、不静默返回成功）。容器内 `MSB_HOME=/var/lib/sextans/msb-home`，`agent-runtime` 将该目录挂载到同一容器 `MSB_HOME`，因此 `PullPolicy.NEVER` 的沙箱运行时直接命中离线 `msb load` 装载的缓存。安装器在装载后调整缓存目录权限（root 执行时属主设为 `10001:10001`，目录可写），并把 `DRAFT_GVISOR_RUNSC_PATH=/opt/sextans-sandbox/bin/runsc`、实测 `DRAFT_GVISOR_RUNSC_SHA256`、`DRAFT_GVISOR_TEMPLATE_ROOTFS=/opt/sextans-sandbox/rootfs` 与 `DRAFT_SANDBOX_IMAGE=<镜像标签>` 幂等写入 `<install_dir>/.env`，保证容器内路径、哈希、镜像标签与已落盘/已装载物料一致。
- **gVisor 宿主配置（选 `DRAFT_SANDBOX_PROVIDER=gvisor` 时必做）**：绝不全局关闭 AppArmor/SELinux、不改全局用户命名空间 sysctl、不放开全局 cgroup：
  1. 安装 `deploy/sandbox/apparmor/sextans-draft-sandbox` 到 `/etc/apparmor.d/sextans-draft-sandbox` 并用 `apparmor_parser -r` 加载；若 `runsc` 实际路径不同，同步调整 profile 首行的二进制路径附件（profile 默认绑定 `/opt/sextans-sandbox/bin/runsc`，与离线安装及默认 Compose 挂载一致）；
  2. 创建专用低权限系统用户，确保 `runsc` 运行环境启用 cgroup v2 并配置 `systemd-run --scope --property=Delegate=yes` 委派（runtime 对每个容器全生命周期 `runsc` 调用都放入独立 `systemd-run --scope` 并校验 `cpu.max`、`memory.max`、`memory.swap.max=0`、`pids.max` 写入回读；cgroup 目录或控制器文件缺失即失败关闭，不降级无 cgroup 运行）。gVisor 在容器内运行还需宿主提供对应的 systemd/cgroup 委派执行环境，否则应在受限执行器形态下部署；
  3. 离线安装默认把 `DRAFT_GVISOR_RUNSC_PATH`、`DRAFT_GVISOR_RUNSC_SHA256`、`DRAFT_GVISOR_TEMPLATE_ROOTFS` 写入 `.env`（对应容器内 `/opt/sextans-sandbox/...` 挂载路径），无需手工重算 SHA；工作区 bundle 目录默认位于容器 `DRAFT_GVISOR_BUNDLE_ROOT=/var/lib/sextans/draft-sandbox`（映射 `<install_dir>/sandbox/draft-bundles`）。
