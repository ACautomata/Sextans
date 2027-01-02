# 配方规则库（formulation-rules MCP 服务）

`services/mcp/formulation-rules` 以 MCP Streamable HTTP（内部端口 8005，`/mcp`）暴露两个任务导向工具，使用内部 JWT（scope `mcp:formulation`，租户来自 token）鉴权，数据存放在 PostgreSQL 的独立数据库 `sextans_mcp_formulation`（由登录角色 `mcp_formulation` 拥有，Alembic 管理迁移，表位于该库 `public` schema）。

## 工具

- `validate_formulation(components, process_params?, name?)`：按当前租户启用的规则校验候选配方的相容性、安全、成本与法规约束。返回 `{ ok: true, passed, report, artifact_card, summary }`；`report` 包含每条规则的 `rule_key`、`category`、`severity`、`passed` 与 `message`。通过全部适用硬约束（`severity=error`）时返回 `formulation_candidates` 产物卡片（含配方组成、配比、工艺参数与规则校验报告）；未通过硬约束、缺少必要输入、规则不适用或规则范围不足时 `passed=false`，只能保留无法判定的探索记录，不发布已核验候选。未通过校验属于正常结果（`ok: true`），不是错误。
- `find_similar_formulations(spec)`：按 `spec.components` 与 `spec.process_params` 对历史配方做确定性相似度打分（组分 Jaccard 相似度 0.7 + 工艺参数一致率 0.3），返回相似配方列表与匹配理由；无结果时 `ok: true` + 空列表。

错误统一返回 `{ ok: false, error: { code, message, retryable, details } }`，错误码为固定枚举（`INVALID_INPUT` / `NOT_FOUND` / `DATA_MISSING` / `TIMEOUT` / `UPSTREAM_UNAVAILABLE` / `RATE_LIMITED`）。

## 数据表

- `formulation`：`id`、`tenant_id`、`name`、`components jsonb`、`spec jsonb`、`source`、`created_at`。
- `rule`：`id`、`tenant_id`、`rule_key`、`description`、`expression jsonb`、`severity`（`error` | `warning`）、`active`、`created_at`；`UNIQUE(tenant_id, rule_key)`。

## 规则表达式

规则表达式为声明式 JSON，由确定性求值器解释，不依赖 LLM：

| `type` | 语义 |
| --- | --- |
| `ratio_sum` | 所有组分配比之和在 `[min, max]` 内 |
| `component_limit` | 匹配 `selector` 的每个组分 `ratio <= max` |
| `component_ratio` | 匹配 `selector` 的组分总配比在 `[min, max]` 内 |
| `component_presence` | 匹配 `selector` 的组分数量在 `[min_count, max_count]` 内 |
| `forbidden_component` | 不得出现匹配 `selector` 的组分 |
| `process_param_range` | 工艺参数 `param` 在 `[min, max]` 内；`required=true` 时缺失为无法判定，否则该规则不适用并记为无法判定；缺失时均不视为通过 |
| `incompatible_pair` | `left` 与 `right` 两个 `selector` 不得同时命中 |

`selector` 支持 `role`、`name_contains`、`name_contains_any`、`name_in`。

## 种子数据与 CLI

- 种子文件：`src/formulation/seed/rules.json`（10 条规则，覆盖相容性、安全、成本、法规四类硬约束与提示）与 `src/formulation/seed/formulations.json`（3 个历史配方）。
- 容器启动时由 `entrypoint-formulation-rules.sh` 执行 `alembic upgrade head`，并在 `SEED_FORMULATION=true` 时运行 `formulation-seed --tenant-id <uuid>` 幂等加载种子数据到演示租户（`SEED_TENANT_ID`）。
- 手动加载：`formulation-seed --tenant-id <uuid> [--rules <json>] [--formulations <json>] [--database-url <url>]`。

## 契约

工具输入/输出与产物卡片 payload 的 Pydantic 模型定义在 `packages/contracts/src/sextans/contracts/formulation.py`，JSON Schema 快照在 `packages/contracts/schemas/`（`uv run python -m sextans.contracts.schema_snapshots` 更新）。
