# Sextans — 电池化工智能工作台

Walking skeleton：登录 → 新建会话 → 发送消息 → SSE 流式回复 → 刷新后历史仍在。

## 快速开始

```bash
docker compose up --build
```

打开 <http://localhost:8080>，使用演示账号登录：

| 账号 | 密码 | 角色 |
| --- | --- | --- |
| `demo` | `demo1234` | member |
| `admin` | `admin1234` | admin |

服务：`web`（nginx，8080）、`control-plane`（Django，8000）、`agent-runtime`（FastAPI + LangGraph，内部 8001）、`compound-library`（化合物库 MCP，内部 8002）、`knowledge`（知识库 MCP，内部 8003）、`knowledge-ingest`（知识库入库 worker，单副本）、`control-plane-consumer`（事件落库）、PostgreSQL（pgvector/pgvector:pg16）、Redis、MinIO。

## 本地开发

```bash
uv sync
pnpm install
uv run ruff check . && uv run pytest
pnpm lint && pnpm test
```

目录结构见 `docs/adr/0002-service-boundaries.md`：`apps/web`、`services/control-plane`、`services/agent-runtime`、`services/mcp/compound-library`、`services/mcp/knowledge`、`packages/contracts`、`packages/common`、`packages/llm-provider`、`packages/api-client`、`deploy/`。

> 说明：Docker Hub 已下架 `minio/minio` 官方镜像，Compose 中 MinIO 使用 `bitnamilegacy/minio`（内含 `minio` 与 `mc`），接口与 S3 兼容。

## 配置

Compose 默认使用开发配置（`DJANGO_DEBUG=true`、`ALLOW_DEV_DEFAULTS=true`、`SEED_DEMO=true`），可直接 `docker compose up`。需要覆盖时，将仓库根目录的 `.env.example` 复制为 `.env`。非开发部署请设置 `DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false` 并提供真实的 `DJANGO_SECRET_KEY` 与 `INTERNAL_JWT_SECRET`，否则服务会拒绝启动；同时关闭 `SEED_DEMO`，避免创建演示账号。

## LLM 模型配置

`agent-runtime` 与后续知识库服务共用 `packages/llm-provider` 的 OpenAI 兼容 provider 抽象，默认指向内网 vLLM（`VLLM_BASE_URL`、`MODEL_NAME`，`API_KEY` 可空），按用途分别配置主模型、自动审核分类器、知识库检索与 embedding（`AGENT_MAIN_MODEL`、`AUTO_REVIEW_MODEL`、`KNOWLEDGE_SEARCH_MODEL`、`EMBEDDING_MODEL`），embedding 走 `/v1/embeddings`。配置可来自环境变量与 `LLM_CONFIG_FILE` 指定的 JSON 文件（环境变量优先），详见 `packages/llm-provider/README.md`。

开发默认 `LLM_PROVIDER=scripted`（脚本化假模型，无需模型服务）；接入真实 vLLM 时启动可选 profile 并切换 provider，无需改代码：

```bash
docker compose --profile vllm up --build
# .env 中设置 LLM_PROVIDER=openai_compatible
```

服务启动时会校验 LLM 与 embedding 连通性，失败时给出包含用途、模型与端点的明确错误；`/readyz` 同时报告 `llm` 与 `embedding` 检查结果。

## 化合物库（MCP 服务）

`services/mcp/compound-library` 以 MCP Streamable HTTP（内部端口 8002，`/mcp`）暴露 `search_compounds`、`get_compound`、`import_compounds`，使用内部 JWT（scope `mcp:compound`，租户来自 token）鉴权，数据存放在 PostgreSQL 的 `mcp_compound` schema（Alembic 管理迁移）。工具统一返回结构化 JSON + 摘要；「无结果」是 `ok: true` + 空列表，错误返回 `{ ok: false, error: { code, message, retryable, details } }`，错误码为固定枚举（`INVALID_INPUT` / `NOT_FOUND` / `DATA_MISSING` / `TIMEOUT` / `UPSTREAM_UNAVAILABLE` / `RATE_LIMITED`）。

