# Changelog

All notable changes to Sextans are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Upgrades only make backward-compatible database changes (add column / dual write,
switch reads, drop later), so rolling back to the previous image package does not
require down migrations.

## [0.7.0] - 2027-01-02

### Added

- 管理员独立管理端：新增独立前端应用 `apps/admin`（Vite + React 19 + TypeScript，自带路由、页面与构建产物）与由控制面管理 API 生成的客户端包 `packages/admin-api-client`，工作台不再内置管理页面。管理端使用独立的管理员账号表 `admin_account`（独立用户名空间、口令策略与登录锁定，不是工作台用户，也没有工作台角色），登录走 `/api/admin/login`、`/api/admin/logout`、`/api/admin/me`，使用独立会话 cookie `admin_sessionid`；管理端会话访问工作台接口被拒绝，工作台会话访问管理端接口也被拒绝。部署新增 `deploy/compose/nginx/admin.conf` 与 Compose 服务 `admin`（`ADMIN_HOST_PORT` 默认 `8081`，`edge` 网络静态地址 `ADMIN_EDGE_IP` 默认 `172.28.0.3`）（#238）。
- 首个管理员一次性 setup 口令引导：没有管理员账号时管理端显示引导页，提交控制面启动日志打印的一次性口令创建首个管理员账号；可用 `ADMIN_SETUP_TOKEN` 预先指定口令（不少于 16 字符），否则启动时用安全随机数生成并持久化在 `admin_setup` 表（重启后沿用）。口令校验有限流与失败锁定，并发提交只会创建一个管理员；首个管理员创建后引导永久关闭，后续请求返回「已初始化」（409）。新增管理命令 `admin_setup_token` 查看当前口令，控制面入口脚本启动时自动执行（#238）。
- 管理端企业文档录入与文档管理：支持单份文档（PDF、Word、Excel、HTML、Markdown）与压缩包（`.zip`、`.tar.gz`、`.tgz`，只解压一层，拒绝嵌套压缩包、路径穿越与符号链接）批量录入语料，新语料 `source_type` 固定为 `internal_report`；按整包大小、解压总量、文件数、单文件大小与压缩比设限（`ADMIN_ARCHIVE_*` / `ADMIN_DOCUMENT_MAX_BYTES`）。文档列表显示状态（待解析 / 已索引 / 失败 / 已下架）、失败原因与来源，支持重试失败文档（重新置为待解析并入队）与下架文档（标记 `archived`，不再参与检索，保留原始文件与切分记录）。录入经 control-plane 管理 API（`/api/admin/tenants`、`/api/admin/corpora`、`/api/admin/documents`、`/api/admin/documents/<id>/retry`、`/api/admin/documents/<id>/unpublish`）转发到 knowledge 服务内部 HTTP 接口（`/internal/corpora`、`/internal/documents`，内部 JWT scope `knowledge:ingest`），控制面不直连 knowledge 数据库（#238）。
- 管理端只读审计日志页：`GET /api/admin/audit-logs` 改由管理端会话授权，支持按动作、资源类型、资源 id、结果与时间范围筛选并分页；工作台用户（包括原 `admin` 角色）被拒绝（#238）。
- 用户级上下文压缩设置：新增 `user_compaction_setting` 表与 `GET`/`PUT /api/compaction-settings`，每个用户一份设置（压缩阈值 `trigger_fraction` 与保留比例 `tail_fraction`，校验 `0 < 保留比例 < 压缩阈值 ≤ 100%`），适用于该用户名下全部研发任务；agent-runtime 在每次模型调用前经内部接口（scope `runtime:compaction-settings`）读取并短时缓存，读取失败回退默认 `0.70` / `0.20` 并记警告，不阻塞模型调用（#238）。
- 上下文用量上报与上下文面板「上下文用量与压缩」块：runtime 在每次模型调用前经内部接口（scope `runtime:context-usage`）上报完整组装提示词的 token 估算（含只读记忆块、工具 schema、消息历史与目标指令前缀），控制面记录并以 SSE 事件 `context.usage.updated` 推送（契约新增 `ContextUsageData` 与 JSON Schema）；上下文面板新增用量进度条、压缩阈值线、保留比例标记与两个可编辑字段，输入预算与上下文窗口只读展示（#238）。
- 自主目标终态收尾协作者：目标取消或完成时统一收尾名下全部非终态协作者（已创建、等待中、执行中）——已启动的向 runtime 发出取消请求，排队未派发的待投递任务标记为已处理，活跃名额立即释放；完成目标不再因队友待处理的人工确认而拒绝结案，收尾同时作废该协作者尚未投递的队友恢复请求（#262、#256）。
- 目标恢复后自动消费暂停期间到达的人工确认与计算结果；退避到期后由每秒周期派发自动重试，重试次数耗尽后清除退避状态并暂停目标并给出说明（#262、#256）。
- 目标条展示重试状态：目标视图新增 `retry_in_seconds` 与 `retry_attempt`，工作台目标条显示「第 N 次重试 · 剩余 M 秒」（#262、#256）。

### Changed

- 工作台角色收缩为 `member` 与 `viewer`：删除登录、OIDC、会话可见范围、协作写入、身份读写与演示种子中的 `admin` 分支；迁移 `0005` 把既有 `admin` 用户改写为 `member`。`seed_demo` 只创建 `demo`（member）与 `viewer`（viewer），不再创建 `admin/admin1234`；`create_tenant_admin` 改为创建租户与管理端管理员账号（不占用工作台角色）；交付验收与冒烟脚本改用 `demo` 账号（#238）。
- 知识库文档录入路径：不再提供导入与下架 CLI，录入、重试与下架统一走管理端 → control-plane 管理 API → knowledge 内部 HTTP 接口 → 既有 `knowledge-ingest` worker 异步解析、切分、嵌入与索引（#238）。
- 自主目标完成证据校验只把主助手的人工确认视为阻塞：队友的人工确认属于其自身运行，随目标收尾作废；取消/完成目标后队友的迟到回报不再改写团队看板也不唤醒已取消目标；已取消队友的终态事件投影到团队看板；目标重试退避截止时间改用可注入的 `application.clock` 时间源（#262）。
- 部署定义：`docker-compose.yml` 新增 `admin` 服务（镜像 `sextans-admin:${SEXTANS_VERSION}`，依赖 control-plane 健康），`TRUSTED_PROXY_CIDRS` 默认推导为 `<WEB_EDGE_IP>/32,<ADMIN_EDGE_IP>/32`；control-plane 读取与 agent-runtime 相同的 `CONTEXT_WINDOW_TOKENS`、`LLM_MAX_OUTPUT_TOKENS`、`CONTEXT_MAX_TOKENS` 用于只读展示输入预算与上下文窗口；knowledge 服务与 control-plane 新增 `KNOWLEDGE_INGEST_SCOPE`，control-plane 新增 `KNOWLEDGE_INTERNAL_URL` 与 `ADMIN_*` 上传/压缩包上限；离线包 `BUILT_IMAGES` 新增 `sextans-admin:${SEXTANS_VERSION}`，安装、升级与回滚脚本把 `admin` 纳入滚动重启与 `--force-recreate` 顺序并导出生效的 `ADMIN_EDGE_IP`（#238）。
- 客户端与检查：`make api-client` 同时生成 `packages/api-client` 与 `packages/admin-api-client`；`make lint-app`、`make test-app` 与 CI 的 `web` job 覆盖管理端应用与管理端客户端（#238）。

