# 实验模板库（experiment-templates MCP 服务）

`services/mcp/experiment-templates` 以 MCP Streamable HTTP（内部端口 8006，`/mcp`）暴露两个任务导向工具，使用内部 JWT（scope `mcp:templates`，租户来自 token）鉴权，数据存放在 PostgreSQL 的独立数据库 `sextans_mcp_templates`（由登录角色 `mcp_templates` 拥有，Alembic 管理迁移，表位于该库 `public` schema）。

## 工具

- `list_templates()`：列出当前租户可用的实验模板（每个模板的最新启用版本）及其参数定义。返回 `{ ok: true, schema_version, items, total, summary }`；无模板时 `ok: true` + 空列表（不是错误）。
- `render_experiment_plan(template_id, params)`：按模板与参数渲染实验方案，返回 `{ ok: true, schema_version, template_id, template_name, template_version, artifact_card, summary }`。`artifact_card` 为 `experiment_plan` 产物卡片，payload 含 `sections`（章节）、`steps`（步骤）与 `bill_of_materials`（物料清单）。
  - `template_id` 为模板名（使用最新启用版本）或「模板名@版本」（固定版本，如 `electrolyte_preparation@1`）。
  - `params` 常用键：`formulation_name`、`components`（`[{ name, role, ratio }]`）、`process_params`、`batch_size_g`（用于计算物料用量）、`objective`、`evidence_refs`；也接受上游交接 payload 的 `formulation: { components, process_params }` 结构。模板声明的必填参数缺失或类型不符返回 `INVALID_INPUT`。

错误统一返回 `{ ok: false, error: { code, message, retryable, details } }`，错误码为固定枚举（`INVALID_INPUT` / `NOT_FOUND` / `DATA_MISSING` / `TIMEOUT` / `UPSTREAM_UNAVAILABLE` / `RATE_LIMITED`）。

## 数据表

- `template`：`id`、`tenant_id`、`name`、`description`、`body jsonb`、`version`、`active`、`created_at`；`UNIQUE(tenant_id, name, version)`。`body` 保存模板的 `title`、`parameters`、`sections`、`steps`、`bill_of_materials`。

## 版本化模板文件与种子 CLI

- 模板为随服务发布的版本化 YAML 文件：`src/templates/seed/templates/<模板名>/v<版本>.yaml`。当前内置：
  - `electrolyte_preparation` v1、v2（v2 增加质量检验章节与水分检测步骤）
  - `electrode_slurry_preparation` v1
- 容器启动时由 `entrypoint-experiment-templates.sh` 执行 `alembic upgrade head`，并在 `SEED_TEMPLATES=true` 时运行 `templates-seed --tenant-id <uuid>` 幂等加载模板到演示租户（`SEED_TENANT_ID`）。
- 手动加载：`templates-seed --tenant-id <uuid> [--templates-dir <dir>] [--database-url <url>]`。

## 渲染规则

- 占位符语法 `{{ name }}`，支持点号路径（如 `{{ component.name }}`、`{{ component.role_label }}`、`{{ component.ratio_percent }}`、`{{ component.amount }}`）；未提供的占位符渲染为空字符串。
- 派生变量：`formulation_name`、`formulation_summary`、`process_params_summary`、`component_count`；`process_params` 的每个键也可直接作为占位符使用。
- 物料清单条目若引用 `{{ component.* }}`，按配方组分逐项展开；`component.amount = ratio × batch_size_g`（保留两位小数）。
- 模板参数支持 `string` / `number` / `integer` / `boolean` 类型校验与默认值。

## 契约

工具输入/输出与 `experiment_plan` 产物 payload 的 Pydantic 模型定义在 `packages/contracts/src/sextans/contracts/templates.py`，JSON Schema 快照在 `packages/contracts/schemas/`（`uv run python -m sextans.contracts.schema_snapshots` 更新）。
