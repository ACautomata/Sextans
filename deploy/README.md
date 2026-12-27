# Sextans 部署与运维手册

本目录包含首版 Docker Compose 离线交付与运维所需的全部配置与脚本：

| 路径 | 说明 |
| --- | --- |
| `compose/nginx/nginx.conf` | nginx 统一入口：`/` → 前端静态资源，`/api/` → 控制面（SSE 关闭缓冲、长读超时），`/healthz` `/readyz` → 控制面 |
| `compose/initdb/` | PostgreSQL 初始化：schema 与角色 |
| `compose/entrypoint-*.sh` | 各服务容器启动脚本（迁移、种子数据） |
| `postgres/Dockerfile` | 基于 `pgvector/pgvector:pg16` 加装 pgBackRest |
| `backup/` | pgBackRest 配置、备份/恢复脚本与恢复演练文档 |
| `upgrade/` | 升级/回滚/冒烟验证脚本 |
| `offline/` | 离线交付包打包/安装脚本、版本清单与健康检查工具 |
| `monitoring/` | 可选 Prometheus + Grafana profile 配置与预置 dashboard |

## 服务与端口

| 服务 | 内部端口 | 暴露 | 说明 |
| --- | --- | --- | --- |
| `web` | 80 | `127.0.0.1:8080` | nginx 统一入口（前端 + `/api` 反代） |
| `control-plane` | 8000 | `127.0.0.1:8000` | Django 控制面（REST + SSE） |
| `control-plane-celery-worker` | 无 | 内部 | Celery worker（审计留存清理、Outbox 补发） |
| `agent-runtime` | 8001 | 内部 | FastAPI + LangGraph |
| `compound-library` | 8002 | 内部 | 化合物库 MCP |
| `molecule-properties` | 8003 | 内部 | 物性数据库 MCP（无状态） |
| `knowledge` | 8004 | 内部 | 知识库 MCP |
| `formulation-rules` | 8005 | 内部 | 配方规则库 MCP |
| `experiment-templates` | 8006 | 内部 | 实验模板库 MCP |
| `memory` | 8007 | 内部 | 独立记忆 MCP（显式、版本化热点笔记，无自动召回或 SQL 执行） |
| `knowledge-ingest` | 8010 | 内部 | 知识库入库 worker（单副本） |
| `control-plane-outbox-relay` | 8011 | 内部 | Outbox 中继 worker |
| `control-plane-consumer` | 8012 | 内部 | 事件落库 worker |
| `postgres` | 5432 | `127.0.0.1:5432` | PostgreSQL 16 + pgvector + pgBackRest |
| `redis` | 6379 | `127.0.0.1:6379` | Redis 7（AOF） |
| `minio` | 9000 / 9001 | `127.0.0.1:9000/9001` | MinIO（artifacts / corpus bucket，启用版本化） |
| `prometheus` | 9090 | `127.0.0.1:9090` | 可选 `monitoring` profile |
| `grafana` | 3000 | `127.0.0.1:3000` | 可选 `monitoring` profile |

启动顺序由 `depends_on: condition: service_healthy` 保证：基础设施（PostgreSQL、Redis、MinIO 含 bucket 初始化）先行，随后 MCP 服务、agent-runtime、control-plane、worker 与 web。全部常驻服务均配置 healthcheck，并统一使用 Docker `json-file` 日志驱动（单文件 50MB、保留 5 个）。

## HTTPS 与反向代理

内置 `web`（nginx）已为 `/api/` 请求设置 `X-Forwarded-Proto $scheme`，但控制面默认不信任该请求头（避免客户端伪造）。当在 nginx 前终止 TLS 或由受信反向代理转发 HTTPS 时，在 `.env` 中启用：

```dotenv
SECURE_PROXY_SSL_HEADER=X-Forwarded-Proto:https
SESSION_COOKIE_SECURE=true
CSRF_TRUSTED_ORIGINS=https://sextans.example.com
```