### Removed

- knowledge 服务的 `knowledge-import` 与 `knowledge-archive` CLI 及对应模块与入口；保留 `knowledge-purge` 运维 CLI（#238）。
- 工作台的 `admin` 角色及其全部权限分支、工作台审计日志入口，以及演示账号 `admin/admin1234`；`TeammateRunRequest` 契约的 `role` 不再接受 `admin`（#238）。

### Fixed

- 修复目标重试次数耗尽后仍残留退避状态的问题：耗尽后清除 `retry_at` 与 `retries` 并暂停目标（#262）。
- 修复人工确认暂缓收据的消费判定过宽的问题：只有目标门禁（暂停、阻塞或重试退避）可以保持暂缓，恢复后由周期派发消费（#262）。
- 修复队友待处理的人工确认阻塞已完成目标结案的问题（#262）。
- 修复上下文用量统计遗漏组装后目标指令前缀的问题（#238）。

### Upgrade notes

- 数据库迁移：控制面 `identity_db` 新增 `0004_usercompactionsetting`（`user_compaction_setting`）与 `0005_adminaccount_adminsetup_remove_user_user_role_valid_and_more`（创建 `admin_account`、`admin_setup`，把既有 `user.role='admin'` 改写为 `member` 并把角色约束收紧为 `member` / `viewer`）；`session_db` 新增 `0002_teammate_retired_by_goal`（`teammate.retired_by_goal`）。`upgrade.sh` 仍先对 `default` 与 `session` 数据库执行控制面 `python manage.py migrate` 再滚动重启，无需手工 SQL，也不要跳过迁移直接启动新镜像。
- 新增 Compose 服务 `admin` 与 nginx 配置 `deploy/compose/nginx/admin.conf`：镜像 `sextans-admin:${SEXTANS_VERSION}`，入口 `http://127.0.0.1:8081`（`ADMIN_HOST_PORT` 默认 `8081`），`edge` 网络静态地址 `ADMIN_EDGE_IP` 默认 `172.28.0.3`。`ADMIN_EDGE_IP` 须位于 `COMPOSE_SUBNET` 内、`COMPOSE_IP_RANGE` 之外且不同于 `WEB_EDGE_IP`；`TRUSTED_PROXY_CIDRS` 默认改为 `<WEB_EDGE_IP>/32,<ADMIN_EDGE_IP>/32`（默认 `172.28.0.2/32,172.28.0.3/32`），若既有 `.env` 手工写过只含工作台 nginx 的旧值须补入管理端 nginx 地址。新增 `admin` 的静态地址会被 `upgrade.sh` / `rollback.sh` 判为拓扑变化，按既有流程 `down --remove-orphans` 重建 `edge` 网络并依次 `--force-recreate web` 与 `--force-recreate admin`（短暂停服，数据卷保留）。
- 离线包与镜像：`build_package.sh` 的 `BUILT_IMAGES` 新增 `sextans-admin:${SEXTANS_VERSION}`，构建机须先构建管理端镜像，离线包与 `manifest.json` 的镜像清单随之为 14 个内置镜像。
- 新增环境变量：`ADMIN_HOST_PORT`、`ADMIN_EDGE_IP`、`ADMIN_SETUP_TOKEN`、`KNOWLEDGE_INTERNAL_URL`、`KNOWLEDGE_INGEST_SCOPE`、`ADMIN_DOCUMENT_MAX_BYTES`、`ADMIN_ARCHIVE_MAX_BYTES`、`ADMIN_ARCHIVE_MAX_EXTRACTED_BYTES`、`ADMIN_ARCHIVE_MAX_FILES`、`ADMIN_ARCHIVE_MAX_FILE_BYTES`、`ADMIN_ARCHIVE_MAX_COMPRESSION_RATIO`。`.env` 不会被包覆盖，须对照同步后的 `.env.example` 手工补入。control-plane 现在也读取 `CONTEXT_WINDOW_TOKENS`、`LLM_MAX_OUTPUT_TOKENS`、`CONTEXT_MAX_TOKENS`（默认 `32000` / `8000` / `24000`，须满足输入预算加输出预留不超过上下文窗口），与 agent-runtime 共用同一组变量与默认值；上下文面板只读展示的输入预算与窗口即来自这三个变量。
- 管理员账号与引导：升级后原有工作台 `admin` 用户已变为 `member`，不再拥有管理权限。首个管理员可通过管理端引导页创建（口令取自控制面启动日志「管理员引导一次性 setup 口令」，或 `docker compose -p <project> exec control-plane python manage.py admin_setup_token`，也可预先设置 `ADMIN_SETUP_TOKEN`），或用 `create_tenant_admin` 管理命令创建（现创建的是管理端管理员账号）；演示种子不再提供 `admin/admin1234`。
- 管理端入口与授权：`GET /api/admin/audit-logs` 改由管理端会话授权，工作台用户会被拒绝；管理端使用独立会话 cookie `admin_sessionid`，管理员账号不能登录工作台。
- 运维 CLI：`knowledge-import` 与 `knowledge-archive` 已删除，文档录入、重试与下架改在管理端完成；`knowledge-purge` 保留。
- 回滚：新增表与列对 `0.6.0` 镜像无害且回滚不执行 down migration，但迁移 `0005` 把原 `admin` 用户改写为 `member` 的数据变更不会随回滚恢复，需要原角色时请手工改回；旧镜像也不会使用管理端相关表。

