# Changelog

All notable changes to Sextans are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Upgrades only make backward-compatible database changes (add column / dual write,
switch reads, drop later), so rolling back to the previous image package does not
require down migrations.

## [0.1.0] - 2026-12-19

### Added

- 控制面（Django）：身份与 RBAC、会话与脉络、交接文档、产物与导出、审计日志、SSE 网关、事件消费与 Outbox 中继。
- agent-runtime（FastAPI + LangGraph）：三阶段共用 ReAct graph、自动审核与人工确认、能力（SKILL.md）、交接草稿与下游会话初始化。
- 五个 MCP 领域服务：知识库、化合物库、物性数据库、配方规则库、实验模板库，以及知识库入库 worker。
- 前端工作台：登录、会话、SSE 流式对话、查询记录、产物卡片、交接与脉络、实验方案导出。
- 部署与运维：nginx 统一入口（SSE 关闭缓冲）、全部服务 `/healthz` `/readyz` `/metrics`、结构化 JSON 日志与脱敏、Docker 日志轮转、离线交付包（镜像打包 + 安装脚本 + SHA256 清单）、pgBackRest PITR 备份与 MinIO mirror、升级/回滚脚本、可选 Prometheus + Grafana profile 与预置 dashboard。
