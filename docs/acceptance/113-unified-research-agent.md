# #113 统一研发主助手验收报告（#126）

本报告是 #126 在合并后的统一版本上执行 #113 验收的结果与证据索引。**#113 保持 OPEN，由维护者完成最终验收与关闭决定；本报告不修改、不关闭任何 GitHub issue。** 报告只陈述功能与不变量结果，不声明任何模型“智能效果提升”（未运行模型效果基准）。

## 1. 基线、版本与执行环境

- 基线：本地 `integration/spec-113` 的 `ed8be3356240d73d3e1bf53ca5c2f5ebdde6aa7c`（原 #126 验收基线为 `90e8304971c202145180ce31481813a10375894f`；本报告已在 #113 全分支 code review 修复后的最终树上复验并更新）。
- 分支/工作树：`worktree-agent-a57d4be9e3892e2d4`（基于上述基线；最终提交 SHA 与工作树状态见交付报告）。
- 运行环境：
  - 共享 Compose 项目 `sextans` 的 Postgres/Redis 仍在宿主端口 `45442`/`46389`；未停止、修改、重建共享服务，也未删除任何卷。
  - 默认端口测试使用本次验收自行启动的临时本地 TCP 转发（`127.0.0.1:5432 → 127.0.0.1:45442`，PID 记录于 `/tmp/agent57_proxy.pid`），测试结束后只停止该自有进程。
  - Redis 使用 `REDIS_URL=redis://127.0.0.1:46389/0`；需要默认端口的 runtime 测试使用代理后的 `127.0.0.1:5432`。
  - 未启动/修改/删除共享 `sextans` 或 #124 `fresh11` 容器、网络与卷；最终树隔离验收如启动新项目，使用独立项目名、端口、子网、卷和自有镜像 tag。
- 本报告中的“真实 Postgres”指连接共享 Postgres 的测试库；新增长结果验收测试的对象存储使用测试配置的 `InMemoryRawObjectStore`，不是真实 MinIO。真实 MinIO 的最终树部署/恢复证据见第 3.9 节，并明确标注执行结果与版本边界。

## 2. 实际执行命令与结果（最终树）

| 命令 | 结果 |
| --- | --- |
| `uv run ruff check .` | `All checks passed!` |
| `REDIS_URL=redis://127.0.0.1:46389/0 DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/sextans POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=5432 POSTGRES_DB=sextans POSTGRES_USER=postgres POSTGRES_PASSWORD=postgres uv run pytest -q`（根目录全量 pytest，含新增验收测试、部署测试与迁移/SQL 测试） | `1273 passed, 77 warnings in 135.81s` |
| `REDIS_URL=redis://127.0.0.1:46389/0 uv run pytest -q deploy/offline/tests` | `118 passed in 9.14s` |
| `REDIS_URL=redis://127.0.0.1:46389/0 DATABASE_URL=... POSTGRES_*=... uv run pytest -q services/agent-runtime/tests/test_issue126_runtime_acceptance.py` | `2 passed`（脚本化模型驱动的公开 MCP、Control Plane ASGI HTTP 档案端点和模型请求边界验收） |
| `uv run sextans-evals validate` | 20/20/20/31 样本有效 |
| `COMPOSE_PROJECT_NAME=sextans113-final-check docker compose -f docker-compose.yml config -q` | 配置校验通过（仅 `config`，未启动共享项目） |
| `pnpm lint` | 通过（api-client `tsc --noEmit`，web `eslint .`） |
| `pnpm typecheck` | 通过（api-client、web） |
| `pnpm test` | `34` 个测试文件、`230 passed`（含新增 409 权威恢复与幂等指纹测试） |
| `pnpm build` | 通过（web `tsc --noEmit && vite build`，57 modules） |
| `pnpm --filter @sextans/web e2e`（默认端口 8010/5173；Playwright 启动自己的 mock API 与 Vite） | `17 passed (21.4s)`，含统一研发工作台、异步操作、领域核验、历史只读路径 |
| `uv run python scripts/export_schemas.py` | 写出 contracts schema；`git status` 无 schema 变化（无契约漂移） |
| `uv run python scripts/generate_api_client.py --check` | `api-client generated file is up to date` |
| `DJANGO_DEBUG=true ALLOW_DEV_DEFAULTS=true ... uv run python services/control-plane/manage.py makemigrations --check --dry-run`（指向隔离验收库，仅检查） | `No changes detected`（无迁移漂移） |
| `./deploy/acceptance/run_final_tree_acceptance.sh --version 0.1.0-agent57d --work-dir dist/final-acceptance/agent57-final4`（最终树隔离离线安装、真实 MinIO/PostgreSQL/Redis 备份恢复、继续消费、真实 `e2e:real`） | 通过；`recovery-report.json` `status: passed`、`duplicate_external_effects: 0`、真实 Playwright `5 passed (2.4m)`；证据路径见 3.9 节 |

说明：`test_issue126_runtime_acceptance.py` 与 `test_team_board_e2e.py`/`test_confirmation_e2e.py` 的运行时验收均使用确定性脚本模型，不代表真实 LLM 效果；真实模型效果未在本报告范围内评估。最终树真实 Docker 离线安装/备份恢复验收结果见 3.9 节。

## 3. #126 验收矩阵（功能、故障、安全、历史迁移）

### 3.1 单一研发任务自由组合工具并按新约束修订，无新阶段/交接