## [0.6.0] - 2027-01-02

### Added

- agent-runtime 内建 log-first 记忆核心。新增 runtime 自有 `runtime_memory` schema 与记忆卡片表（`key`、`kind`、`value`、必填 `refs`、`tags`、`pinned`、`active` / `superseded` / `tombstoned`、`superseded_by` / `valid_to`、`idempotency_key`、作者与 `content_sha256`），并提供 `memory_search`、`memory_read`、`memory_query`、`memory_write`、`memory_forget` 五个 session-scoped 工具：写入必须引用当前会话可见的完整原始运行记录（缺失或悬空即拒绝），同 key 再写把旧卡片标为 superseded 而不删除，`memory_forget` 写墓碑后不再检索、返回或注入；旧 11 个记忆 MCP 工具移除（#230）。
- L0 只读注入改为 active 且 pinned 的记忆卡片：按 kind 再按 key 排序，渲染为 system 块最前面的 `<memory_l0>` 块并标注只读来源与快照版本；`MEMORY_L0_MAX_TOKENS`（默认 2000）预算在写入时校验，pinned 卡片超预算的 `memory_write` 被拒绝而不是在注入时截断；读取或解析失败时 fail-open 省略整块（#231）。
- 上下文面板改经 agent-runtime internal API（`runtime:memory_cards` scope）读取记忆卡片，控制面提供 `GET /api/sessions/<session_id>/memory-cards`；记忆事件改为 `memory.card.written` / `memory.card.tombstoned`，建议与忽略事件保留为 `memory.card.suggested` / `memory.card.decided`（#232）。
- 每个 MCP 服务拥有独立 PostgreSQL 数据库与登录角色：`knowledge`、`compound-library`、`molecule-properties`、`formulation-rules`、`experiment-templates`、`numerics`、`planning` 分别使用 `sextans_mcp_<name>` 与 `mcp_<name>`，Alembic 以 owner 角色在自己数据库的 `public` schema 上迁移；新增幂等的 `deploy/compose/initdb/04-mcp-databases.sql`（建库建角色、撤销 `PUBLIC` 连接、只授予 owner `CONNECT`；`vector` 只建在 `sextans_mcp_knowledge`，`pg_trgm` 建在 `sextans`），`install.sh` / `upgrade.sh` / `restore.sh` 在迁移前重放 `03` 与 `04`（#236）。
- 数据库边界守卫测试 `tests/test_database_boundary_guard.py`（随 `make test-app` 运行）扫描 MCP 迁移、部署 SQL 与 compose / 连接配置，出现跨 schema 的 view / GRANT / FK / schema 限定引用，或 MCP 连接配置指向非自身 database 即失败并给出路径；`deploy/offline/tests/test_mcp_owned_databases.py` 在全新集群上验证独立数据库 / 角色、连接隔离、最小权限与 owner 迁移（#237）。
- 新增 ADR-0020（MCP 自有数据库）、ADR-0021（runtime 内 log-first 记忆核心）、ADR-0022（移除遗留阶段会话与交接架构）、ADR-0023（移除数值运行 id 证据门），并修订 ADR-0001、0002、0007、0009、0014、0017；另记录 ADR-0024（管理员独立管理端，含首个管理员一次性 setup 口令）与 ADR-0025（用户级上下文压缩设置）的设计决策（#247、#248、#250）。

### Changed

- 实验规划报告不再做数值任务 id 核验：契约删除 `ExperimentPlanningReportPayload.run_refs`、`QuotedMetric.run_id` / `tool_call_id` 与 `RunReference`；planning MCP 的 `submit_experiment_planning_report` 只做结构与非有限数预检并保存发布，删除 `validate_experiment_planning_report`、`get_validation_report`、run-log 仓库与核验策略；runtime 删除 `NumericalPlanReferenceRule` 与 `NumericalTeamTaskCompletionRule` 及其证据加载源（`solve_model` 的异步等待与 `pending_waits` 不变）；控制面 `experiment_planning_report` 不再走权威核验，按普通产物转发与落库；数值类团队任务标完成不再要求计算 id 或报告 id；`molecule_candidates` / `formulation_candidates` 等其他域产物的权威核验保持不变（#234、#235）。
- 彻底清除 3-loops 阶段会话 / 交接遗留：control-plane 删除 handoff 应用模块、仓库、六个 HTTP 路由与视图、`HANDOFF_*` 审计动作与 `handoff_payload` 脱敏、`handoff_document` 与 handoff 专用 `outbox_event` 表、outbox relay 容器与 `handoff:events` 流；`session` 表删除 `stage`、`handoff_id`、`legacy_stage`，会话类型固定为 `research_task`；agent-runtime 删除 handoff consumer / draft / 路由与 `runtime:handoff_draft` scope，删除 graph 的 stage / handoff 状态与阶段分支；契约删除 stage / handoff 类型与对应 JSON Schema；web 删除 Handoff 对话框、历史交接读取、stage 标签与 `legacy_stage` 分支；删除 `packages/evals` 整套与 Make / CI 的 evals 目标；`seed_demo` 只建演示租户与账号（#227、#228、#229）。
- control-plane `session` 迁移链重写为干净基线 `session_db.0001_initial`：空库执行一次迁移即得到只含研发任务的 schema（#227）。
- 手机号脱敏正则收紧为字母数字边界之外才算号码：SHA-256 digest、UUID 中的数字串不再被误判为手机号，独立号码与紧邻标点 / 引号的号码仍被脱敏（#250）。

### Removed

- `services/mcp/memory` 服务与容器、`mcp:memory` scope、`mcp_memory` schema 及旧记忆工具（`memory_hot_note_*`、`memory_index_*`、`memory_raw_record_read`、`memory_archive_*`）；控制面与 runtime 不再直读 `mcp_memory.*`（#233）。
- `mcp_planning_read` 角色及其 `session.tool_call` 授权，以及全部跨 schema 视图、GRANT 与直接 SQL（含 `mcp_memory.raw_archive_canonical_scoped` 与 `mcp_memory`、`session`、`identity` 之间的互授）；runtime 的 `session.tool_call` 与 `session.artifact` SELECT 授权一并回收（#236、#237）。
- 环境变量 `HANDOFF_STREAM`、`HANDOFF_DRAFT_MAX_TOKENS`、`HANDOFF_CONSUMER_*`、`MCP_MEMORY_URL`、`MCP_MEMORY_SCOPE`、`MCP_MEMORY_DB_USER` / `MCP_MEMORY_DB_PASSWORD`、`MEMORY_ARCHIVE_SEARCH_MODE`；`.env.example` 改为新增 `MEMORY_L0_MAX_TOKENS`（#231、#233）。

