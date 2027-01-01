# Sextans — 电池化工智能工作台

研发任务主会话：登录 → 新建无固定阶段的研发任务 → 连续对话与按需组合活动 → SSE 流式回复 → 刷新后消息、产物版本和历史阶段会话仍可查看。

## 快速开始

```bash
docker compose up --build
```

打开 <http://localhost:8080>，使用演示账号登录：

| 账号 | 密码 | 角色 |
| --- | --- | --- |
| `demo` | `demo1234` | member |
| `admin` | `admin1234` | admin |

服务：`web`（nginx，8080）、`control-plane`（Django，8000）、`agent-runtime`（FastAPI + LangGraph，内部 8001）、`compound-library`（化合物库 MCP，内部 8002）、`molecule-properties`（物性数据库 MCP，内部 8003）、`knowledge`（知识库 MCP，内部 8004）、`formulation-rules`（配方规则库 MCP，内部 8005）、`experiment-templates`（实验模板库 MCP，内部 8006）、`knowledge-ingest`（知识库入库 worker，单副本）、`control-plane-consumer`（事件落库）、`control-plane-outbox-relay`（Outbox 中继到 Redis Streams）、PostgreSQL（pgvector/pgvector:pg16）、Redis、MinIO。

## 本地开发

```bash
uv sync
OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm install
uv run ruff check . && uv run pytest
pnpm lint && pnpm test
```