- 新增：`services/agent-runtime/tests/test_issue126_runtime_acceptance.py::test_research_task_combines_all_domains_and_revises_plan_without_handoff`。
  - 通过真实 HTTP MCP 应用组合 `search_knowledge`（文献）、`search_compounds`（分子）、`validate_formulation`（配方）、`render_experiment_plan`（材料/实验方案）。
  - 同一 `research_task` 线程发起两次运行：首轮调用四类工具，配方因 PC 比例 0.25 违反规则返回 `passed=False`、`errors>=1` 且无 `artifact_card`；第二轮用户输入新约束（PC 不超过 0.20、闪点约束）后，在同一线程重新检索并修订配方（PC 比例 0.15、水含量 10 ppm），`validate_formulation` 返回 `passed=True`、`errors==0`，生成第二张不同的实验方案卡。
  - 断言 7 个 `TOOL_CALL_COMPLETED` 按序完成；只有 2 张 `experiment_plan` 修订产物；事件中无任何 handoff 类型；快照 `session_kind == "research_task"`、`stage is None`；同一线程有两条用户消息。
  - 该测试使用脚本化模型驱动 ReAct 路径，验证的是工具组合、状态、事件、产物与线程不变量，不是模型效果基准。
- 既有补充：`services/agent-runtime/tests/test_research_task_runtime.py`（任意顺序组合活动、同一线程修订并保留出处、prompt 不含当前阶段/默认分子）；`services/control-plane/tests/test_research_task_api.py::test_user_creates_a_stage_free_research_task_and_continues_its_main_conversation`、`::test_research_task_revision_preserves_the_superseded_artifact_and_its_provenance`。

### 3.2 至少两个异步协作者、看板与直接消息、后台期间用户输入/调整/确认/取消，主助手不并发

- `services/agent-runtime/tests/test_team_board_e2e.py::test_two_teammates_message_dependency_release_and_main_summary`：真实 Control Plane ASGI + collaboration MCP + runtime 跨 Redis stream；两个协作者并行执行前置看板任务、交换直接消息、依赖任务在前置完成后释放、主助手输出最终汇总，并断言最大并行前置任务数 `>= 2`。
- `services/agent-runtime/tests/test_confirmation_e2e.py::test_live_parallel_gate_confirm_and_replay`：两个协作者并行，其中一个命中人工门；后台期间用户发送补充消息（主助手仍可接收），先拒绝一门且不产生副作用，再确认另一门并重放同一幂等键，确认工具只执行一次。
- `services/control-plane/tests/test_concurrency_api.py::test_second_message_while_running_enters_mailbox_without_second_run`：主助手运行中第二条用户消息进入 mailbox，不启动第二个主运行。
- `services/control-plane/tests/test_team_board_api.py::test_direct_message_is_idempotent_archived_and_queued_for_a_busy_main`、`::test_user_adjustment_uses_the_main_mailbox_and_rejects_an_out_of_scope_task`、`::test_user_adjustment_checks_task_version_and_preserves_conflict_semantics`：直接消息幂等、归档、忙时排队；用户调整进入主邮箱、跨任务被拒、版本冲突语义保留。
- `services/control-plane/tests/test_collaboration_api.py::test_user_can_list_and_cancel_owned_teammate_but_viewer_cannot_cancel`、`::test_cancelled_work_never_dispatches_and_running_cancel_is_relayed`、`::test_teammate_terminal_event_updates_projection_and_wakes_the_waiting_main`：用户查看/取消协作者权限、取消不派发且运行中继、终态唤醒等待主助手。
- `services/control-plane/tests/test_concurrency_api.py::test_stop_endpoint_cancels_active_run_and_audits`、`::test_stop_endpoint_releases_run_when_runtime_lost_inflight_run`、`::test_stop_endpoint_cancels_interrupted_session`：用户取消路径。
- 前端：`WorkspaceCollaboration.test.tsx`、`MessageStreamCollaboration.test.tsx`、`ConfirmCard.test.tsx`、`Workspace.test.tsx` 等在 `pnpm test` 全通过；Playwright mock `apps/web/e2e/collaboration-workbench.e2e.ts` 验证统一工作台创建任务、异步团队、调整冲突、刷新恢复、跨标签页确认、取消等待操作与协作者、角色权限、历史只读及无障碍布局（7 项）。

### 3.3 同步/异步 MCP、用户输入、人工决定、协作者消息的统一事件顺序与因果

- `services/control-plane/tests/test_event_inbox.py::test_external_input_is_received_once_with_monotonic_task_sequence`：外部输入只入箱一次，任务内单调序号递增。
- `services/control-plane/tests/test_declarative_event_projection.py::test_suggestion_and_decision_enter_existing_task_event_inbox`、`::test_async_envelope_output_remains_audit_data_not_business_projection`、`::test_event_intake_rejects_actor_spoofing_even_with_service_scope`、`::test_event_intake_rejects_forged_tenant_user_and_task_binding`、`::test_declaration_audit_does_not_start_an_extra_main_run`：同步/异步/声明/决定复用统一事件入箱；伪造 actor、租户、用户、任务绑定被拒；声明审计不额外启动主运行。
- `services/control-plane/tests/test_event_transaction_recovery.py::test_run_dispatch_rolls_back_inbox_lease_and_outbox_together`、`::test_unpublished_outbox_is_relayed_after_commit`、`::test_main_run_policy_prioritizes_cancel_and_rejection`、`::test_durable_main_run_preserves_owner_role_for_collaboration_authorization`、`::test_interrupt_dispatch_keeps_distinct_decisions_and_binds_actor_checkpoint`、`::test_run_completed_releases_only_its_own_interrupted_lease`：Inbox/Outbox 事务原子性、提交后中继、取消/拒绝优先、运行租约归属。
- `services/agent-runtime/tests/test_async_operations.py::test_http_operation_event_publisher_sends_authenticated_unified_envelope`、`::test_postgres_operation_store_dedupes_start_and_completion`、`::test_terminal_operation_recovery_replays_until_control_plane_receives_it`、`::test_uncertain_tool_start_is_not_blindly_replayed`、`::test_resume_receipt_survives_orchestrator_restart`：异步操作与统一事件封套、去重、恢复不盲重放、收据跨重启。
- `services/control-plane/tests/test_team_board_api.py::test_team_task_event_replays_through_the_existing_public_sse_reader`、`::test_retry_after_message_commit_failure_reuses_the_same_raw_archive`：看板事件通过既有公共 SSE 读取器重放，提交失败重试复用同一原始档案。