- `SECURE_PROXY_SSL_HEADER` 格式为 `Header-Name:value`（默认关闭/留空）。仅当控制面只能经由受信反代访问时启用；`X-Forwarded-Proto: https` 会被识别为安全请求（`request.is_secure() == True`）。
- 客户端 IP 只信任 `TRUSTED_PROXY_CIDRS`（逗号分隔 CIDR，默认留空=只看 `REMOTE_ADDR`）中的代理设置的 `X-Forwarded-For` / `X-Real-IP`；内置 nginx 会以 `$remote_addr` 覆盖 `X-Forwarded-For`，客户端自带的伪造值不会透传。compose 网络子网由 `COMPOSE_SUBNET` 配置（默认 `172.28.0.0/24`），控制面的 `TRUSTED_PROXY_CIDRS` 默认跟随该子网；若宿主机已有同网段网络，可设置 `COMPOSE_SUBNET=10.50.0.0/24`（必要时同时设置 `TRUSTED_PROXY_CIDRS`）避免冲突。
- 对外提供 HTTPS 时同时开启 `SESSION_COOKIE_SECURE` 并把实际访问来源写入 `CSRF_TRUSTED_ORIGINS`。
- 输入长度上限通过 `MAX_SESSION_TITLE_LENGTH`（默认 200）与 `MAX_MESSAGE_CONTENT_LENGTH`（默认 10000）配置，超限请求返回 `400 INVALID_INPUT` 错误信封。
- 控制面启动时要求 `SESSION_RUN_LEASE_SECONDS > RUN_TIMEOUT_SECONDS > 0`。租约取正整数秒，默认 600 秒。整轮超时取有限正数秒，默认 300 秒。租约从领取运行开始计时，运行中的状态事件会刷新租约。请为启动调度和状态事件投递预留时间，例如将整轮超时调到 900 秒时可将租约设为 1200 秒，保留默认的 300 秒余量。
- Compose 从同一份 `.env` 将整轮超时传给 `agent-runtime` 与所有控制面进程，并将租约传给所有控制面进程。独立部署时也应同步这些值。配置不合法时，控制面会报告两个值并拒绝启动。

## 凭据与 .env 配置

以下凭据统一在 `.env` 中配置，并由 compose 透传到所有相关服务（无需修改 `docker-compose.yml`）：

- **OIDC**：`OIDC_ISSUER`、`OIDC_CLIENT_ID`、`OIDC_CLIENT_SECRET`、`OIDC_REDIRECT_URI`、`OIDC_SCOPES`、`OIDC_PROVIDER_NAME`、`OIDC_POST_LOGIN_REDIRECT`、`OIDC_HTTP_TIMEOUT` 透传给 `control-plane`；全部留空时禁用 OIDC，仅使用本地账号。
- **MinIO**：`MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` 同时用于 `minio` 根用户、`minio-init` bucket 初始化、`minio-mirror` / `minio-restore` 备份镜像，以及 `control-plane`、`knowledge`、`knowledge-ingest` 的读写。非开发部署请替换默认的 `minioadmin`（用户名至少 3 字符、密码至少 8 字符）。
- **PostgreSQL**：
  - `POSTGRES_USER` / `POSTGRES_PASSWORD`：数据库超级用户（也通过 `PGBACKREST_PG1_USER` 传给 pgBackRest，`restore.sh` 使用容器内环境探测就绪）。
  - 各业务角色：`CONTROL_PLANE_DB_USER` / `CONTROL_PLANE_DB_PASSWORD`、`AGENT_RUNTIME_DB_USER` / `AGENT_RUNTIME_DB_PASSWORD`、`MCP_COMPOUND_DB_USER` / `MCP_COMPOUND_DB_PASSWORD`、`MCP_KNOWLEDGE_DB_USER` / `MCP_KNOWLEDGE_DB_PASSWORD`、`MCP_FORMULATION_DB_USER` / `MCP_FORMULATION_DB_PASSWORD`、`MCP_TEMPLATES_DB_USER` / `MCP_TEMPLATES_DB_PASSWORD`、`MCP_MEMORY_DB_USER` / `MCP_MEMORY_DB_PASSWORD`，分别注入 `initdb/01-schemas.sql` 的角色创建与各服务的 `DATABASE_URL` / `POSTGRES_*` 环境变量。
  - 这些凭据只在 `pgdata` 卷**首次初始化**时由 `initdb` 写入数据库；对已有数据卷修改 `.env` 不会自动更新角色口令，需要重建卷或手动执行 `ALTER ROLE ... PASSWORD`。
  - 若业务角色口令包含 `@`、`:`、`/` 等 URL 保留字符，请在 `DATABASE_URL` 中做 URL 编码（如 `@` 写作 `%40`）；`control-plane` 通过独立的 `POSTGRES_PASSWORD` 连接，不受影响。

