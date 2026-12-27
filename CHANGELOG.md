# Changelog

All notable changes to Sextans are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Upgrades only make backward-compatible database changes (add column / dual write,
switch reads, drop later), so rolling back to the previous image package does not
require down migrations.

## [0.3.1] - 2026-12-27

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

> 历史语境：下方 0.1.0 条目记录首版的三阶段会话与交接架构；新研发任务已由统一研发任务主助手取代，历史阶段会话与已确认交接只读保留。

## [0.1.0] - 2026-12-19

### Added

- 控制面（Django）：身份与 RBAC、会话与脉络、交接文档、产物与导出、审计日志、SSE 网关、事件消费与 Outbox 中继。
- agent-runtime（FastAPI + LangGraph）：三阶段共用 ReAct graph、自动审核与人工确认、能力（SKILL.md）、交接草稿与下游会话初始化。
- 五个 MCP 领域服务：知识库、化合物库、物性数据库、配方规则库、实验模板库，以及知识库入库 worker。
- 前端工作台：登录、会话、SSE 流式对话、查询记录、产物卡片、交接与脉络、实验方案导出。
- 部署与运维：nginx 统一入口（SSE 关闭缓冲）、全部服务 `/healthz` `/readyz` `/metrics`、结构化 JSON 日志与脱敏、Docker 日志轮转、离线交付包（镜像打包 + 安装脚本 + SHA256 清单）、pgBackRest PITR 备份与 MinIO mirror、升级/回滚脚本、可选 Prometheus + Grafana profile 与预置 dashboard。