### 3.4 超过 12000 字符的工具结果：裁剪前原始档案、hot-note SQL 模板、memory index 与 raw 工具逐字找回且 hash 一致

- 新增：`services/agent-runtime/tests/test_issue126_runtime_acceptance.py::test_large_tool_result_is_recovered_verbatim_through_hot_note_index_and_raw_mcp`。
  - 真实组件：Postgres 原始档案表 + `DjangoRawArchiveRepository` + `DjangoArchiveRecorder`；Control Plane ASGI 原始档案读取端点；真实 memory MCP 应用（`MemoryApplication`）及 Postgres 索引/查询适配器；`ContextBudget(max_tokens=200000, tool_output_max_chars=12000)`；测试用 `InMemoryRawObjectStore`。
  - `long_report` 超过 12000 字符。首轮工具返回带 `MemoryIndexSuggestion` 的结果封套；运行后断言：
    - 原始档案记录 `payload_text > 12000` 且逐字包含 `long_report`，sha256 与档案记录一致；
    - 进入 prompt 的 ToolMessage 长度 `<= 12000`、为截断信封，且顶层 `mcp_declarations` 保留该结果的 `raw_record_refs`；完整长文本不在 prompt 中；
    - 声明为 `MEMORY_INDEX_SUGGESTED` 待决状态，**未自动执行**索引；
    - 第二轮由 Agent 显式调用 `memory_hot_note_read`（版本 0、note 为空）、`memory_index_create`（引用首轮 raw record，幂等键来自 suggestion）、`memory_hot_note_update`（写入 SQL 模板，不执行 SQL）、再次读 note、按模板调用 `memory_index_query`、再用返回的 `index_id` 与 `record_id` 调用 `memory_raw_record_read`。
  - 断言 `memory_index_query` 调用参数中的 SQL 等于热点笔记保存的模板；raw 工具返回的完整内容与档案一致、sha256 一致、`integrity_verified=True`；索引创建产出 `memory.index.created` 事件；重复 `memory_index_create` 返回同一 `index_id` 且无新事件；长结果工具只调用一次。
- 既有补充：`services/agent-runtime/tests/test_raw_archive.py::test_tool_result_is_archived_before_the_prompt_preview_truncates_it`、`::test_archive_outage_after_a_model_tool_call_prevents_side_effects`、`::test_postgres_archive_is_idempotent_and_survives_event_expiry`；`services/mcp/memory/tests/test_memory_index_public.py::test_public_mcp_index_revision_explicit_template_query_and_complete_raw_read`；`services/mcp/memory/tests/test_hot_note_runtime.py::test_second_native_tool_turn_reads_explicit_note_without_implicit_injection`。

### 3.5 MCP declaration 建议的接受/忽略/重试/重放与 Agent 可控记忆语义，无隐式召回或自动全量语义索引

- `services/agent-runtime/tests/test_declarative_tool_events.py::test_sync_suggestion_is_ignorable_and_acceptance_uses_memory_tool`、`::test_agent_acceptance_calls_existing_memory_tool_once`、`::test_ignore_tool_records_decision_without_calling_index_create`、`::test_conflicting_decision_does_not_replace_first_decision`、`::test_postgres_decision_claim_is_atomic`、`::test_declaration_identity_is_runtime_owned_and_validation_is_not_publication`：建议可忽略；接受通过既有 memory 工具；忽略记录决定且不调用 `index_create`；冲突不覆盖首个决定；Postgres 决策抢占原子。
- `services/agent-runtime/tests/test_declarative_tool_events.py::test_async_completion_uses_same_declaration_conversion_without_duplicate`、`::test_control_plane_wakeup_path_emits_declaration_once`、`::test_recovered_terminal_result_uses_declaration_converter`、`::test_http_domain_mcp_metadata_survives_runtime_accept_and_ignore`：异步完成、控制面唤醒、恢复终态共用声明转换且不重复。
- `services/agent-runtime/tests/test_hot_note_runtime.py::test_second_native_tool_turn_reads_explicit_note_without_implicit_injection`、`::test_basic_prompt_has_usage_but_no_agent_note_contents`：笔记不隐式注入，必须显式工具读取。
- 新增验收测试同时断言：接受决定前热点笔记为空、按 `record_id` 查询索引返回空；仅在 Agent 显式接受建议后才有 v1 笔记与索引；没有自动全量索引。
- `services/mcp/memory/tests/test_memory_index_postgres.py::test_real_postgres_atomic_reference_validation_and_scoped_query`、`::test_concurrent_idempotent_create_has_one_revision_and_event`：真实 Postgres 引用验证、作用域查询、并发幂等仅一版一事件。

### 3.6 多协作者确认/拒绝/重复事件、数据库回滚、对象存储中断、archive fail-closed、恢复无重复副作用