## 健康检查、指标与日志

- 每个服务暴露：
  - `GET /healthz`：存活探针（进程可响应即 200）。
  - `GET /readyz`：依赖就绪检查（PostgreSQL / Redis / MinIO / vLLM / worker 循环等，按服务适用；任一失败返回 503 与 `checks` 明细）。
  - `GET /metrics`：Prometheus 文本格式指标，包含：
    - `sextans_http_requests_total{service,method,route,status}`、`sextans_http_errors_total`、`sextans_http_request_duration_seconds`
    - `sextans_sse_connections{service}`
    - `sextans_tool_call_duration_seconds{service,status,tool}`
    - `sextans_llm_tokens_total{service,model,purpose,kind}`（只记 token 用量与模型名）
    - `sextans_queue_depth{service,queue}`（`handoff_events` 为历史阶段交接流兼容指标，`knowledge_ingest` 为知识入库队列）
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

安装脚本依次执行：校验 `SHA256SUMS` 与 `manifest.json` → 解压并持久安装到安装目录 → 初始化 `.env` → `docker load -i images.tar` → `docker compose -p "$COMPOSE_PROJECT_NAME" up -d --no-build` → 等待全部服务健康（`deploy/offline/healthcheck.py`）。`--dry-run` 只打印将执行的命令。

- 安装目录默认为 `/opt/sextans/<version>`（例如 `/opt/sextans/0.1.0`），可通过 `--install-dir DIR` 或环境变量 `SEXTANS_INSTALL_DIR` 覆盖；需要对该目录有写权限（默认路径通常以 `sudo` 执行）。
- 包内的 `docker-compose.yml` 与 `deploy/` 保留在安装目录中，compose 的相对 bind mount（`deploy/compose/initdb`、`deploy/backup/pgbackrest.conf`、`deploy/monitoring/*`）在容器重建与宿主机重启后仍然存在，pgBackRest WAL 归档可继续工作。不要删除安装目录。
- `<install-dir>/.env` 是稳定的配置文件：首次安装时从 `.env.example` 生成；重复安装到同一目录时保留已有配置值，只把 `SEXTANS_VERSION` 更新为当前版本。后续的 `docker compose`、备份/恢复与升级脚本请在安装目录下执行（`cd /opt/sextans/<version>`），并显式设置 `COMPOSE_PROJECT_NAME`。演练或多实例部署必须为每个项目配置独立容器、网络、数据卷、端口和子网。
- **安装到新的版本目录不会自动继承旧 `.env`**。默认安装路径 `/opt/sextans/<version>` 随版本变化；`install.sh` 在新目录只会从包内 `.env.example` 生成开发默认值的 `.env`，旧版本目录的 `.env`、数据卷与数据都不会自动迁移。推荐在旧安装目录中按「升级与回滚」执行 `upgrade.sh` 原地升级；确需切换到新版本目录时，按以下安全步骤迁移配置：
  1. 先在旧目录完成全量备份并停止旧栈写入；确认新目录使用与旧目录相同的 `COMPOSE_PROJECT_NAME` 才会复用同一组数据卷、网络与端口。旧栈未停止前不要在新目录对同一项目启动服务。
  2. 创建新目录并复制旧生产配置：`install -d -m 750 /opt/sextans/<new>`，`install -m 600 /opt/sextans/<old>/.env /opt/sextans/<new>/.env`。禁止把包内 `.env.example` 直接当作生产 `.env` 使用，也不要改成 `DJANGO_DEBUG=true` 或 `ALLOW_DEV_DEFAULTS=true`（保持两者为 `false`）；保留真实密钥与已替换的 PostgreSQL / MinIO 凭据。
  3. 对照新包的 `docker-compose.yml` 与 `.env.example` 检查新增配置键（如 `TRUSTED_PROXY_CIDRS`、`COMPOSE_SUBNET`、`RATE_LIMIT_*`），把需要的键和值补进新 `.env`。
  4. 执行 `install.sh --package <新包> --install-dir /opt/sextans/<new>`：安装脚本保留已有 `.env` 值，只更新 `SEXTANS_VERSION`，随后使用新版本的 compose 启动同一项目。