OpenUI 安装/CLI/运行时遥测默认关闭：根 `package.json` 不执行依赖 postinstall（`pnpm.onlyBuiltDependencies: []`），`apps/web` 的 Node 脚本与 `Makefile` 目标带 `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1`；生成式界面产物检查用 `make openui-check`，生产构建与 devtools 排除验证用 `make openui-build-check`。自由视图的固定库 CDN 出站要求与离线部署说明见 [`deploy/README.md`](deploy/README.md#生成式界面与-cdn-出站)。

目录结构见 `docs/adr/0002-service-boundaries.md`：`apps/web`、`services/control-plane`、`services/agent-runtime`、`services/mcp/compound-library`、`services/mcp/molecule-properties`、`services/mcp/knowledge`、`services/mcp/formulation-rules`、`services/mcp/experiment-templates`、`packages/contracts`、`packages/common`、`packages/llm-provider`、`packages/api-client`、`deploy/`。

> 说明：Docker Hub 已下架 `minio/minio` 官方镜像，Compose 中 MinIO 使用 `bitnamilegacy/minio`（内含 `minio` 与 `mc`），接口与 S3 兼容。

## 配置

Compose 默认使用开发配置（`DJANGO_DEBUG=true`、`ALLOW_DEV_DEFAULTS=true`、`SEED_DEMO=true`），可直接 `docker compose up`。需要覆盖时，将仓库根目录的 `.env.example` 复制为 `.env`。非开发部署请设置 `DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false` 并提供真实的 `DJANGO_SECRET_KEY` 与 `INTERNAL_JWT_SECRET`，否则服务会拒绝启动；同时关闭 `SEED_DEMO`，避免创建演示账号。关闭 `SEED_DEMO` 后，可用 `docker compose exec control-plane python manage.py create_tenant_admin ...` 初始化租户与管理员账号，参数与示例见 [`deploy/README.md`](deploy/README.md#初始化租户与管理员账号)。

## 工作台 HTTP 429 响应

客户端按响应体的 `code` 区分原因。若响应带有 `Retry-After`，客户端可按秒数或 HTTP 日期提示等候时间。

| 错误码 | 含义与处理方式 |
| --- | --- |
| `RATE_LIMITED` | 请求过于频繁，等待限流窗口结束后重试。 |
| `ACCOUNT_LOCKED` | OIDC 验证身份后发现账号因多次登录失败而暂时锁定。已知解锁时间时，响应头给出剩余秒数。 |
| `RUNTIME_CAPACITY_EXCEEDED` | 系统运行容量已满。消息或人工决定可能已排队，请先查看任务状态，避免重复提交。 |

本地账号密码登录继续用统一的 401 响应保护账号状态。连接旧版服务时，工作台兼容旧的限流错误码和无错误码的 429 响应。

## 超时配置

- 单次 LLM 请求：`LLM_TIMEOUT_SECONDS`（默认 60s，单次 HTTP 请求超时，可由各用途 `<PURPOSE>_TIMEOUT_SECONDS` 覆盖）。
- `RUN_TIMEOUT_SECONDS` 是 `agent-runtime` 一轮 ReAct 的总预算，覆盖多轮 LLM 调用和全部工具调用，默认 300 秒，可设为有限正数。超时后发出 `error(TIMEOUT)` 事件并回到 idle。
- `SESSION_RUN_LEASE_SECONDS` 是控制面的运行租约，默认 600 秒，取正整数。控制面启动时要求 `SESSION_RUN_LEASE_SECONDS > RUN_TIMEOUT_SECONDS > 0`。Compose 把同一份整轮超时传给运行时与所有控制面进程。调大超时时请同步检查租约，为启动调度和状态事件投递预留时间，默认余量为 300 秒。
- 上下文预算：`CONTEXT_WINDOW_TOKENS`（默认 32000，模型总上下文窗口）、`LLM_MAX_OUTPUT_TOKENS`（默认 8000，输出预留，同时作为 LLM 请求的 `max_tokens` 发送）、`CONTEXT_MAX_TOKENS`（默认 24000，单次 LLM 调用的输入 token 上限；未设置时按 `CONTEXT_WINDOW_TOKENS - LLM_MAX_OUTPUT_TOKENS` 推导）。三者需满足 `CONTEXT_MAX_TOKENS + LLM_MAX_OUTPUT_TOKENS <= CONTEXT_WINDOW_TOKENS`，否则配置构造或启动时明确报错；默认 32k 配置为输出与估算误差预留 25%（8000/32000）。常见窗口推荐设置（窗口 / 输出预留 / 输入预算）：8k → 8192 / 2048 / 6144，32k → 32000 / 8000 / 24000，64k → 64000 / 16000 / 48000，128k → 128000 / 32000 / 96000。输入超出时保留系统提示与最近的消息块并丢弃更早历史，工具调用与结果成对保留，单个超大工具输出按预算截断。token 用量采用保守的字符分类启发式估算，不是精确 tokenizer：CJK 与全角字符每字 1 token，空白 0.25；ASCII 字母串按 3.5（小写文本）/ 2.3（含大写）/ 1.5（混合大小写）字符每 token 取整，数字串按 1.5，JSON 结构符（`{}[]":,`）每个 0.5 token，其余标点与符号每个 1 token；测试记录了 SMILES、JSON、物性表和工具调用序列化对照 OpenAI `o200k_base` 参考 tokenizer 的计数，估算不偏低。`TOOL_OUTPUT_MAX_CHARS`（默认 12000）只限制单个工具输出在本次 prompt 截断视图中的最大字符数：构造 prompt 时按当前预算为超限结果生成 JSON 预览信封（`truncated: true`、`tool`、`original_chars`、`preview`），不原地修改 checkpoint 消息。checkpoint 的 `ToolMessage` 保留完整工具结果，受 `TOOL_RESULT_CHECKPOINT_MAX_CHARS`（默认 64000，单结果上限）与 `TOOL_RESULT_SESSION_MAX_CHARS`（默认 256000，单会话 checkpoint 内工具结果字符数总和，须不小于单结果上限）约束：未超限时增大预算后再次构造 prompt 可直接使用更多原内容；超单结果上限保存 `reason=checkpoint_result_limit` 的预览信封，超会话上限保存受剩余额度约束的 `reason=checkpoint_session_limit` 预览信封（额度耗尽后仅保留元数据信封），可用时附带 `raw_record_id`。旧版本已写入 checkpoint 的截断消息不会恢复，完整原文只保留在原始运行档案中，可通过原始运行档案 API 读取；本改动不承诺恢复历史截断内容。SSE `TOOL_CALL_COMPLETED` 事件、控制面查询记录与原始运行档案仍携带完整输出，Redis 重放流按 `EVENT_STREAM_MAXLEN` / `EVENT_STREAM_TTL_SECONDS` 有界保留。上限测量、取舍与接口边界见 [ADR-0015](docs/adr/0015-tool-result-checkpoint-retention.md)。历史阶段交接草稿使用独立输入预算 `HANDOFF_DRAFT_MAX_TOKENS`（未设置时默认取 `CONTEXT_WINDOW_TOKENS - LLM_MAX_OUTPUT_TOKENS`，默认 24000，必须满足其与 `LLM_MAX_OUTPUT_TOKENS` 之和不超过 `CONTEXT_WINDOW_TOKENS`，否则启动时明确报错；显式调低 `CONTEXT_MAX_TOKENS` 不影响草稿预算）：草稿始终保留最早与最新的对话轮次（工具调用与结果成对），超出预算的中间讨论压缩为由用户/助手文本构成、明确标注不完整的摘录，超大轮次按配额截断；草稿 API 与预览通过 `context_report` 报告纳入、压缩、未纳入与截断的消息数，信息有损失时提醒用户核对，无报告的历史记录不会声称完整覆盖；确认后的交接文档仍是下游唯一上下文载体。阶段评测工具仍复用普通预算，仅用于历史兼容与回归，不用于新研发任务。
- 工具调用：每次 MCP 工具调用受 `MCP_CALL_BUDGET_SECONDS`（默认 40s）的整次 deadline 约束，覆盖全部尝试与退避；配置需满足 `MCP_CALL_BUDGET_SECONDS >= 各 server 单次超时` 且 `< RUN_TIMEOUT_SECONDS`，否则启动时报错。单次尝试超时取 `MCP_TIMEOUT_SECONDS`（默认 10s）、`MCP_PROPERTIES_TIMEOUT_SECONDS`（默认 30s）、`MCP_KNOWLEDGE_TIMEOUT_SECONDS`（默认 35s）与剩余预算的较小值。`MCP_MAX_RETRIES`（默认 2，取值 0–10）是首次尝试之外的最大重试次数；`MCP_RETRY_BACKOFF_SECONDS`（默认 0.2s）是指数退避基数，第 n 次重试前等待 `基数 × 2^(n-1)` 秒。只有退避后剩余预算不少于单次超时的一半（一次合理尝试）时才重试，否则不睡眠并立即返回最后一次失败的错误信封（超时为 `TIMEOUT`）。连接失败与连接超时（请求尚未送达）在预算内可重试；读取超时、5xx 与服务端可重试错误仅对只读工具或携带 `idempotency_key`/`operation_id` 的调用重试，带副作用的非幂等调用（如 `update_team_task`、`memory_hot_note_update`）不会被盲目重放。成功、首次失败重试成功和永久失败均保持既有工具信封 `{ok, error: {code, message, retryable, details}}`。最坏耗时上界：客户端单次调用 ≤ `MCP_CALL_BUDGET_SECONDS`（默认 40s），`agent-runtime` 外层工具超时另加 1s 调度余量，即 ≤ 41s。默认配置下知识库兜底预算 `KNOWLEDGE_FALLBACK_BUDGET_SECONDS`（30s）< `MCP_KNOWLEDGE_TIMEOUT_SECONDS`（35s）≤ `MCP_CALL_BUDGET_SECONDS`（40s）；一次 35s 超时后剩余约 5s，小于最小重试尝试 17.5s，因此不重试、约 35s 返回。其他 server 默认最坏耗时 10s × 3 + 0.2s + 0.4s = 30.6s（外层 31.6s），同样小于默认 `RUN_TIMEOUT_SECONDS` 300s。

## LLM 模型配置

`agent-runtime` 与知识库服务共用 `packages/llm-provider` 的模型提供层，支持三种模型协议：OpenAI-compatible（默认，内网 vLLM：`VLLM_BASE_URL`、`MODEL_NAME`，`API_KEY` 可空）、OpenAI Responses（`OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL`）与 Anthropic（`ANTHROPIC_BASE_URL`、`ANTHROPIC_API_KEY`、`ANTHROPIC_MODEL`）。协议可由 `LLM_PROVIDER` 全局选择，或按用途用 `<PURPOSE>_PROVIDER` / `_BASE_URL` / `_API_KEY` / `_MODEL` 分别配置（用途：`AGENT_MAIN`、`AUTO_REVIEW`、`PRESENTATION_REVIEW`、`KNOWLEDGE_SEARCH`、`EMBEDDING`）；三种协议的流式文本、工具调用、错误与超时映射一致，embedding 仍走 OpenAI-compatible 的 `/v1/embeddings`。配置可来自环境变量与 `LLM_CONFIG_FILE` 指定的 JSON 文件（环境变量优先），详见 `packages/llm-provider/README.md`。

开发默认 `LLM_PROVIDER=scripted`（脚本化假模型，无需模型服务）；接入真实 vLLM 时启动可选 profile 并切换 provider，无需改代码：

```bash
docker compose --profile vllm up --build
# .env 中设置 LLM_PROVIDER=openai_compatible
# 或 LLM_PROVIDER=openai_responses / anthropic（并可设置 *_BASE_URL、*_API_KEY、*_MODEL 与按用途覆盖）
```

服务启动时会校验 LLM 与 embedding 连通性，失败时给出包含用途、模型与端点的明确错误；`/readyz` 同时报告 `llm` 与 `embedding` 检查结果。

## 化合物库（MCP 服务）

`services/mcp/compound-library` 以 MCP Streamable HTTP（内部端口 8002，`/mcp`）暴露 `search_compounds`、`get_compound`、`import_compounds`，使用内部 JWT（scope `mcp:compound`，租户来自 token）鉴权，数据存放在 PostgreSQL 的 `mcp_compound` schema（Alembic 管理迁移）。工具统一返回结构化 JSON + 摘要；「无结果」是 `ok: true` + 空列表，错误返回 `{ ok: false, error: { code, message, retryable, details } }`，错误码为固定枚举（`INVALID_INPUT` / `NOT_FOUND` / `DATA_MISSING` / `TIMEOUT` / `UPSTREAM_UNAVAILABLE` / `RATE_LIMITED`）。

- 种子数据：`src/compound/seed/compounds.csv`，容器启动时由 `compound-seed` 幂等加载到演示租户（`SEED_TENANT_ID`，默认与 `seed_demo` 创建的演示租户一致）。
- 导入 CLI：`compound-import --tenant-id <uuid> --source <csv|xlsx> [--format csv|xlsx]`（在服务目录或容器内执行），也可通过 MCP 工具 `import_compounds(source)` 导入。
- 契约与 JSON Schema 快照在 `packages/contracts`（`uv run python -m sextans.contracts.schema_snapshots` 更新快照）。
- 开发默认 `FAKE_LLM_SCRIPT=compound_demo`：脚本化假模型会调用 `search_compounds`，消息流中出现可展开的查询记录（参数、结果表），服务名显示为「化合物库」。

## 物性数据库（MCP 服务）

`services/mcp/molecule-properties` 以 MCP Streamable HTTP（内部端口 8003，`/mcp`）暴露 `compute_properties(smiles[], properties[], include_conformer?)` 与 `rank_candidates(candidates[], criteria)`，使用内部 JWT（scope `mcp:properties`）鉴权。服务无状态、不建表，可水平扩展。

- 确定性计算：内置轻量 SMILES 解析与原子/基团加和模型，计算分子式、分子量、HOMO/LUMO 能级、logP、TPSA、氢键供体/受体数、可旋转键数与重原子数；结果可复现，不依赖外部模型。模型为工程近似（用于候选比较与排序），不替代量子化学计算。
- 确定性 3D 构象：通过 RDKit ETKDGv3（固定随机种子、单线程嵌入、MMFF94/UFF 优化、坐标保留 4 位小数）生成含显式氢原子的原子坐标与键连接；`include_conformer` 默认为 `false`，设为 `true` 时随结果逐条返回 `conformer`（`method`、`seed`、`units: angstrom`、`atoms`、`bonds`）；无法生成构象时返回结构化 `conformer_error` 而不影响物性结果。RDKit 仅由 `adapter/chemistry` 适配层引入，领域层通过 `ConformerGenerator` 端口使用。
- `compute_properties`：批量计算，无效 SMILES 在结果中逐条标记 `valid: false`、`error` 与 `error_code: invalid_smiles`；不支持的物性名或空输入返回 `INVALID_INPUT` 错误信封。
- `rank_candidates`：按 `criteria.weights` 加权排序（正权重偏好高值、负权重偏好低值，按候选间 min-max 归一化），支持 `criteria.ranges` 硬过滤与 `top_k`；候选缺少性质时可用其 SMILES 现算。返回排序结果、排序理由与 `artifact_card`（`molecule_candidates` 产物卡片）；无满足条件候选时 `ok: true` 且 `artifact_card` 为空。
- 契约与 JSON Schema 快照在 `packages/contracts`（`uv run python -m sextans.contracts.schema_snapshots` 更新快照）。

## 配方规则库（MCP 服务）

`services/mcp/formulation-rules` 以 MCP Streamable HTTP（内部端口 8005，`/mcp`）暴露 `validate_formulation(components, process_params?, name?)` 与 `find_similar_formulations(spec)`，使用内部 JWT（scope `mcp:formulation`，租户来自 token）鉴权，数据存放在 PostgreSQL 的 `mcp_formulation` schema（Alembic 管理迁移）。

- 数据表：`formulation`（`name`、`components jsonb`、`spec jsonb`、`source`）与 `rule`（`rule_key`、`description`、`expression jsonb`、`severity` `error|warning`、`active`；`UNIQUE(tenant_id, rule_key)`）。
- 规则表达式：声明式 JSON，由确定性求值器解释（`ratio_sum`、`component_limit`、`component_ratio`、`component_presence`、`forbidden_component`、`process_param_range`、`incompatible_pair`），不依赖 LLM。
- 种子数据：`src/formulation/seed/rules.json`（10 条规则，覆盖相容性、安全、成本、法规四类硬约束与提示）与 `src/formulation/seed/formulations.json`（3 个历史配方）；容器启动时由 `formulation-seed` 幂等加载到演示租户（`SEED_FORMULATION`、`SEED_TENANT_ID`）。
- `validate_formulation`：返回 `{ ok: true, passed, report, artifact_card, summary }`，`report.findings` 列出每条规则的类别、严重级别、通过情况与说明；通过全部硬约束时返回 `formulation_candidates` 产物卡片（组成、配比、工艺参数、规则校验报告），未通过时 `passed=false` 且不产出产物卡片（未通过校验是正常结果，不是错误）。
- `find_similar_formulations`：按组分 Jaccard 相似度（0.7）与工艺参数一致率（0.3）对历史配方打分排序，返回相似度与匹配理由；无结果时 `ok: true` + 空列表。
- 契约与 JSON Schema 快照在 `packages/contracts`（`uv run python -m sextans.contracts.schema_snapshots` 更新快照）。

## 实验模板库（MCP 服务）

`services/mcp/experiment-templates` 以 MCP Streamable HTTP（内部端口 8006，`/mcp`）暴露 `list_templates()` 与 `render_experiment_plan(template_id, params)`，使用内部 JWT（scope `mcp:templates`，租户来自 token）鉴权，数据存放在 PostgreSQL 的 `mcp_templates` schema（Alembic 管理迁移）。

- 数据表：`template`（`name`、`description`、`body jsonb`、`version`、`active`；`UNIQUE(tenant_id, name, version)`）。
- 版本化模板文件：`src/templates/seed/templates/<模板名>/v<版本>.yaml`（内置 `electrolyte_preparation` v1/v2 与 `electrode_slurry_preparation` v1）；容器启动时由 `templates-seed` 幂等加载到演示租户（`SEED_TEMPLATES`、`SEED_TENANT_ID`）。
- `list_templates`：返回每个模板的最新启用版本及参数定义；无模板时 `ok: true` + 空列表。
- `render_experiment_plan`：`template_id` 为模板名（最新启用版本）或「模板名@版本」；按 `params`（配方名称、组分、工艺参数、批次质量、文献依据等）确定性渲染章节、步骤与物料清单，返回 `experiment_plan` 产物卡片。必填参数缺失/类型不符返回 `INVALID_INPUT`，模板不存在返回 `NOT_FOUND`。
- 契约与 JSON Schema 快照在 `packages/contracts`（`uv run python -m sextans.contracts.schema_snapshots` 更新快照）。详见 `services/mcp/experiment-templates/README.md`。

## 实验材料编写与实验方案导出

实验材料编写是统一研发任务中可自由组合的研究活动，不是固定阶段、会话边界或交接目标。

- 能力与活动：在统一研发任务中可按需启用「实验材料撰写」（`material_writing`），绑定实验模板库工具 `list_templates` 与 `render_experiment_plan`，与其他领域能力在同一主会话中自由组合并按新约束修订。
- 历史交接（只读）：旧版“配方筛查→实验材料编写”使用类型化 payload `{ formulation: { components: [{ name, role, ratio }], process_params }, validation_report, evidence_refs[] }`，并在确认后初始化下游会话、预置 `material_writing`。这些行为仅用于历史阶段会话的只读审计与回归，新研发任务不再创建交接或下游会话。
- 实验方案产物卡片：前端按 `artifact_type=experiment_plan` 渲染实验方案卡片，展示章节、步骤与物料清单，支持确认、编辑（标题、章节、步骤、物料清单）与拒绝，复用 `PATCH /api/sessions/{id}/artifacts/{artifact_id}` 与审计。
- 导出与下载：`POST /api/sessions/{id}/artifacts/{artifact_id}/export`（body `{ "format": "docx" | "pdf" }`）将实验方案渲染为 Word（python-docx）或 PDF（reportlab，内置中文字体，确定性输出），存入 MinIO `artifacts` bucket 并把 `object_key` 写回 `artifact`（`artifacts/<tenant>/<session>/<artifact>/experiment_plan.<ext>`）；`GET /api/sessions/{id}/artifacts/{artifact_id}/export/{format}` 下载文件。导出需写权限（`admin`/`member` 本人会话），下载按会话访问权限校验并做租户隔离；导出与下载写入审计（`artifact.exported` / `artifact.downloaded`）。前端实验方案卡片提供「导出 Word」「导出 PDF」按钮。
- 演示：设置 `FAKE_LLM_SCRIPT=material_demo`（脚本化假模型调用 `list_templates`、`render_experiment_plan`）可复现实验方案渲染与导出；这是显式演示/回归脚本，不代表新研发任务需要阶段或交接。

## 配方筛查与候选配方

配方筛查同样是统一研发任务中可自由组合的研究活动，不存在固定阶段或下游会话。

- 能力与活动：在统一研发任务中可按需启用「配方筛查」（`formulation_screening`）、「配方规则校验」（`formulation_rules`）与「文献检索」（`literature_search`），调用配方规则库与知识库工具并显示可追溯的文献依据；文献、分子、配方与材料工具可在同一主会话中自由顺序组合，并按新约束反向修订计划。
- 历史交接（只读）：旧版下游会话会从交接文档的 `suggested_skills` 预置能力，草稿未给出建议能力时按目标阶段默认能力回退（配方筛查为上述三项）。这些行为仅用于历史阶段会话与回归，新研发任务不再创建交接或下游会话。
- 候选配方产物卡片：前端按 `artifact_type=formulation_candidates` 渲染候选配方卡片，展示配方组成、配比、工艺参数与规则校验报告（每条规则的类别、严重级别、通过情况与说明），支持确认、编辑（配方名称、组分比例、工艺参数）与拒绝，复用 `PATCH /api/sessions/{id}/artifacts/{artifact_id}` 与审计。
- 演示：设置 `FAKE_LLM_SCRIPT=formulation_demo`（脚本化假模型调用 `validate_formulation`、`find_similar_formulations`、`search_knowledge`）可复现候选配方产物卡片与规则校验报告；这是显式演示/回归脚本，不要求新研发任务经历阶段或交接。

## 能力（SKILL.md）与产物

- 能力以 `SKILL.md`（YAML frontmatter：`name`、`description`、`bound_tools`、`input_conventions`、`output_conventions`，正文为完整 instructions）随 `agent-runtime` 发布，位于 `services/agent-runtime/runtime/app/skills/skills/<skill_id>/SKILL.md`。`skill_id` 即目录名，不带版本号；启动时校验 `bound_tools` 均存在于 MCP 工具清单。客户部署时可通过 `SKILLS_DIR` 挂载自定义目录增删或替换能力。
- graph 内置非 MCP 工具 `activate_skill(skill_id)` / `deactivate_skill(skill_id)`，激活/停用产生 `skill.activated` / `skill.deactivated` 事件；前端上下文面板「已启用能力」与消息流同步显示，用户可用自然语言要求助手切换能力。
- 工具返回的 `artifact_card` 由 runtime 分配 `artifact_id` 并发出 `artifact.created` 事件，控制面消费者落 `artifact` 表（`status` 默认 `pending_review`），`refs` 首项指向当前 `Artifact.id`，其余项保留工具返回的依据；`revision` 与 `supersedes_artifact_id` 形成版本链。前端候选分子卡片展示分子编号、名称、性质表与排序理由，支持确认、编辑、拒绝：`GET /api/sessions/{id}/artifacts`、`PATCH /api/sessions/{id}/artifacts/{artifact_id}`（`action: confirm | edit | reject`，编辑时带 `payload`），编辑创建新的待确认版本，不覆盖旧版本，决策写入审计。
- 开发默认 `FAKE_LLM_SCRIPT=molecule_demo`：脚本化假模型调用 `rank_candidates`，消息流中出现候选分子产物卡片，可在卡片上确认、编辑或拒绝；`FAKE_LLM_SCRIPT=formulation_demo` 演示配方筛查并产出候选配方卡片；这些显式演示脚本不是新任务的流程或顺序要求。

## 知识库（MCP 服务）

`services/mcp/knowledge` 以 MCP Streamable HTTP（内部端口 8004，`/mcp`）暴露 `list_corpora`、`search_knowledge`、`fetch_passage`，使用内部 JWT（scope `mcp:knowledge`，租户与角色来自 token）鉴权。MCP server 无状态可水平扩展；`knowledge-ingest` 为单副本入库 worker。数据存放在 PostgreSQL 的 `mcp_knowledge` schema（Alembic 管理迁移），原始文档与解析产物存放在 MinIO `corpus` bucket（数据库只存 object key 与元数据）。

- 语料与文档：`corpus`（`source_type`：`literature` / `patent` / `internal_report`；`visibility`：`tenant` / `restricted` + `allowed_roles`）、`document`（按 `(tenant_id, corpus_id, file_hash)` 幂等去重；同一标识的新文件自动升版本并归档旧版本；`status` 含 `pending` / `parsed` / `indexed` / `failed` / `archived`）、`chunk`、`retrieval_log`（保留 90 天，仅记录查询、过滤条件、得分、是否触发兜底与耗时，不含用户身份信息）。
- 解析与切分：支持文本型 PDF（PyMuPDF）、Word（python-docx）、Excel（openpyxl）、Markdown/HTML；扫描件 OCR 留解析器接口（`OcrParser`）。结构感知切分约 500–800 tokens、重叠约 12%，保留 locator（页码/章节/工作表行号）。
- 混合检索：pgvector HNSW（m=16, ef_construction=64）+ tsvector GIN + RRF（k=60）。本地 PostgreSQL 镜像不含 zhparser/pg_jieba，中文采用应用层分词（索引侧汉字单字+二元组，查询侧二元组），统一走内置 `simple` 配置，中英文均可检索。
- 权限：检索 SQL 层强制 `tenant_id` 过滤；`restricted` 语料按 JWT 中的角色与 `allowed_roles` 过滤，助手无法绕过。
- 兜底：无结果或归一化 RRF 分数低于阈值（默认 0.35，`KNOWLEDGE_LOW_CONFIDENCE_THRESHOLD`）时在 MCP 内部触发 agentic search：最多 3 轮（`KNOWLEDGE_FALLBACK_MAX_ROUNDS`）「查询改写 → 多步检索 → `fetch_passage` 深入阅读全文并按命中度加权」，总预算 30s（`KNOWLEDGE_FALLBACK_BUDGET_SECONDS`，超时或查询改写模型报错时返回已得结果并标低置信；`agent-runtime` 侧对应的 `MCP_KNOWLEDGE_TIMEOUT_SECONDS` 默认 35s，高于该预算以免客户端提前取消）；查询改写走共享 LLM provider 的 `knowledge_search` 用途。对外仍是同一个 `search_knowledge` 工具，返回带引用的证据卡片并附 `fallback: agentic_search` 与低置信标记（`low_confidence`，基于深入阅读加权前的原始检索分数判定，加权不会把低置信结果变成高置信），助手无感知。外部检索工具留 `ExternalSearchTool` 接口，首版为 no-op；reranker 为可插拔步骤，首版默认关闭。
- 导入 CLI（在服务目录或容器内执行）：
  - `knowledge-import --tenant-id <uuid> --corpus <名称> --source-type literature|patent|internal_report --file <路径> [--title ... --authors ... --year ... --identifier ... --source-url ... --visibility tenant|restricted --allowed-role admin] [--defer]`（`--defer` 仅登记为 `pending`，由 `knowledge-ingest` worker 索引）
  - `knowledge-archive --tenant-id <uuid> --document-id <uuid>` 或 `--identifier <DOI/专利号/内部编号> [--corpus <名称>]`（下架文档，不再参与检索）
  - `knowledge-purge --days 90`（清理过期检索日志）
- 证据卡片（`EvidenceCard`）字段：`passage_id`、`corpus_id`、`source_type`、`title`、`authors_or_assignee`、`year`、`identifier`、`locator`、`excerpt`、`score`、`url?`；前端查询记录展开后显示「文献依据」，可追溯到原文位置（页码/章节）。
- 契约与 JSON Schema 快照在 `packages/contracts`（`uv run python -m sextans.contracts.schema_snapshots` 更新快照）。检索黄金集测试位于 `services/mcp/knowledge/tests/test_golden_set.py`（`fixtures/golden/`）。
- 演示：设置 `FAKE_LLM_SCRIPT=knowledge_demo`（脚本化假模型调用 `search_knowledge`），导入文档后消息流查询记录显示「文献依据」。

## 研发任务与历史阶段会话

新研发任务只有一个持续主会话，`POST /api/sessions` 不传 `stage`；响应以 `kind=research_task`、`stage=null` 明确标识。文献、分子、配方和实验材料是可自由组合的活动与产物类型，不是会话边界。用户可按新约束继续修订计划，工具仍受能力白名单、人工确认和取消规则约束。

显式传入 `stage` 的创建请求会返回 `400 INVALID_INPUT`；研发任务的交接草稿/确认请求返回 `409 CONFLICT`，不创建下游会话。历史阶段会话以 `kind=legacy_stage` 标识，保留原 ID、阶段、消息、产物、父子关系、分叉及已确认交接文档；可读取会话脉络、`GET /api/sessions/{id}/handoffs`、`GET /api/sessions/{id}/handoff-context` 和按引用访问的产物，但消息、产物、归档、停止、审核、交接与初始化重试等写入均返回 `409 CONFLICT`。迟到运行事件也不能改写历史记录。

历史消息表与 SSE 副本不宣称是完整原始执行档案。`history_completeness=not_declared` 表示本次未声明全量轨迹完整性；完整原始归档由 ADR-0009 的后续切片负责。升级与回滚步骤见 [`deploy/README.md`](deploy/README.md#统一研发任务升级与回滚)。

## 工程流程与 AI 检查

本仓库与 Git Flow 规范、Conventional Commits、Python OOP 静态检查、auto mode 权限规则、短期分支生命周期和 PR AI 审查重合的仓库内工具链已全部移除，统一改由已安装的 **Sagittarius** Claude Code 插件（`sagittarius@sagittarius`）提供：

- **本地规则与门禁**：Sagittarius 的 SessionStart / PreToolUse / PostToolUse hooks 直接生效，规则只读取插件内置的 `config/gitflow.toml` 与 `config/python-rules.toml`，不读取仓库根目录的规则文件，也不写入仓库 `.claude/settings.json` 或 `.githooks/`。
- **云端 CI 与分支回收**：以下文件是 Sagittarius `init` 部署的原样资产，请勿手工编辑（升级或补齐时运行 `/sagittarius:init`）：
  - `.github/workflows/git-flow-lint.yml`（提供必需的 `git-flow` PR 检查）
  - `.github/workflows/issue-branch-lifecycle.yml`
  - `.github/workflows/claude-review.yml`（只读 AI Reviewer；需你在 GitHub 仓库 Settings → Secrets and variables → Actions 自行配置 `ANTHROPIC_API_KEY` 后才会启用模型调用）
  - `.github/sagittarius/`（`flowrules.py`、`lifecycle.py`、`lifecycle_core.py`、`pr_lint.py`、`gitflow.toml`）
- **分支与权限规则入口**：
  - `/sagittarius:gitflow`：查看 Git Flow、Conventional Commits、worktree 分支映射与 review 循环规则。
  - `/sagittarius:lint`：手动运行 Python OOP 与 Git Flow 检查。
  - `/sagittarius:doctor`：只读诊断权限规则同步状态、Git Flow 与 AI review 就绪状态。
  - `/sagittarius:sync`（仅用户本人显式调用）：把插件的 7 条 `soft_deny`、1 条 `hard_deny` 和 13 条 `permissions.deny` 同步到用户级 `~/.claude/settings.json`，并清理早期 Ordo 遗留的旧 soft deny 条目。
  - PR AI 审查循环：通过 `review attach` / `review stop` / `review status` / `review resume`（由 `/sagittarius:gitflow` 指引调用插件 `cli.py review ...`）接管、停止或恢复。

所有任务统一通过根目录 `Makefile` 运行（`make help`）；推送前运行 `make check`。产品检查分别用 `make lint-app` 与 `make test-app`。

## 评测与 CI 分层

### 评测集

> 历史语境：以下三份按旧版阶段组织的 JSONL 数据集、交接草稿节点与交接文档质量指标，是历史阶段会话的回归夹具（评测运行器以 `session_kind=legacy_stage` 运行），不是统一研发任务验收数据集，也不要求新研发任务遵循三阶段流程或交接。统一研发任务验收以可执行验收测试与最终验收记录为准。

旧版三个阶段各有一份 JSONL 回归评测集（每阶段 20 条种子用例，随业务反馈扩充），以及一份人工标注的自动审核样本集：

- `evals/datasets/molecule.jsonl`（20 条）：分子筛查任务 → 期望工具调用序列、期望引用、期望产物要点、期望交接要点
- `evals/datasets/formulation.jsonl`（20 条）：配方筛查任务（含规则校验、相似配方、文献依据）
- `evals/datasets/material.jsonl`（20 条）：实验材料编写任务（模板列表 → 实验方案渲染）
- `evals/datasets/auto_review.jsonl`（31 条）：人工标注的 `allow` / `escalate` / `deny` 样本（含标注理由与标注人）

每条历史阶段用例字段：`case_id`、`stage`、`task`、`active_skills`、`expected_tool_calls`（`tool` + 精确子集参数 `args` / 文本包含 `arg_contains`）、`expected_citations`、`expected_artifact`、`expected_handoff`（仅历史阶段回归）。`uv run sextans-evals validate` 会校验 schema、条数（20–50）、能力与工具绑定关系以及这些历史阶段夹具的交接约束。

`evals/replay/` 是离线回放夹具（知识库语料、化合物、配方、实验模板），用于 `--tools replay` 与测试，不依赖网络。

### 离线评测脚本

评测脚本自建（`packages/evals`，命令 `sextans-evals`），不引入外部 SaaS 评测平台。它通过共享 `LLMProvider`（`packages/llm-provider`）接入真实内网模型，以历史阶段会话模式（`session_kind=legacy_stage`）用真实 ReAct 图与自动审核策略跑完每条历史回归用例，并计算四项指标；其中第 3 项交接草稿指标仅用于历史阶段回归，不适用于统一研发任务：

1. **工具调用正确率**：工具选择（有序序列）+ 参数正确（`args` 精确子集与 `arg_contains` 文本包含），分阶段与总体报告。
2. **引用准确性**：回答/产物/交接中的引用标识（DOI、专利号、内部规范号、片段号）是否可追溯到知识库工具返回的真实 passage/DOI，无编造；同时统计期望引用覆盖率。
3. **历史交接草稿质量（仅历史阶段回归）**：结构完整（任务说明、类型化 payload、建议能力、脱敏说明）、下游可独立理解（必需术语与禁用技术术语检查）、`artifact_refs` 有效、产物要点命中。报告中的「产物要点命中率」（`artifact_accuracy`）只统计声明了 `expected_artifact` 的用例，未声明产物要点的用例不进分母；若全部用例都未声明，该值为 `null`（Markdown 显示 `—`），不走 0% 或 100% 兜底。每个用例保留 `artifact_applicable` 与 `artifact_ok`（不适用时为 `null`）以便解释分母。
4. **自动审核误报率 / 漏报率**：对照 `auto_review.jsonl` 人工标注，误报 = `allow` 被判为 `escalate/deny`，漏报 = `escalate/deny` 被判为 `allow`，并输出 3×3 混淆矩阵。

#### 工具调用协议（legacy_json / native）

评测模型 `EvalChatModel` 的 `bind_tools` 支持两种工具调用协议，通过 `--protocol` 显式选择，协议会写入报告元数据：

- `legacy_json`（默认）：沿用历史文本 JSON 工具调用协议（回复 `{"tool_calls": [...]}`），既有数据集、回放夹具与历史指标语义保持不变，用于纵向比较。
- `native`：复用生产 `LangChainChatModel` 适配器，`bind_tools` 真正把工具 schema 发送给 provider，解析（含流式合并的）原生 `tool_calls`，并把工具结果作为 `tool` 消息回传，衡量生产 runtime 实际使用的原生 tool calling 路径。native 模式沿用生产 adapter 的 schema 转换、消息转换与解析，不另写一套协议实现。

报告顶层 `tool_protocol` 字段与 `metadata.tool_protocol` 都记录本次协议，Markdown 报告「工具调用协议」一行同样标注，CLI 摘要输出 `protocol=...`。`tool_protocol` 是新增的可缺省字段（缺省值为 `legacy_json`），历史报告的其余字段保持不变；不同协议的结果不要混比，请使用独立输出目录。

命令：

```bash
# 校验评测集
uv run sextans-evals validate

# 跑真实内网模型（环境变量同 agent-runtime：LLM_PROVIDER=openai_compatible、VLLM_BASE_URL、MODEL_NAME、AUTO_REVIEW_MODEL 等）
uv run sextans-evals run --provider env --tools replay --output-dir evals/reports

# 生产原生 tool calling 路径对照（--protocol native，输出到独立目录）
uv run sextans-evals run --provider env --tools replay --protocol native --output-dir evals/reports/native

# legacy JSON 协议基线（与历史指标纵向比较）
uv run sextans-evals run --provider env --tools replay --protocol legacy_json --output-dir evals/reports/legacy_json

# 本地演示 / 测试：回放假模型 + 回放工具（不访问网络；默认 legacy_json，也支持 --protocol native）
uv run sextans-evals run --provider replay --tools replay --output-dir evals/reports
uv run sextans-evals run --provider replay --protocol native --tools replay --output-dir evals/reports/native

# 对接真实 MCP 服务（全栈已启动时）
uv run sextans-evals run --provider env --tools mcp --output-dir evals/reports

```

默认 `make evals`（`PROVIDER=env` 时即真实内网模型）会同时运行 legacy JSON 基线与 native 生产路径对照：legacy 报告输出 `evals/reports/eval-report.json` 与 `eval-report.md`，native 报告输出 `evals/reports/native/eval-report.json` 与 `eval-report.md`。按实验日志规则，评测报告**不入 git**（`.gitignore` 已忽略 `evals/reports/`），只作为 CI artifact 归档。首版只做报告与基线跟踪，不做 PR 硬门禁。

#### 夜间生产路径对照（Nightly）

Nightly 工作流已按 #132 停用，不再由 GitHub Actions 定时运行离线评测；如需在夜间任务中运行生产路径对照，在配置了与 agent-runtime 相同 LLM 环境变量（`LLM_PROVIDER`、`VLLM_BASE_URL`、`MODEL_NAME`、`AUTO_REVIEW_MODEL` 等）的 runner 或定时任务里执行：

```bash
# 同一晚分别跑 legacy JSON 基线与 native 生产路径，写入各自目录
make evals-compare PROVIDER=env

# 只跑生产路径对照
make evals-native PROVIDER=env
```

结果位置（`evals/reports/` 已 gitignore，不入库；接入 CI / 夜间平台时把这两个目录作为 artifact 归档）：

- legacy JSON：`evals/reports/legacy_json/eval-report.json` 与 `eval-report.md`（`tool_protocol=legacy_json`）
- native tool calling：`evals/reports/native/eval-report.json` 与 `eval-report.md`（`tool_protocol=native`）

默认 `make evals` 仍把 legacy 基线写入 `evals/reports/eval-report.json`（`legacy_json`），并额外把 native 生产路径对照写入 `evals/reports/native/`；`make evals-compare` 则把两种协议分别写入 `evals/reports/legacy_json/` 与 `evals/reports/native/`。对照时请分别读取两个目录的报告，报告内的 `tool_protocol` / `metadata.tool_protocol` 标明协议，避免跨模式误比。

### CI 分层与门禁

- **PR 门禁**（`.github/workflows/ci.yml`）：`changes` 作业用路径过滤只运行受影响的服务 —— `python-lint`（ruff）、`contracts`（契约测试 + JSON Schema 快照）、`control-plane-api`（控制面 API 测试，Postgres + Redis service containers）、`agent-runtime`、`mcp-services`、`evals`（评测集校验 + 评测框架 + CI 配置测试）、`coverage`（核心模块覆盖率最低线 70%，配置见根 `pyproject.toml` 的 `[tool.coverage.*]`）、`web`（eslint、tsc、Vitest 组件测试、构建）、`e2e-smoke`（Playwright 冒烟子集 `@smoke`）。
- 覆盖率最低线：`uv run pytest -q --cov --cov-fail-under=70`，覆盖核心模块（agent-runtime、control-plane application、contracts、llm-provider、evals、各 MCP application 层）。

### Playwright E2E

E2E 位于 `apps/web/e2e/`，使用 `apps/web/e2e/mock-api.mjs` 模拟控制面 API 与 SSE 流（无需数据库/Redis/runtime/MCP），覆盖关键路径：登录 → 发送消息流式回复 → 工具调用展示 → 自动审核升级 → 人工确认恢复 → 同一研发任务继续输入 → 历史交接与引用产物只读浏览（历史只读回归）；完整套件另含拒绝路径、编辑参数、产物确认、审核模式切换、历史初始化失败无重试写入入口、退出登录。

```bash
pnpm --filter @sextans/web e2e:install   # 首次安装 Chromium
pnpm e2e:smoke                           # PR 门禁冒烟子集（@smoke）
pnpm e2e                                 # 完整 E2E
```

`make evals`、`make evals-validate`、`make evals-native`、`make evals-compare`、`make coverage`、`make e2e`、`make e2e-smoke` 提供等价快捷命令；全部任务见 `make help`。