- `services/control-plane/tests/test_confirmation_safety.py::test_confirmation_rejects_stale_version_changed_decision_and_unauthorized_roles`、`::test_pending_teammate_confirmation_outbox_recovers_through_actor_resume`、`::test_cancelled_teammate_cannot_be_resumed`、`::test_teammate_rejection_does_not_claim_main_wait_or_swallow_next_message`、`::test_main_assistant_confirmation_and_idempotent_replay`：过期版本/改变决定/无权角色拒绝、拒绝不抢占主等待、同一幂等键重放。
- `services/agent-runtime/tests/test_confirmation_e2e.py::test_live_parallel_gate_confirm_and_replay`、`::test_live_runtime_archive_outage_prevents_tool_side_effects`：并行人工门确认/拒绝/重放和归档中断阻止工具副作用。
- `services/control-plane/tests/test_raw_archive_api.py::test_staged_object_is_not_retrievable_until_metadata_commits_completion`、`::test_object_and_metadata_failures_are_visible_and_fail_closed`、`::test_object_outage_is_unavailable_and_historical_source_stays_limited`、`::test_completion_outage_is_not_readable_and_reconciliation_exposes_pending_metadata`、`::test_database_append_only_guards_reject_mutation_and_recompletion`：暂存不可读、对象/元数据失败显式且 fail-closed、中断后不可读与待对账可见、数据库只追加防篡改/防重复完成。
- `services/control-plane/tests/test_event_transaction_recovery.py::test_run_dispatch_rolls_back_inbox_lease_and_outbox_together`、`::test_unpublished_outbox_is_relayed_after_commit`；`services/agent-runtime/tests/test_async_operations.py::test_post_success_persistence_failure_recovers_original_mcp_result`、`::test_uncertain_tool_start_is_not_blindly_replayed`：数据库回滚与提交后中继、持久化失败恢复原始结果、不确定启动不盲重放。
- `services/control-plane/tests/test_collaboration_api.py::test_failed_operation_acknowledges_unpublished_dispatch_without_second_effect`、`::test_mailbox_message_waits_for_pending_confirmation_without_rebinding_its_run`、`::test_expired_teammate_is_failed_once_without_starting_another_run`：失败确认不产生第二效果、等待确认时不重绑运行、过期协作者只失败一次。

### 3.7 member/admin/viewer、跨租户、跨任务、恶意 SQL、协作者委派权限矩阵

- `services/control-plane/tests/test_rbac_api.py::test_member_sees_only_own_sessions_and_cannot_read_others`、`::test_admin_sees_all_tenant_sessions_but_not_other_tenants`、`::test_viewer_reads_all_tenant_sessions_but_cannot_write`、`::test_admin_cannot_write_to_other_members_session_but_can_write_own`、`::test_admin_can_inspect_tenant_audit_logs_and_member_is_denied`：角色与跨租户/跨用户读写边界。
- `services/mcp/memory/tests/test_memory_sql.py::test_structured_policy_rejects_non_select_and_escape_paths`、`::test_policy_always_adds_task_scope_and_bounded_limit`、`::test_policy_allows_explicit_fields_task_lookup_and_limit`、`::test_policy_rejects_implicit_unbounded_distinct_and_set_operations`：只读 SQL 策略白名单拒绝非 SELECT、转义路径、隐式无界、DISTINCT、集合运算，并强制任务作用域与上限。
- `services/mcp/memory/tests/test_memory_public_mcp.py::test_only_one_of_two_writers_at_same_version_succeeds`、`::test_sql_templates_are_note_data_and_viewer_cannot_update`、`::test_token_cannot_be_rebound_to_another_task`：同版本并发仅一写者成功、SQL 模板仅为笔记数据且 viewer 不可更新、token 不能跨任务重绑。
- `services/mcp/memory/tests/test_memory_index_public.py::test_public_mcp_rejects_viewer_cross_task_and_unpersisted_tool`、`::test_public_mcp_assigned_teammate_preserves_actor_scope`；`services/mcp/memory/tests/test_memory_index_postgres.py::test_cross_task_reference_atomically_leaves_no_index_or_event`、`::test_read_only_role_blocks_bypass_and_query_scope_hides_other_actor`、`::test_cross_tenant_and_other_actor_references_are_atomic`、`::test_actual_read_role_cannot_bypass_view_or_scan_base_table`、`::test_database_statement_timeout_cancels_a_running_query`、`::test_assigned_teammate_queries_only_own_index_at_database_scope`：viewer、跨任务、跨租户、其它 actor、未持久化工具引用、只读角色绕过、扫描基表、语句超时、委派协作者数据库作用域。
- `services/control-plane/tests/test_collaboration_api.py::test_viewer_admin_other_owner_tool_escalation_and_capacity_are_denied`、`::test_user_can_list_and_cancel_owned_teammate_but_viewer_cannot_cancel`；`services/control-plane/tests/test_team_board_api.py::test_unmet_dependencies_cannot_be_ready_and_users_cannot_be_assignees`、`::test_teammate_cannot_spoof_identity_or_reference_another_tasks_raw_record`、`::test_teammate_cannot_create_a_subtask_under_another_teammates_task`：协作者升级工具、容量、委派任务归属、伪造身份与跨任务原始引用。
- `services/control-plane/tests/test_raw_archive_api.py::test_archive_read_uses_session_roles_tenant_and_task_scope`、`::test_internal_memory_raw_read_preserves_verbatim_content_and_real_user_scope`、`::test_internal_memory_raw_read_binds_teammate_actor_not_only_owner_user`：原始档案按角色、租户、任务、真实用户/协作者 actor 约束。
- 前端 mock e2e `collaboration-workbench.e2e.ts` 的“角色权限在 UI 与 API 层同时生效”场景通过。

### 3.8 历史阶段会话、分叉交接与历史产物只读/可追溯，不伪造丢失字节