- 种子数据：`src/compound/seed/compounds.csv`，容器启动时由 `compound-seed` 幂等加载到演示租户（`SEED_TENANT_ID`，默认与 `seed_demo` 创建的演示租户一致）。
- 导入 CLI：`compound-import --tenant-id <uuid> --source <csv|xlsx> [--format csv|xlsx]`（在服务目录或容器内执行），也可通过 MCP 工具 `import_compounds(source)` 导入。
- 契约与 JSON Schema 快照在 `packages/contracts`（`uv run python scripts/export_schemas.py` 更新快照）。
- 开发默认 `FAKE_LLM_SCRIPT=compound_demo`：脚本化假模型会调用 `search_compounds`，消息流中出现可展开的查询记录（参数、结果表），服务名显示为「化合物库」。

## 知识库（MCP 服务）

`services/mcp/knowledge` 以 MCP Streamable HTTP（内部端口 8003，`/mcp`）暴露 `list_corpora`、`search_knowledge`、`fetch_passage`，使用内部 JWT（scope `mcp:knowledge`，租户与角色来自 token）鉴权。MCP server 无状态可水平扩展；`knowledge-ingest` 为单副本入库 worker。数据存放在 PostgreSQL 的 `mcp_knowledge` schema（Alembic 管理迁移），原始文档与解析产物存放在 MinIO `corpus` bucket（数据库只存 object key 与元数据）。

- 语料与文档：`corpus`（`source_type`：`literature` / `patent` / `internal_report`；`visibility`：`tenant` / `restricted` + `allowed_roles`）、`document`（按 `(tenant_id, corpus_id, file_hash)` 幂等去重；同一标识的新文件自动升版本并归档旧版本；`status` 含 `pending` / `parsed` / `indexed` / `failed` / `archived`）、`chunk`、`retrieval_log`（保留 90 天，仅记录查询、过滤条件、得分、是否触发兜底与耗时，不含用户身份信息）。
- 解析与切分：支持文本型 PDF（PyMuPDF）、Word（python-docx）、Excel（openpyxl）、Markdown/HTML；扫描件 OCR 留解析器接口（`OcrParser`）。结构感知切分约 500–800 tokens、重叠约 12%，保留 locator（页码/章节/工作表行号）。
- 混合检索：pgvector HNSW（m=16, ef_construction=64）+ tsvector GIN + RRF（k=60）。本地 PostgreSQL 镜像不含 zhparser/pg_jieba，中文采用应用层分词（索引侧汉字单字+二元组，查询侧二元组），统一走内置 `simple` 配置，中英文均可检索。
- 权限：检索 SQL 层强制 `tenant_id` 过滤；`restricted` 语料按 JWT 中的角色与 `allowed_roles` 过滤，助手无法绕过。
- 兜底：无结果或归一化 RRF 分数低于阈值（默认 0.35）时在 MCP 内部触发最多 3 轮 agentic search（查询改写走共享 LLM provider 的 `knowledge_search` 用途，总预算 30s），返回 `fallback: agentic_search` 与低置信标记；reranker 为可插拔步骤，首版默认关闭。
- 导入 CLI（在服务目录或容器内执行）：
  - `knowledge-import --tenant-id <uuid> --corpus <名称> --source-type literature|patent|internal_report --file <路径> [--title ... --authors ... --year ... --identifier ... --source-url ... --visibility tenant|restricted --allowed-role admin] [--defer]`（`--defer` 仅登记为 `pending`，由 `knowledge-ingest` worker 索引）
  - `knowledge-archive --tenant-id <uuid> --document-id <uuid>` 或 `--identifier <DOI/专利号/内部编号> [--corpus <名称>]`（下架文档，不再参与检索）
  - `knowledge-purge --days 90`（清理过期检索日志）
- 证据卡片（`EvidenceCard`）字段：`passage_id`、`corpus_id`、`source_type`、`title`、`authors_or_assignee`、`year`、`identifier`、`locator`、`excerpt`、`score`、`url?`；前端查询记录展开后显示「文献依据」，可追溯到原文位置（页码/章节）。
- 契约与 JSON Schema 快照在 `packages/contracts`（`uv run python scripts/export_schemas.py` 更新快照）。检索黄金集测试位于 `services/mcp/knowledge/tests/test_golden_set.py`（`fixtures/golden/`）。
- 演示：设置 `FAKE_LLM_SCRIPT=knowledge_demo`（脚本化假模型调用 `search_knowledge`），导入文档后消息流查询记录显示「文献依据」。