### Upgrade notes

- 破坏性版本，产品未上线，不写兼容迁移也不搬迁旧数据；`0.5.0` 及更早的数据库不能原地升级。`session` 迁移链已重写为单一基线 `session_db.0001_initial`（旧 revision 不再存在），MCP 数据也从共享 `sextans` 的 `mcp_*` schema 改为每个服务独立的 `sextans_mcp_*` 数据库。升级须按新拓扑重建全部数据库：以空 `pgdata` 启动（或新建空库）让 initdb 执行 `01-schemas.sql`、`03-existing-database-provisioning.sql` 与 `04-mcp-databases.sql`，再跑控制面 `python manage.py migrate`（`default` + `session`）与 7 个 MCP 服务的 `alembic upgrade head`；`runtime_memory` 的卡片表、视图与账本由 agent-runtime 启动时自建迁移。`upgrade.sh` 仍会自动同步部署定义并在迁移前重放 `03` 与 `04`，但不会把旧库改造成新拓扑；旧 `mcp_*` / `mcp_memory` schema 里的数据、旧记忆、旧交接文档与旧规划报告直接丢弃（决策见 ADR-0020 / ADR-0022 / ADR-0023）。
- 部署定义：`docker-compose.yml` 删除 `memory` 与 `control-plane-outbox-relay` 服务；7 个 MCP 服务与 `knowledge-ingest` 的 `DATABASE_URL` 改为各自独立的 `sextans_mcp_*` 数据库；`postgres` 新增挂载 `deploy/compose/initdb/04-mcp-databases.sql`；`agent-runtime` 新增 `MEMORY_L0_MAX_TOKENS`（默认 2000），删除 `HANDOFF_DRAFT_MAX_TOKENS`、`HANDOFF_CONSUMER_*`、`MCP_MEMORY_URL` 与 `MCP_MEMORY_SCOPE`。`.env` 不会被包覆盖，须对照同步后的 `.env.example` 手工删除已废弃的 `MCP_MEMORY_DB_*`、`MCP_MEMORY_*`、`HANDOFF_*` 与 `MEMORY_ARCHIVE_SEARCH_MODE` 并补入 `MEMORY_L0_MAX_TOKENS`；业务角色口令仍只可使用 URL 非保留字符（`A-Z a-z 0-9 - . _ ~`），详见 [部署与运维手册](deploy/README.md)。
- 备份与恢复：pgBackRest 仍为实例级备份，但恢复范围从单一 `sextans` 数据库扩展到共享 `sextans` 加 7 个 `sextans_mcp_*` 数据库；`install.sh` / `upgrade.sh` / `restore.sh` 在迁移前重放 `03` 与 `04`，在已有数据卷上补建缺失的 MCP 独立数据库。恢复验收与交付冒烟的证据改为记忆卡片接口（`GET /api/sessions/<id>/memory-cards`）与 `memory.card.written` 事件，恢复演练须按新接口重跑。
- 回滚：没有兼容阶段的回退路径，只能停写后从升级前备份做 PITR / 恢复并启动与该备份匹配的旧版服务；被丢弃的记忆、交接与规划报告数据不会随回滚恢复。

## [0.5.0] - 2027-01-01

### Added

- 研发任务主会话支持自主目标。通过输入框或 `/goal` 设置目标后，助手可以跨轮次继续执行，等待计算结果或人工审批，并按要求列出结案证据。用户可以插话、修订、暂停、恢复或取消目标，刷新后仍可查看进度和历史（#210、#219）。
- 主助手与协作者共享可选的累计 Token 预算。预算耗尽、连续空转或重试达到上限时自动暂停，并在工作台说明原因（#216、#217）。

### Upgrade notes

- 升级时执行控制面 `session` 数据库迁移 `0034_goal` 至 `0040_goal_call_accounting`，包含两条 0037 迁移及其合并迁移。同步升级控制面、运行时和工作台。
- 若服务商对成功的调用未返回用量，设有预算的目标会暂停。若始终无法核算，需取消并重新设置目标。

## [0.4.0] - 2026-12-29

### Added

- 数值计算 MCP（`numerics`）：`solve_model` / `get_run_result` 正式求解工具，`SOLVER_BACKEND=worker_pool` 通过内部 `solver-worker` 池执行，操作账本与 Redis Streams 事件唤醒，前台超时转后台 pending 且不终止正式作业（#194、#196、#198）。
- 实验规划 MCP（`planning`）：基于 `session.tool_call` 只读 SQL 与 `PlanVerificationPolicy` 核验实验规划报告，经证据门禁、人工确认、服务端独立 SQL 核验与权威卡片回查后发布 `session.artifact`（#197、#199、#200）。
- `Bash` 草稿代码沙箱：`microsandbox` 与 `gVisor` 双适配器，断网、非 root、只读根、tmpfs 配额与 cgroup 约束，进程树与微虚拟机有界回收；离线包强制收录并校验 `runsc`、gVisor rootfs 与沙箱 OCI 归档三类物料，安装时校验哈希并通过 `msb load` 装载到共享 `MSB_HOME` 缓存（#195）。
- 受控生成式界面方案 A：实验规划报告卡片正文由 `generate_interface` 生成只读数据正文，原生外壳保留状态、核验结论、确认/驳回与 control-plane Word/PDF 导出（#179、#199、#200）。
- 会话 auto mode 门禁层：正式求解前置门禁与数值团队任务完成证据（#201）。
- 会话自动压缩确定性投影与原始档案检索（词法 `bigram` 或可选 `pg_trgm`，`MEMORY_ARCHIVE_SEARCH_MODE`）（#203）。

### Fixed

- CI 测试隔离：控制面、runtime、coverage job 使用非共享宿主端口（PostgreSQL `55432`、Redis `56379`），MCP 测试 harness 读取 `POSTGRES_PORT`，保留测试对共享端口的拒绝断言。
- 0033 团队任务权限测试改为真实重放迁移 `GRANT`，并收紧临时角色清理。
- 修复沙箱宿主同步读取可被 guest 巨型文件触发 OOM 的问题：以 `O_NOFOLLOW | O_NONBLOCK` 打开后 `fstat` 校验并限制读取字节数，收紧 manifest 与路径预算及标准输出上限。