- `services/control-plane/tests/test_research_task_api.py::test_legacy_stage_sessions_are_browsable_but_all_writes_and_new_handoffs_are_rejected`、`::test_legacy_stage_creation_and_research_task_handoff_confirmation_are_rejected`、`::test_late_artifact_event_cannot_write_to_a_legacy_stage_session`、`::test_late_runtime_events_cannot_mutate_a_legacy_stage_session`：历史阶段可浏览、所有写入与新交接被拒、迟到事件不写历史。
- `services/control-plane/tests/test_handoff_api.py::test_historical_handoff_is_browsable_without_creating_messages_or_runtime_calls`、`::test_historical_upstream_and_forks_are_read_only_without_new_handoffs`、`::test_lineage_api_returns_recursive_tree_with_forks_and_read_only`、`::test_downstream_context_only_exposes_handoff_and_referenced_artifacts`、`::test_historical_handoff_draft_returns_domain_conflict_before_runtime`、`::test_historical_initialization_retry_is_read_only_and_preserves_handoff`、`::test_historical_runtime_status_cannot_change_initialization_state`、`::test_historical_handoff_document_retains_schema_version`、`::test_historical_handoff_idempotency_keys_remain_scoped_to_their_original_upstream`：历史交接、分叉、血统树只读可追溯；历史草稿在运行时前返回领域冲突；重试/迟到运行状态不改变初始化或交接；幂等键原上游作用域。
- `services/control-plane/tests/test_raw_archive_api.py::test_object_outage_is_unavailable_and_historical_source_stays_limited`、`::test_archive_status_distinguishes_historical_limited_from_object_incomplete`、`::test_message_deletion_and_audit_purge_do_not_touch_raw_archive`：对象不可用时返回不可用且历史来源保持 limited；区分历史受限与对象不完整；删除消息/审计清理不触碰原始档案。
- `services/control-plane/tests/test_session_lineage_guard.py`（根深度、父子深度、同租户父存在、环检测、自父拒绝）；`services/control-plane/tests/test_research_task_migration.py::test_empty_and_populated_databases_upgrade_and_roll_back_without_rewriting_history`：迁移可升/回滚且不改写历史。
- `services/control-plane/tests/test_formulation_artifact.py::test_formulation_artifact_is_read_only_for_downstream_material_session`：历史下游只读产物。
- Playwright `collaboration-workbench.e2e.ts` 的“左侧区分研发任务与历史阶段会话，历史会话只读浏览”通过；`full-flow.e2e.ts` 的“历史初始化失败保留交接文档且没有重试写入入口”通过。

### 3.9 离线安装、备份、恢复、继续消费

- **最终树真实执行结果：通过**。在最终工作树执行：
  `./deploy/acceptance/run_final_tree_acceptance.sh --version 0.1.0-agent57d --work-dir dist/final-acceptance/agent57-final4`
  - 隔离项目：`sextans-final-20261225t203102z-32628`（独立项目名、端口、Compose 子网、卷与镜像 tag `0.1.0-agent57d`；未触碰共享 `sextans` 或 #124 `fresh11` 资源）。API：`http://127.0.0.1:55193`。脚本执行完成后保留该隔离栈与卷供检查；清理只应使用脚本打印的 `docker compose -p sextans-final-20261225t203102z-32628 -f .../install/docker-compose.yml down -v --remove-orphans`（由主会话统一清理）。
  - 离线构建与安装：生成 `dist/final-acceptance/agent57-final4/package/sextans-offline-0.1.0-agent57d.tar.gz` 并通过 `install.sh` 启动隔离栈，所有服务健康；仅在隔离 `.env` 中使用确定性验收夹具 `FAKE_LLM_SCRIPT=delivery_demo`（**不是**真实 LLM 效果评估），并为该隔离栈启用 Vite E2E 来源的 `CSRF_TRUSTED_ORIGINS` 与更高的验收读/写限流。
  - 封存交付证据（公开 API + 人工确认）：`status: passed`；`task_id=01a2aee8-4d25-7625-bad4-8df77a41a32b`、`record_id=3d1dd383-b466-4145-9763-7167bd827faf`、`sequence=234`、`sha256=d8e4601c9d0378ba750bbba7fd79b669a8e992db7b118de9858642ad0008a472`、`byte_length=125`；公开读取含 234 条完整 raw record、热点笔记 `version=1`、1 个记忆索引、2 个已完成协作者、2 个看板任务/2 条消息、14 个确认收据、声明与声明决定；`reconciliation.anomalies` 为空。
  - 真实 PostgreSQL（pgBackRest）+ MinIO 备份与恢复：备份目录 `dist/final-acceptance/agent57-final4/backups/20261225T203402Z-full`（pgBackRest label `20261225-203403F`，234 个对象）；`restore.sh --verify-task-id ... --verify-evidence ... --verify-continued-work` 成功恢复并通过公开读取、持久身份、消费者重放与继续消费校验。`recovery-report.json` 为 `status: passed`、`static_config_is_not_recovery: true`、`durable_identity: true`；`consumer_recovery.duplicate_external_effects: 0` 且重放前后 `inbox_processed`/`task_outbox_published`/`terminal_operations`/`messages`/`tool_calls`/`confirmation_receipts`/`resume_receipts` 计数不变。
  - 恢复后继续消费：`task_id=01a2aeea-9de8-757c-81ff-eef09877b157`、`record_id=d2a2c05d-3089-437e-8085-63dce5eb59dc`、`sequence=192`、同 `sha256` 与 `byte_length=125`；`continued_consumer_recovery.duplicate_external_effects: 0` 且重放前后计数不变。
  - 恢复后真实 Playwright E2E：对恢复后的真实 API 运行 `pnpm --filter @sextans/web e2e:real`，`5 passed (2.4m)`（真实多服务流程、人工确认跨刷新/多标签页、取消等待、断线恢复与多标签页幂等、角色权限与历史只读）。