非开发部署请在 `<install-dir>/.env` 中设置 `DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false`、真实的 `DJANGO_SECRET_KEY`、`INTERNAL_JWT_SECRET`，并关闭 `SEED_DEMO`；同时替换默认的 PostgreSQL 与 MinIO 凭据（见上文「凭据与 .env 配置」）。

## 初始化租户与管理员账号

关闭 `SEED_DEMO` 后不会自动创建演示租户与账号。首次部署或需要新建租户时，在安装目录下通过控制面容器执行 `create_tenant_admin` 管理命令，一次创建处于 `active` 状态的租户和该租户的初始 `admin` 账号：

```bash
docker compose -p "$COMPOSE_PROJECT_NAME" exec control-plane python manage.py create_tenant_admin \
  --tenant-name "示例电池材料有限公司" \
  --tenant-slug acme \
  --username admin \
  --email admin@example.com \
  --display-name "管理员"
```

- 租户 slug 全局唯一，用户名全局唯一且不区分大小写；重复时命令失败且不会留下半成品记录。
- 密码可通过 `--password` 传入，或在交互终端中按提示输入并确认；也可通过环境变量 `SEXTANS_ADMIN_PASSWORD` 提供，适用于脚本化部署（例如 `docker compose -p "$COMPOSE_PROJECT_NAME" exec -e SEXTANS_ADMIN_PASSWORD=... control-plane python manage.py create_tenant_admin ...`），避免把密码留在 shell 历史中。
- 创建完成后即可使用该管理员账号在登录页登录。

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

`restore.sh` 在停止任何服务前先校验目标时间格式与 pgBackRest 备份（`restore_validation.py`）；随后停止全部应用服务（含 `control-plane-celery-worker`）、PostgreSQL 与 Redis，把 `pgdata` 与 Redis 数据快照到 `SNAPSHOT_PARENT/<时间戳>`（默认 `./restore-snapshots/<时间戳>`），执行 manifest 指定的精确 backup label 执行 `pgbackrest --delta restore`，等待 PostgreSQL 就绪（有超时）后清空 Redis 中的过期 Streams/队列状态并恢复 MinIO，再重启全栈并等待健康检查。若恢复失败、PostgreSQL/Redis 未在超时内就绪、MinIO 恢复或健康检查失败，会从快照恢复 `pgdata` 与 Redis 并重启原栈。`backup.sh` 与 WAL 归档均以 `postgres` 用户运行 `pgbackrest`，避免备份仓库目录属主冲突。

恢复演练步骤与验收标准见 [`deploy/backup/restore-drill.md`](backup/restore-drill.md)。不内置异地备份，客户可将 `BACKUP_DIR` 与 `pgbackrest-repo` 同步到指定存储。

最终合并树在独立项目上的离线构建、安装、真实备份恢复、继续消费与真实 E2E 联合验收可执行 `./deploy/acceptance/run_final_tree_acceptance.sh`（`--dry-run` 仅打印隔离计划；默认拒绝共享 `sextans` 项目与共享卷，不自动删除隔离栈）。步骤与清理方式见 [`deploy/backup/restore-drill.md`](backup/restore-drill.md) 的“最终树隔离验收脚本”。

## 升级与回滚