### Upgrade notes

- 数据库迁移：`upgrade.sh` 在同步部署定义后先对 `default` 与 `session` 数据库执行控制面 `python manage.py migrate`，再对各 MCP 服务执行 `alembic upgrade head`。本版本新增控制面 session 迁移 `0030_authoritative_read_grants`、`0031_raw_archive_search`、`0031_numerical_planning_roles`、`0032_raw_archive_search_trgm`、`0032_experiment_planning_report_type`、`0033_team_task_requires_numerical`，memory 迁移 `0003_authoritative_read_grants`、`0004_archive_canonical_sql`，以及新服务 `numerics`（`0001_numerics_schema`、`0002_numerical_run`）与 `planning`（`0001_planning_schema`、`0002_report_tables`）。`MEMORY_ARCHIVE_SEARCH_MODE=pg_trgm` 需要数据库可用 `pg_trgm` 扩展；默认 `bigram` 无需额外扩展。
- 新增 Compose 服务 `numerics`、`planning` 与 `solver-worker`（仅接入内部 `solver-net`）；`upgrade.sh` / `rollback.sh` 的迁移与滚动重启顺序已包含三者。部署定义同步会更新 `docker-compose.yml`，但既有 `.env` 不会被覆盖，须对照同步后的 `.env.example` 手工补入新增变量。
- 新增环境变量：`MCP_NUMERICS_*`、`MCP_PLANNING_*`、`NUMERICS_INTERNAL_URL`、`CONTROL_PLANE_INTERNAL_URL`、`SOLVER_BACKEND`、`SOLVER_MAX_WALLTIME_SECONDS`、`SOLVER_WORKER_TOKEN`（非开发部署须替换默认值）、`SOLVER_WORKER_REPLICAS`、`SOLVER_WORKER_CPUS`、`SOLVER_WORKER_MEM_LIMIT`、`SOLVER_WORKER_PIDS_LIMIT`、`SOLVER_LEASE_SECONDS`、`DRAFT_SANDBOX_PROVIDER`、`DRAFT_SANDBOX_IMAGE`、`KVM_GID`、`DRAFT_GVISOR_RUNSC_PATH`、`DRAFT_GVISOR_RUNSC_SHA256`、`DRAFT_GVISOR_TEMPLATE_ROOTFS`、`DRAFT_GVISOR_BUNDLE_ROOT`、`DRAFT_GVISOR_CGROUP_PARENT`、`COMPACT_TRIGGER_FRACTION`、`COMPACT_TAIL_FRACTION`、`COMPACT_FAILURE_THRESHOLD`、各用途模型覆盖 `*_PROVIDER`/`*_BASE_URL`/`*_API_KEY`/`*_MODEL`、`PRESENTATION_CLASSIFIER_ENABLED`、`PRESENTATION_CLASSIFIER_TIMEOUT_SECONDS` 与 `MEMORY_ARCHIVE_SEARCH_MODE`；其中 `DRAFT_SANDBOX_IMAGE`、`DRAFT_GVISOR_RUNSC_SHA256` 等由 `install.sh` 在安装时写入 `.env`。
- 离线包物料：`build_package.sh` 构建时调用 `deploy/offline/sandbox_materials.py stage`，构建机须通过 `DRAFT_MSB_OCI_ARCHIVE`、`DRAFT_GVISOR_RUNSC`、`DRAFT_GVISOR_TEMPLATE_ROOTFS`（或默认 `deploy/sandbox/dist` 路径）提供三类物料，缺失即失败，不再允许 `bundled=false`。`install.sh` 校验 `sandbox-materials/` 清单、SHA-256 与 `manifest.json`，Linux 上还校验 `msb doctor` 与可用 `/dev/kvm`。
- 草稿沙箱宿主：默认 `DRAFT_SANDBOX_PROVIDER=microsandbox`，macOS 通过 Hypervisor.framework 运行；Linux 主机启用 KVM 微虚拟机须叠加 `-f deploy/compose/docker-compose.kvm.yml` 并设置 `KVM_GID`。选用 `DRAFT_SANDBOX_PROVIDER=gvisor` 时须安装 `deploy/sandbox/apparmor/sextans-draft-sandbox` AppArmor profile 并准备 `/dev/kvm` 与 `sextans-draft` cgroup；缺少 cgroup 控制文件时沙箱 fail-closed 拒绝执行。详见 [部署与运维手册](deploy/README.md)。

## [0.3.2] - 2026-12-28

### Added

- 交接初始化失败后的重试归属与恢复：`Session.last_run_id` 归属校验（迁移 `0028_session_last_run_id`），拒绝重试时发出终态 idle 状态事件，避免会话卡在 `initializing`（#83）。
- 上下文窗口与输入预算拆分、输出预留与保守 token 估算（#88）；交接草稿预算、保留早期结论与 `context_report`（#91）。
- 工具结果在 checkpoint 中完整保存并按上限在构造 prompt 时截断（#105）；MCP 调用整调用截止时间与重放安全重试分类（#107）。
- 恢复快照保留与清理策略 `SNAPSHOT_RETENTION_*`、`.keep` 与 `prune_snapshots.py`（#103）。
- 共享产物数值范围约束与结构化校验错误、不静默丢失的确认/导出错误提示（#100、#102）。
- 管理员口令策略、Argon2id 与安全凭据输入文档（#104）；评测原生 tool calling 路径对照与 `artifact_accuracy` 适用性语义（#98、#99）。
- 安装前 compose 子网/动态范围预检（`subnet_preflight.py`）与 `network_topology.py` 拓扑检测/网络重建（#89、#106）。

### Fixed

- 修复 handoff 首轮失败后无法重试、重复投递初始失败事件误降级已重试会话的问题（#83）。
- 修复上下文裁剪遗留孤儿 tool-call 块、缺失工具调用 ID 回退不唯一、`tool_choice` 未透传与 runtime 等价分支冗余（#90、#92、#110）。
- 修复恢复快照权限兼容、删除前校验与 PITR 演练问题（#87）。
- 修复可信代理链信任边界与 `X-Forwarded-For` 处理（#96）；修正芳香吡咯型 `[nH]` TPSA 贡献值（#101）。
- 修复离线升级/回滚未同步部署定义、compose 网络拓扑升级冲突与直接 `docker compose up` 静态地址冲突，补齐跨 schema 授权迁移与回滚兼容（#89）。
- 固定 CI action 版本并补齐升级 CHANGELOG（#108）。
- 修复默认 `COMPOSE_SUBNET=172.28.0.0/24` 落在标准 Docker daemon 默认地址池时预检误报失败的问题：与 daemon 默认 address pool 的重叠改为 `preflight notice`，仅已有 Docker 网络与宿主路由冲突才失败闭合。