- 既有单元/本地验证（最终树）：
  - `REDIS_URL=redis://127.0.0.1:46389/0 uv run pytest -q deploy/offline/tests` → 通过（离线包清单/哈希/安装脚本/备份恢复脚本/最终树验收脚本与交付证据稳定性单元测试）。
  - `COMPOSE_PROJECT_NAME=sextans126-acceptance docker compose -f docker-compose.yml config -q` → 配置校验通过。
  - 根目录全量 pytest 包含 `test_research_task_migration.py`、记忆 SQL/索引 Postgres 测试及 #125 工作台后端测试。
  - `uv run sextans-evals validate` → 样本校验通过。
- 历史对照：`fresh11` 的恢复证据来自较早提交与镜像，和最终树不是同一版本，本报告不再把它作为最终树验收依据；最终树结论以上述隔离项目实测为准。

### 3.10 确定性分子/配方 MCP 校验、Agent 修正、原子发布与伪造/复用/篡改/重放

- `services/mcp/formulation-rules/tests/test_formulation_tools.py::test_validate_formulation_failure_returns_report_without_artifact_card`、`::test_validate_and_publish_atomically_persists_one_idempotent_verified_artifact`、`::test_validate_and_publish_rejects_invalid_and_uncovered_proposals`、`::test_publication_rejects_reused_key_viewer_and_cross_tenant_report`、`::test_public_validation_contract_rejects_spoofed_pass_flag`、`::test_validate_and_publish_atomically_persists_one_idempotent_verified_artifact`（重放/重复）、`::test_postgres_concurrent_formulation_replay_returns_one_result`。
- `services/mcp/molecule-properties/tests/test_properties_tools.py::test_compute_properties_is_deterministic_across_calls`、`::test_atomic_molecule_publication_is_idempotent_and_report_is_tenant_scoped`、`::test_publication_persists_failed_and_indeterminate_exploration_cards`、`::test_postgres_rejects_operation_reuse_viewer_and_concurrent_duplicate`。
- `services/control-plane/tests/test_domain_validation_gate.py::test_control_plane_requires_authoritative_report_matching_exact_card`、`::test_editing_verified_artifact_cannot_keep_stale_pass_report`、`::test_authoritative_gate_rejects_payload_edited_after_publication`、`::test_failed_and_indeterminate_explorations_are_not_verified_or_confirmable`、`::test_memory_index_and_sql_summary_cannot_publish_or_mutate_authoritative_report`。
- 新增跨领域验收测试中首轮违约配方返回报告且无 `artifact_card`；修订后通过审核，产生新实验计划而非篡改旧产物。
- Playwright mock `domain-validation.e2e.ts`（不合法提案 → 修正 → 独立确认 → 重放同一产物，伪造与篡改不发布）通过。

### 3.11 测试接缝与脚本化模型边界

- 新增验收测试以公开/服务边界为主：真实 HTTP MCP（compound、knowledge、formulation、templates、memory、collaboration）、Control Plane ASGI HTTP 原始档案列表/详情/raw 字节与会话接口、Redis Streams 事件/消费者、公开事件封套与模型请求边界。测试只把 `ReActGraph`/`RunOrchestrator` 作为组合根注入，不读取私有图快照，不断言私有图节点、私有函数或数据库表布局；长结果验收通过公共 `raw-records` 端点、热点笔记/索引/原始记录 MCP 工具及模型实际收到的截断 prompt 断言，不直接读取 Django 原始档案仓储来解释结果。
- 测试数据库 helper 仅准备测试角色/授权，使真实 PostgreSQL 只读角色、视图作用域与迁移测试可运行。既有仓库测试中包含内部适配器/存储层单元测试（如 `test_raw_archive_api.py` 使用测试存储替换对象存储），这些不是最终树真实部署恢复的替代证据。
- **脚本化模型 vs 真实 LLM**：`test_issue126_runtime_acceptance.py` 的两项验收使用 `ScriptedToolModel` 固定脚本驱动，验证工具组合、线程/事件/产物状态、原始档案/记忆/权限不变量，不是模型效果基准；`test_team_board_e2e.py`、`test_confirmation_e2e.py` 同样使用脚本化模型与本地服务夹具。最终树离线部署验收脚本显式设置 `FAKE_LLM_SCRIPT=delivery_demo`（确定性验收夹具），也不是真实 LLM 评估。真实模型的质量/效果仍需独立基准，本报告不作任何“智能提升”声明。

## 4. 验收中发现并修复的缺陷（#126 范围内）

