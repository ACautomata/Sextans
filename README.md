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

服务：`web`（nginx，8080）、`control-plane`（Django，8000）、`agent-runtime`（FastAPI + LangGraph，内部 8001）、`compound-library`（化合物库 MCP，内部 8002）、`control-plane-consumer`（事件落库）、PostgreSQL、Redis、MinIO。

## 本地开发

```bash
uv sync
pnpm install
uv run ruff check . && uv run pytest
pnpm lint && pnpm test
```

目录结构见 `docs/adr/0002-service-boundaries.md`：`apps/web`、`services/control-plane`、`services/agent-runtime`、`services/mcp/compound-library`、`packages/contracts`、`packages/common`、`packages/llm-provider`、`packages/api-client`、`deploy/`。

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
