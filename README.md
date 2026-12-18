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

服务：`web`（nginx，8080）、`control-plane`（Django，8000）、`agent-runtime`（FastAPI + LangGraph，内部 8001）、`control-plane-consumer`（事件落库）、PostgreSQL、Redis、MinIO。

## 本地开发

```bash
uv sync
pnpm install
uv run ruff check . && uv run pytest
pnpm lint && pnpm test
```

目录结构见 `docs/adr/0002-service-boundaries.md`：`apps/web`、`services/control-plane`、`services/agent-runtime`、`packages/contracts`、`packages/common`、`packages/api-client`、`deploy/`。

> 说明：Docker Hub 已下架 `minio/minio` 官方镜像，Compose 中 MinIO 使用 `bitnamilegacy/minio`（内含 `minio` 与 `mc`），接口与 S3 兼容。