1. **孤儿/部分配对工具调用进入模型 prompt（对应 #90）**：`services/agent-runtime/runtime_app/context.py` 的上下文窗口选择会保留没有对应 ToolMessage 的 AI tool_calls 或部分配对块。修复为按 `tool_call_id` 成对保留/裁剪，丢弃无结果工具调用块。新增 4 个测试：`test_context_budget.py::test_orphan_tool_call_block_is_excluded_from_the_prompt`、`::test_partial_parallel_tool_results_keep_only_the_paired_call`、`::test_orphan_and_mismatched_tool_results_never_enter_the_prompt`、`::test_interrupted_checkpoint_orphan_tool_call_is_not_sent_to_model`（修复前 4 个失败，修复后通过）。
2. **超过 12000 字符工具结果裁剪后丢失 `mcp_declarations`（含 raw_record_refs）**：`graph.py` 生成截断预览时建议清单排在长结果之后被截掉，Agent 无法看到原始记录引用。修复为 `ContextBudget.truncate_tool_output(..., pinned=...)` 与 `PromptBuilder` 将 `mcp_declarations` 固定在截断信封顶层；新增验收测试验证截断结果中仍可见 `raw_record_refs` 并可据此找回完整原文。
3. **测试数据库缺少只读记忆角色授权**：`services/control_plane_test_database.py` 为测试库补齐 `mcp_memory_read` 角色与 `mcp_memory.memory_index_scoped` 授权，与生产 initdb 保持一致，使真实 Postgres 只读角色/作用域查询测试可执行。
4. **#113 全分支 review 修复（本次）**：取消/租约与 outbox 使用条件 CAS 和 claim-window 取消标记（#84/#95）；运行恢复区分 indeterminate 并发布可解释失败，不盲重放未决工具（崩溃恢复）；确认 UI 遇 409 重取权威会话/确认门并按完整决策指纹复用幂等键（#93）；配方缺失必需/可选工艺参数时规则标记不适用，验证状态为 indeterminate 且不发布为已核验产物；memory SQL 查询支持受控元数据过滤/排序/上限与跨 actor 原始档案作用域；`ActorKind` 收敛跨 runtime/control-plane/memory 的角色判断；新增最终树隔离验收脚本（隔离项目/端口/子网、独立镜像 tag、Vite E2E 来源 CSRF 与验收限流）并修正恢复脚本 `PYTHONPATH`；交付证据改为在终态记录连续稳定 2 秒后再封存，避免晚到协作者记录导致备份/恢复比对漂移。

## 5. 文档与术语清理

已清理仍将新研发任务描述为旧三阶段 loop / 要求新交接的冲突，并保留历史文档的历史语境：

- `GLOSSARY.md`：去除重复能力项；产物定义改为同一研发任务内按引用访问、历史产物按原交接引用只读；`member` 职责明确历史阶段会话只读。
- `README.md`：上下文预算/交接草稿/评测部分明确历史阶段兼容语境；实验材料、配方筛查改为统一研发任务中的活动并标明历史交接只读和 demo 约束；评测数据集/运行器标为 `legacy_stage` 历史回归，指标改名“历史交接草稿质量（仅历史阶段回归）”；E2E 段落区分历史回归；链接本验收报告。
- `CHANGELOG.md`：新增 Unreleased 统一版本摘要与验收报告链接；旧 0.1.0 前增加历史语境说明。
- `docs/adr/0002-service-boundaries.md`、`0003-django-control-plane-and-langgraph-runtime.md`、`0005-redis-streams-with-transactional-outbox.md`、`0006-auto-mode-with-review-gate.md`：顶部增加历史语境说明，指出原三阶段/交接表述为历史，统一新任务以 ADR-0008/0009/0011 为准，同时保留仍有效的服务边界、审核与 outbox 原则。ADR-0004 原已有替代说明。
- `deploy/README.md`：队列深度指标区分历史阶段交接兼容指标与知识入库队列。
- `.env.example`：限流写操作说明改为统一研发任务动作；上下文预算注释说明原始档案与历史交接/评测兼容路径。
- `packages/evals/src/sextans_evals/__init__.py`：docstring 改为历史阶段夹具与自动审核策略的离线回归工具。
- `services/agent-runtime/runtime_app/graph.py`：类文档说明统一研发任务与协作者共享图，旧阶段仅历史兼容。

## 6. 相关 issue 逐项核对（不自动关闭）