版本号遵循语义化版本（`VERSION` 文件），每次发布在 `CHANGELOG.md` 记录条目。迁移通常只做向后兼容变更（先加列/双写、再切换、后删列），因此这类发布的回滚只需切回上一版镜像，无需 down migration；#115 的会话模型切换属于例外，必须遵循下方「统一研发任务升级与回滚」。以下命令在安装目录（默认 `/opt/sextans/<version>`，见「离线交付包」）下执行；安装目录中的 bind mount 目标与 `.env` 会持续保留。

```bash
# 升级到新离线包
./deploy/upgrade/upgrade.sh --package sextans-offline-0.2.0.tar.gz

# 回滚到上一版离线包
./deploy/upgrade/rollback.sh --package sextans-offline-0.1.0.tar.gz
```

`upgrade.sh` 步骤：

1. 校验目标版本大于当前 `VERSION` 且包内 `CHANGELOG.md` 有对应条目，校验离线包 manifest；任一步失败都不会改动安装目录、`.env` 或运行中的服务。
2. 全量备份（`deploy/backup/backup.sh --type full`）。
3. `docker load -i images.tar` 加载新镜像。
4. 在迁移与重启前，把已校验包中的部署定义同步到安装目录：`docker-compose.yml`、`deploy/`（nginx、initdb、pgBackRest 配置、entrypoint 等 bind mount 文件）、`VERSION`、`CHANGELOG.md`、`README.md`、`.env.example`。同步先写入安装目录内的临时目录并逐个校验 SHA256，再原子替换；旧部署定义保存在 `<install-dir>/.sextans-previous-deploy/`。`.env` 不会被包覆盖，生产值保持不变，只按现有规则更新 `SEXTANS_VERSION`；安装目录缺少 `.env` 时拒绝继续，避免回退到开发默认值。
5. 之后所有步骤（initdb SQL、数据库迁移、健康检查、operations preflight、冒烟）都使用同步后的 compose 与部署文件：控制面 `python manage.py migrate`（default + session），随后各 MCP 服务 `alembic upgrade head`（compound-library、molecule-properties、knowledge、formulation-rules、experiment-templates、memory）。
6. 按依赖顺序滚动重启应用服务（MCP → agent-runtime → control-plane → worker → web；基础设施保持运行）。
7. 等待全部服务健康（`deploy/offline/healthcheck.py`）。
8. 冒烟验证（`deploy/upgrade/smoke.sh`：web `/healthz` `/readyz` `/`、控制面 `/metrics`）。

失败与恢复：

- manifest/校验失败、`.env` 缺失或复制/替换失败时脚本以非零退出并打印 `package verification failed` 或 `deploy sync failed`，已安装的部署定义、`.env` 与运行中服务保持原样（同步失败会回滚已移动的文件，不留下半套配置）。
- 同步成功后若迁移、服务启动、健康检查或冒烟失败，脚本明确报告 deployment definitions 已被替换为目标版本；安装目录保持目标版本的全套定义（不会静默混用新旧 compose），并给出恢复路径：重跑 `upgrade.sh`、用上一版离线包运行 `rollback.sh`，或需要回退数据时使用 `deploy/backup/restore.sh --target-time <ISO8601>`。旧部署定义仍保存在 `<install-dir>/.sextans-previous-deploy/`。
- 升级完成后 `SEXTANS_VERSION=<新版本>` 已自动写入 `<install-dir>/.env`，无需手工修改；后续 `docker compose` 命令在安装目录执行并显式设置 `COMPOSE_PROJECT_NAME`。