### Upgrade notes

- 数据库迁移：升级脚本在同步部署定义后，先对 `default` 与 `session` 数据库执行控制面 `python manage.py migrate`，再对各 MCP 服务执行 `alembic upgrade head`。`0013`–`0015` 迁移已在 `0.2.0` 发布包中交付，从更早版本升级会按顺序补跑；无需手工 SQL，也不要跳过迁移直接启动新镜像。
- 部署配置同步：本版本的 `upgrade.sh` 与 `rollback.sh` 会自动把新包（或回滚包）中的 `docker-compose.yml`、`deploy/`、`VERSION`、`CHANGELOG.md`、`README.md` 与 `.env.example` 同步到安装目录：先按包内 `manifest.json` 校验 SHA256，暂存校验通过后再原子替换，旧部署定义保存在 `<install-dir>/.sextans-previous-deploy/`；回滚时镜像与部署配置一并切回匹配版本。`.env` 不会被包覆盖，生产值保持不变，只自动更新 `SEXTANS_VERSION`；安装目录缺少 `.env` 时拒绝继续。`0.2.0` 之后新增或调整的环境变量（如 `HANDOFF_STREAM`、`LOG_LEVEL`、`CONTEXT_WINDOW_TOKENS`、`LLM_MAX_OUTPUT_TOKENS`、`TOOL_RESULT_CHECKPOINT_MAX_CHARS`、`TOOL_RESULT_SESSION_MAX_CHARS`、`HANDOFF_DRAFT_MAX_TOKENS`、`MCP_*` 调用预算与 `SNAPSHOT_RETENTION_*` 等）须对照同步后的 `.env.example` 手工补入现有 `.env`；`TRUSTED_PROXY_CIDRS` 默认只信任内置 nginx 地址，如前置外部 L7 负载均衡需显式加入其 CIDR。步骤见 [部署与运维手册](deploy/README.md#升级与回滚)。
- 从尚未包含部署定义同步的旧版本首次升级：安装目录中的旧 `upgrade.sh` 与 `rollback.sh` 不会读取新包内的同步逻辑，须先校验新包并把新包中的 `deploy/upgrade/upgrade.sh`、`deploy/upgrade/rollback.sh`、`deploy/upgrade/deployment_sync.py` 与 `deploy/upgrade/network_topology.py` 一次性更新到安装目录，再执行升级；此后升级与回滚自动同步，无需重复（命令见 [部署与运维手册](deploy/README.md#升级与回滚)）。
- 网络拓扑变化：本版本把固定 IPAM 子网从 `default` 网络移到 `edge`（`${COMPOSE_SUBNET:-172.28.0.0/24}`），并为 `web` 在 `edge` 上指定静态地址 `WEB_EDGE_IP`（默认 `172.28.0.2`）；控制面 `TRUSTED_PROXY_CIDRS` 默认推导为 `<WEB_EDGE_IP>/32`。旧安装已有动态子网的 `<project>_edge` 与占用 `COMPOSE_SUBNET` 的 `<project>_default`，Compose 无法在容器挂载时原地改写网络，直接迁移/滚动重启会卡在半完成状态。`docker-compose.yml` 的 `edge` 网络 IPAM 同时声明 `subnet` 与动态 `ip_range`：`COMPOSE_SUBNET`（默认 `172.28.0.0/24`）与新增的 `COMPOSE_IP_RANGE`（默认 `172.28.0.128/25`，即排除默认静态 `.2` 的上半段），因此直接 `docker compose up`（含 `make up` 与开发流程）由 Compose 自己创建网络时也不会把 `WEB_EDGE_IP` 动态分给其他容器。`COMPOSE_IP_RANGE` 必须位于 `COMPOSE_SUBNET` 内且不包含 `WEB_EDGE_IP`；`subnet_preflight.py` 校验三者并给出可操作的修复值，自定义 `COMPOSE_SUBNET` 时须同时在 `.env` 中设置匹配的 `COMPOSE_IP_RANGE`（安装/升级/回滚不会改写 `.env` 中除 `SEXTANS_VERSION` 外的值，旧的自定义子网安装须手工补入该键，否则预检以明确提示失败闭合），`.env.example` 与 [部署与运维手册](deploy/README.md) 已记录该变量。同时，`postgres` 的 initdb 仅自动挂载并执行建角色/ schema 的 `01-schemas.sql` 与幂等的 `03-existing-database-provisioning.sql`，依赖业务表的 `02-runtime-least-privilege.sql` 仍由安装/升级脚本在迁移后重放，控制面迁移 `0029_runtime_least_privilege_grants` 与 memory 迁移 `0002_memory_index` 的授权段由各自 schema owner 在不新增 Alembic revision 的前提下授予同样的跨 schema 表权限（`mcp_memory` 读取 `identity.user`/`session.session`/`session.raw_archive_record`、`control_plane` 读取 `mcp_memory` 热点与索引表、`agent_runtime` 仅保留 session raw archive 的受控权限；`identity.user` 等缺失时由存在性守卫跳过以支持独立 session 迁移），使仅由 compose 启动的全新数据库也具备完整授权，同时回滚到旧镜像不会遇到未知的 Alembic revision；`agent-runtime` 改为等待 `control-plane` 健康后启动，消除全新数据库上直接 `docker compose up` 因未建表授权或控制面/runtime 依赖成环而失败的问题。
- 网络拓扑变化：`upgrade.sh` 与 `rollback.sh` 在 manifest 校验通过后、备份与加载镜像前，用 `deploy/upgrade/network_topology.py compare` 比较安装目录与目标包的 `docker-compose.yml`（网络、IPAM `subnet` 与 `ip_range`、服务网络归属与静态 `ipv4_address`，按安装目录 `.env` 与当前 shell 环境解析 `COMPOSE_SUBNET`/`COMPOSE_IP_RANGE`/`WEB_EDGE_IP`）；读取或解析失败直接中止且不改动任何内容。检测到拓扑变化时，脚本先用 `subnet_preflight.py --ignore-project-networks` 对目标 `COMPOSE_SUBNET`/`COMPOSE_IP_RANGE`/`WEB_EDGE_IP` 做只读预检，同步部署定义成功后按旧定义执行 `docker compose down --remove-orphans`（不带 `-v`，命名数据卷保留，会有短暂停服），并用 `deploy/upgrade/network_topology.py web-address` 解析静态 `WEB_EDGE_IP`：优先采用显式/声明的 `COMPOSE_IP_RANGE`，否则计算排除该地址的半段，并校验范围位于子网内且不含静态地址（回滚到类似 `0.3.1` 的动态 `web` 旧拓扑时跳过预创建）；脚本导出生效的 `COMPOSE_IP_RANGE` 供后续 compose 调用使用，使插值与预建网络一致。在 `down --remove-orphans` 后用 `docker network create --driver bridge --subnet ... --ip-range ... --label com.docker.compose.project=<project> --label com.docker.compose.network=edge <project>_edge` 预建由 Compose 复用的 `edge` 网络，使所有动态地址都落在静态 `WEB_EDGE_IP` 之外；随后用新 compose 执行 `up -d --no-build --pull never --no-deps postgres redis minio-permissions minio`（`web` 不放入基础设施批次），等待基础设施健康后单独启动 `minio-init`，然后继续数据库迁移（升级）或逆序重启（回滚）；拓扑变化时滚动重启跳过 `web`，结束并待控制面恢复后执行 `--force-recreate web` 启动 `web` 并让 nginx 解析当前控制面上游，再做完整健康检查/冒烟；拓扑无变化时流程与以前相同。全新安装的 `install.sh` 同样在加载镜像后解析 `web-address`、导出生效的 `COMPOSE_IP_RANGE` 并预建匹配的 `edge` 网络；重装时若 `edge` 网络已存在，先用 `network_topology.py check-network-ipam` 校验其 `subnet`/`ip_range` 与目标一致，不一致则以清晰提示失败闭合（告知 `docker network rm` 或对齐 `.env`），随后用 `--no-deps` 先启动 `postgres`、`redis`、`minio-permissions`、`minio`，基础设施健康后单独启动 `minio-init`，迁移完成后 `up -d --no-build --pull never` 启动全部服务，再 `--force-recreate web`。旧安装 `.env` 中若手工设置过旧的 `TRUSTED_PROXY_CIDRS`（如整段 `COMPOSE_SUBNET`），可按新拓扑收紧为 `<WEB_EDGE_IP>/32`（删除该键即使用默认推导值）；若旧 `.env` 自定义了非默认 `COMPOSE_SUBNET`，须同时设置位于该子网内的 `WEB_EDGE_IP` 与匹配的 `COMPOSE_IP_RANGE`（预检会拒绝子网外地址、子网外或不含静态地址约束的动态范围）。
- 备份与恢复：`restore.sh` 在停止任何服务前校验目标时间、pgBackRest 备份与快照磁盘空间（`SNAPSHOT_MIN_FREE_MB`，默认 1024），并把 `pgdata` 与 Redis 快照写入 `SNAPSHOT_PARENT/<时间戳>`（目录 `0700`、归档 `0600`，默认 `./restore-snapshots/<时间戳>`）；归档校验通过后才用于回滚，失败时原样保留 `pgdata` 并保留诊断目录。`backup.sh` 与 WAL 归档以 `postgres` 用户运行 `pgBackRest`，备份写入独立时间戳目录并在 `backups/last-backup.txt` 记录最近一次位置。恢复成功后按保留策略清理旧快照：至少保留最近 `SNAPSHOT_RETENTION_COUNT`（默认 3）个或未超过 `SNAPSHOT_RETENTION_DAYS`（默认 30）天的已完成快照，失败、回滚现场与带 `.keep` 标记的快照不自动清理；可用 `deploy/backup/prune_snapshots.py prune --dry-run` 预演。升级前先按 [备份与恢复](deploy/README.md#备份与恢复) 执行一次全量备份，并在测试环境按 [恢复演练文档](deploy/backup/restore-drill.md) 验证 PITR；演练与恢复须在安装目录执行并使用一致的 `COMPOSE_PROJECT_NAME` 与 `COMPOSE_FILE`。
- 人工步骤：本版本不会迁移已有 `pgdata` 卷中 `initdb` 创建的角色口令，也不会把旧版本目录的 `.env` 复制到新的版本目录；需要修改凭据或在版本目录之间迁移配置时请按 [部署与运维手册](deploy/README.md) 手动处理并保留生产配置。

## [0.3.1] - 2026-12-27

### Upgrade notes

- 无数据库迁移、部署定义或环境变量变更；从 `0.3.0` 升级无需额外步骤。后续已发布的部署配置同步、备份恢复与环境变量调整记录在 `0.3.2` 的 Upgrade notes 段。

### Fixed

- AI review 的 PR-Agent 快审输出在写入 `quick.json` 前按 `Report` 结构校验并核对 receipt；校验失败时把具体错误反馈给模型要求返回修正后的完整 JSON，最多重试 3 次，避免非法输出导致 review job 直接失败。
- `Report` 校验报错文案细化，指明失败的 finding 下标、字段与规则，保持 `ValueError` 异常类型与校验强度不变。
- AI review 工作流为 PR-Agent 容器挂载 `.github/review/model.py`，并新增 `tests/test_quick_review.py` 覆盖快审重试与错误文案。

## [0.3.0] - 2026-12-27

### Added

- 整合 Ordo Agentic Git Flow 模板 v0.4.0：新增 `auto-mode.toml`、`docs/agents/auto-mode.md` 与 `make auto-mode`，把无法由确定性 lint 判定的判断性规则同步为 Claude Code auto mode 的 `autoMode.soft_deny`；`make bootstrap` / `make bootstrap-auto` 一并幂等合并（只追加缺失条目，不删除既有条目）。
- 新增 `make template-manifest` 与模板专用文件清理：模板仓库可按 `.github/template_manifest.json` 重新生成清单并清理与清单完全一致的模板专用 `tests/`、`.env.example`；Sextans 非模板仓库不携带该清单，清理步骤静默跳过且不告警，清单同步检查仅在模板仓库运行。
- 新增 `make review-record` 与 `/review restart`、`/review dismiss` 的维护者命令处理；AI review 工作流拆分为 `prepare`、`review`、`publish` 三个 job，运行模型的审查 job 使用只读 token 且不写 GitHub，写入与发布由受信任脚本统一执行并校验 `TRUSTED_PLAN`。

### Changed

- AI review 工作流改用 `pull_request` 触发，新增按事件负载筛选的并发组：用户发送者、`OWNER`/`MEMBER`/`COLLABORATOR` 关联或 PR 作者重启、精确 `/review restart`、单行 `/review dismiss F...` 进入 PR 组，其余事件进入独立并发组不取消或排队到 PR 组。
- AI review 规则同步：`/review dismiss` 的发现 ID 不区分大小写，`/review restart` 需完整匹配，`record`/`deep_result` 结果记录与校验更新（`ai_review.py`、`.github/workflows/ai-review.yml`、`.github/workflows/git-flow-lint.yml`）。
- `make test-agent` 在无 `tests/` 目录时输出提示并跳过；`bootstrap_repo.py`、`Makefile` 以三方合并方式保留 Sextans 定制，并同步更新 `AGENTS.md`、`README.md`、`docs/agents/git-flow.md` 与治理测试。

## [0.2.0] - 2026-12-27

### Changed

- 统一研发任务主助手：一个研发任务只保留一个持续主会话，分子、配方、文献与实验材料成为可自由组合的活动，不再创建阶段会话或新交接；历史阶段会话、分叉交接与历史产物保持只读可追溯。
- 持久事件与记忆：统一事件信封与任务内顺序、因果、关联；原始运行档案追加保存并 fail-closed；热点笔记、记忆索引与受限只读 SQL 由 Agent 显式维护，不自动召回或全量语义索引。
- 异步协作者、团队任务看板、直接消息与人工确认使用统一事件与幂等语义；确定性领域校验与核验并发布按 ADR-0011 执行。
- 离线部署、备份恢复与运维验收覆盖全量轨迹、热点、索引、团队状态和哈希一致性；最终验收报告作为未入库验收产物单独归档，不发布在仓库中。
- 前端工作台界面清理：统一状态与操作文案为中文明确动作，移除装饰性样式与重复元数据，抽取共享产物卡组件，展示层归一标题分隔符。

### Removed

- 删除客户介绍静态页（`apps/customer-showcase/`）及其 GitHub Pages 发布工作流。
- 停用 Nightly 工作流：不再定时运行全栈集成、完整 E2E 与离线评测报告任务。
- 删除 `sextans-evals publish` 子命令与 `make evals-publish` 目标，离线评测不再发布到 GitHub Release。

### Upgrade notes

- 数据库迁移：本版本新增三个向后兼容的加性迁移 `0013_session_run_claimed_at`（新增可空 `run_claimed_at` 并为运行中会话回填）、`0014_handoff_idempotency_scope_to_session`（交接幂等唯一约束改为按租户与会话限定）与 `0015_interrupt_resume`（新增 `interrupt_resume` 表）。`deploy/upgrade/upgrade.sh` 会先用 `deploy/offline/versioning.py` 校验目标版本大于当前版本且本 CHANGELOG 存在对应条目，再对 `default` 与 `session` 数据库执行 `python manage.py migrate`；无需手工 SQL，也不要跳过迁移直接启动新镜像。
- 部署配置同步：`0.2.0` 的 `docker-compose.yml` 与 `deploy/` 新增或调整了 `TRUSTED_PROXY_CIDRS`、`COMPOSE_SUBNET`、`RUN_TIMEOUT_SECONDS`、`SESSION_RUN_LEASE_SECONDS`、`RATE_LIMIT_READ`/`RATE_LIMIT_WRITE`、OIDC 透传及 PostgreSQL/MinIO 凭据变量。从 `0.1.0` 升级到 `0.2.0` 时，须人工将 `0.2.0` 包里的 `docker-compose.yml`、`deploy/` 与 `.env.example` 对照同步到安装目录，并保留现有 `.env` 的生产值（尤其是 `TRUSTED_PROXY_CIDRS`：缺失时控制面会把所有客户端识别为 nginx 地址并共享同一个登录限流桶）。后续版本的部署定义同步行为见 `0.3.2` 升级说明与 [部署与运维手册](deploy/README.md#升级与回滚)。
- 备份与恢复：`backup.sh` 与 WAL 归档改为以 `postgres` 用户运行 `pgBackRest`；备份每次写入独立时间戳目录并在 `backups/last-backup.txt` 记录最近一次位置，不再复用共享 `latest` 目录。`restore.sh` 在停止任何服务前校验目标时间与 pgBackRest 备份，并把 `pgdata` 与 Redis 快照到 `SNAPSHOT_PARENT/<时间戳>`，失败时从快照回退。升级前先按 [备份与恢复](deploy/README.md#备份与恢复) 执行一次全量备份，并在测试环境按 [恢复演练文档](deploy/backup/restore-drill.md) 验证 PITR；演练与恢复须在安装目录执行并使用一致的 `COMPOSE_PROJECT_NAME` 与 `COMPOSE_FILE`。
- 人工步骤：本版本不会迁移已有 `pgdata` 卷中 `initdb` 创建的角色口令，也不会把旧版本目录的 `.env` 复制到新的版本目录；需要修改凭据或在版本目录之间迁移配置时请按 [部署与运维手册](deploy/README.md) 手动处理并保留生产配置。

> 历史语境：下方 0.1.0 条目记录首版的三阶段会话与交接架构；新研发任务已由统一研发任务主助手取代，历史阶段会话与已确认交接只读保留。

## [0.1.0] - 2026-12-19

### Added

- 控制面（Django）：身份与 RBAC、会话与脉络、交接文档、产物与导出、审计日志、SSE 网关、事件消费与 Outbox 中继。
- agent-runtime（FastAPI + LangGraph）：三阶段共用 ReAct graph、自动审核与人工确认、能力（SKILL.md）、交接草稿与下游会话初始化。
- 五个 MCP 领域服务：知识库、化合物库、物性数据库、配方规则库、实验模板库，以及知识库入库 worker。
- 前端工作台：登录、会话、SSE 流式对话、查询记录、产物卡片、交接与脉络、实验方案导出。
- 部署与运维：nginx 统一入口（SSE 关闭缓冲）、全部服务 `/healthz` `/readyz` `/metrics`、结构化 JSON 日志与脱敏、Docker 日志轮转、离线交付包（镜像打包 + 安装脚本 + SHA256 清单）、pgBackRest PITR 备份与 MinIO mirror、升级/回滚脚本、可选 Prometheus + Grafana profile 与预置 dashboard。