| Issue | 状态 | 实际证据与剩余边界 |
| --- | --- | --- |
| #83（handoff 首轮失败后初始化状态丢失且无法重试） | 不适用（统一新任务无交接；历史阶段只读保留） | 新研发任务不产生交接；历史初始化重试只读且保留交接：`test_handoff_api.py::test_historical_initialization_retry_is_read_only_and_preserves_handoff`、`::test_historical_runtime_status_cannot_change_initialization_state`；历史会话写入被拒：`test_research_task_api.py::test_legacy_stage_sessions_are_browsable_but_all_writes_and_new_handoffs_are_rejected`。 |
| #84（stale run 状态/租约竞态） | 已覆盖（本次修复） | `DjangoSessionRepository` 的 `set_active_run`/`set_run_state`/`restore_interrupted`/`release_run` 现在按期望 `active_run_id`/状态/认领时间条件更新，失去所有权时不覆盖新运行；`RunRegistry` 对启动中 claim window 拒绝迟到 start 并保持取消标记；控制面 `StopRun` 在 runtime 返回 False 时仅条件写 cancelled，过期 outbox 被退役。新增测试：`test_run_registry.py::test_cancel_during_inflight_start_prevents_side_effects_and_cleans_inflight`、`::test_cancel_before_late_start_blocks_same_run_but_not_new_run`；`test_runtime_http.py::test_cancel_arriving_during_claim_window_reports_not_cancelled_and_prevents_run_start`；`test_concurrency_use_cases.py::test_stop_run_false_race_does_not_cancel_newer_run`、`::test_runtime_start_failure_release_does_not_clobber_newer_run`、`::test_resume_failure_restore_does_not_overwrite_newer_run`、`::test_send_message_cancels_accepted_runtime_run_when_claim_was_lost`；`test_concurrency_api.py::test_stop_endpoint_does_not_clobber_newer_run_when_runtime_reports_false`、`::test_conditional_run_updates_ignore_stale_owner_and_leave_newer_run`、`::test_cancelled_run_pending_outbox_is_retired_without_delivery`；既有乱序事件过滤测试保留。 |
| #88（上下文预算/输出预留与 token 参考） | 部分覆盖 | 预算裁剪与输出预留逻辑存在（`ContextBudget` 输出预留为可用预算的 1/4，配置暴露预算），并有 `test_context_budget.py` 13 项通过；但构造参数仅 `max(1, int(...))` 夹紧而非快速失败，缺少 SMILES/JSON/数值的参考 tokenizer 基准测试。 |
| #90（孤儿/部分配对工具调用发送给模型） | 已覆盖（本次修复） | 见第 4 节。4 个新增测试红→绿，全量 pytest 通过；覆盖孤儿调用、部分并行结果、不匹配结果及中断 checkpoint。 |
| #91（交接草稿保留长会话早期结论与信息损失可见） | 不适用（统一新任务无交接草稿；历史交接只读） | `test_handoff_api.py::test_historical_handoff_draft_returns_domain_conflict_before_runtime`、`test_research_task_api.py::test_legacy_stage_creation_and_research_task_handoff_confirmation_are_rejected`；既有历史草稿预算测试保留为历史回归。 |
| #93（人工确认 409 后 UI 状态/幂等键） | 已覆盖（本次修复） | 后端跨任务确认作用域与版本/指纹/actor 拒绝：`test_confirmation_safety.py::test_cross_task_confirmation_url_cannot_trigger_side_effects`、`::test_main_assistant_confirmation_and_idempotent_replay` 等。前端 `Workspace.tsx::resolveInterrupt` 遇 409 不再猜测状态，而是重取权威会话与 pending confirmations、恢复运行/等待操作/新确认门，并保留流序列防护；幂等键按 session/interrupt/action/decision 完整指纹复用，编辑决策生成新键，成功后清理、非 409 错误保留重试。新增组件测试：`Workspace.test.tsx` 的 `refetches authoritative session state after a 409 instead of guessing idle`、`restores a newer pending confirmation returned by the 409 refetch`、`uses a distinct idempotency key when the confirmation decision changes`。 |
| #95（停止/取消与 claim 窗口竞态） | 已覆盖（本次修复） | 见 #84：`RunRegistry` 在 runtime claim window/迟到 start 中记录取消并拒绝副作用，主运行在尚未启动时让 `cancel` 返回 False 并由控制面条件取消，避免会话卡死；`StopRun` 与 `RecordSessionStatus` 使用条件更新不覆盖新运行/新状态。相关测试见 #84 行，并保留 `test_concurrency_api.py::test_stop_endpoint_cancels_active_run_and_audits`、`::test_stop_endpoint_releases_run_when_runtime_lost_inflight_run`、`::test_stop_endpoint_cancels_interrupted_session`。 |
| #105（增大上下文预算后从 checkpoint 复用更完整内容） | 部分覆盖/被新架构部分替代 | 完整原始工具结果在裁剪前写入追加式原始档案（`test_raw_archive.py::test_tool_result_is_archived_before_the_prompt_preview_truncates_it` 等），并可通过 hot-note SQL 模板 + memory index + raw 工具逐字找回（本报告 3.4 新测试）；但 checkpoint 中 ToolMessage 仍保存截断预览，未实现“增大预算后从 checkpoint 复用更完整内容”的旧路径，原始语义由原始档案 + Agent 显式记忆工具承担。 |
| #124（离线部署/备份恢复/继续消费最终树验证） | 已覆盖（本次最终树真实运行通过） | 最终树隔离验收脚本 `deploy/acceptance/run_final_tree_acceptance.sh --version 0.1.0-agent57d --work-dir dist/final-acceptance/agent57-final4` 完成离线构建/安装、真实 MinIO/PostgreSQL 全量备份恢复、公开与持久身份校验、消费者重放、`--verify-continued-work` 继续消费及恢复后真实 `e2e:real`；隔离项目 `sextans-final-20261225t203102z-32628`，`recovery-report.json` 为 `status: passed`、`duplicate_external_effects: 0`。详见 3.9 节。 |
| #126（#113 统一研发主助手验收） | 已覆盖（最终树复验通过） | 验收矩阵见第 3 节；最终树离线安装/真实备份恢复/继续消费与真实 `e2e:real` 结果见 3.9 节；仍保留的限制见第 7 节；#113 关闭决定仍由维护者完成。 |
| #113 | 保持 OPEN | 本报告只提供 #113/#126 验收证据；最终关闭由维护者完成。 |

## 7. 未执行项与明确限制

- 未执行浏览器人工视觉检查；自动 Playwright mock e2e 与恢复后真实栈 `e2e:real` 均通过。
- 未运行任何 LLM/模型效果或“智能提升”基准；本报告不作此类声明。
- 未修改、关闭、评论任何 GitHub issue，未 push，未创建 PR；未停止/修改共享 `sextans` 服务或 #124 `fresh11` 资源。最终树验收栈 `sextans-final-20261225t203102z-32628` 与卷留待主会话统一清理。
- 新增验收中跨领域测试使用脚本化模型和内存领域仓储，长结果测试使用真实 Postgres 元数据/记忆 MCP 与测试用内存对象存储；本报告另以最终树真实 MinIO/PostgreSQL/Redis 隔离栈验证离线安装、备份恢复与继续消费，对象存储故障注入语义仍由既有原始档案 API 测试覆盖。

## 8. 维护者验收建议

1. 最终树隔离验收已通过；维护者可在具备 Docker daemon/Compose 与构建网络的特权验收机上按需复跑 `./deploy/acceptance/run_final_tree_acceptance.sh`（可用 `--dry-run` 预检隔离计划；需要独立镜像 tag 时加 `--version <unique-version>`），并检查/清理本报告 3.9 节列出的隔离栈与证据。脚本默认拒绝共享 `sextans` 项目，不继承共享环境，且不会自动删除容器或卷。
2. 对 #88/#105 的剩余边界逐项决定是否另开/继续实现；#84/#93/#95 已在本次修复中覆盖并有回归测试，仍由维护者确认是否关闭相应 issue。
3. 如接受当前统一版本语义与上述限制，再由维护者关闭 #113。