`rollback.sh --package <上一版离线包>` 先校验包 manifest，加载上一版镜像，并在重启前把该包的 `docker-compose.yml`、`deploy/` 与版本元数据同步回安装目录，同时把 `.env` 中的 `SEXTANS_VERSION` 改回上一版：镜像与部署配置始终属于同一匹配版本，不会把新版本 compose、nginx/initdb/pgBackRest 配置留给旧镜像。脚本按逆序重启应用服务、做健康检查与冒烟验证，不执行 down migration，也不修改数据卷。回滚中途失败时同样给出恢复路径，并把回滚前（较新版本）的定义保存在 `<install-dir>/.sextans-previous-deploy/`。若新版本迁移不兼容、数据需要回退，使用 `deploy/backup/restore.sh --target-time ...` 做 PITR。首版不做蓝绿/灰度。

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
cd "<install-dir>" && ./deploy/upgrade/upgrade.sh --package /path/to/sextans-offline-<version>.tar.gz
```

真实 Docker 升级与回滚演练步骤及最近一次记录见 [`deploy/upgrade/upgrade-drill.md`](upgrade/upgrade-drill.md)。

## 统一研发任务升级与回滚

#115 只修改控制面 `session` 数据库。`session_db.0016_research_task_kind` 增加会话 `kind`、允许新任务 `stage=NULL`，并把已有行全部标识为 `legacy_stage`；`0017_artifact_revision` 为产物增加依据、正数版本号和前版指针，历史产物初始版本为 `1`。迁移不改写旧 ID、消息、父子关系、阶段、已确认交接文档或产物 payload。

### 升级

1. 先完成可恢复的数据库备份，并记录当前版本与迁移状态。备份与 PITR 操作沿用本文前述 `backup/` 流程。
2. 停止 `control-plane`、`control-plane-consumer`、`control-plane-outbox-relay` 与 `agent-runtime` 的写入流量。不要只停 Web 后继续消费迟到事件。
3. 使用新版本镜像执行 `python manage.py migrate`，确认 `default` 与 `session` 两个数据库均完成；不需要 MCP 数据库迁移。
4. 部署新版 runtime、控制面、consumer 与 Web，再恢复流量。
5. 验证空 body 的研发任务创建、同一 `session_id` 连续消息、产物新版本及历史阶段会话只读。历史 `kind=legacy_stage` 与 `history_completeness=not_declared` 应原样可见。

仓库中的 `test_research_task_migration.py` 在独立 PostgreSQL 数据库执行空库升级/回滚/再升级，以及从 `0015_interrupt_resume` 写入含分子、配方、材料、分叉交接、消息和产物的非空库后执行同样的往返。它验证的是 `0015 ↔ 0016 ↔ 0017` 的数据库行为，不是生产部署或备份恢复演练。

### 回滚

- **尚未创建任何 `research_task`，且尚无修订产物**：停写后，先部署仍能识别旧响应的客户端，再执行 `python manage.py migrate session_db 0015_interrupt_resume --database=session`，最后恢复旧版控制面、runtime 与 worker。执行前必须由运维核对没有新任务或 `revision > 1` 的数据。
- **已经创建 `research_task` 或修订产物**：不要直接降级数据库或让旧版代码接管。`0016` 会删除新任务所依赖的 `kind` 列，`0017` 会删除版本链，旧代码也不能理解 `stage=NULL`。保持停写，使用升级前备份做 PITR/恢复；恢复后只启动与该备份匹配的旧版服务，并核对备份时间点之后写入的处置。
- 回滚不会恢复升级前不存在的原始运行轨迹，也不应把消息表或 Redis 副本当作完整档案。Redis/进程内 checkpoint 的兼容性与备份恢复不在本迁移测试的验证范围，回滚前应按部署环境另行处理。

## 热点笔记与记忆 MCP

- `memory` 使用独立 `mcp_memory` schema 与数据库角色；角色仅能修改自己的热点投影，读取 `identity.user` 与 `session.session` 以执行真实用户、租户、研发任务权限判断，无身份、主会话、产物或原始档案写权限。
- 主助手只能显式调用 `memory_hot_note_read`、`memory_hot_note_update` 与 `memory_hot_note_history`。热点内容不进入系统提示，不自动召回、总结或注入；`retrieval_manual` 中的 SQL 只是不可执行笔记文本。
- 更新必须携带 `expected_version`，冲突返回 `VERSION_CONFLICT` 与当前版本。版本与 `memory.hot_note.updated` 事件同一 PostgreSQL 事务追加，历史不可修改；Redis 仅负责 SSE 传输和重放，记忆服务故障不影响原始档案。
- 控制面 `GET /api/sessions/<id>/hot-note` 与 `/history` 只读展示 Agent 摘要，权限复用研发任务访问策略。
