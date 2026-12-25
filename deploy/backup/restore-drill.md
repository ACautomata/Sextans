# 恢复演练文档（Restore Drill）

目标：验证 PostgreSQL 时间点恢复（pgBackRest PITR）与 MinIO bucket 恢复流程可用，并记录恢复时间（RTO）与数据完整性。

建议频率：每季度一次，或在升级/变更备份配置后执行。演练在测试环境或独立主机上进行，不要在生产栈上直接演练。

## 前置条件

- 已部署的 Sextans 栈健康检查通过。所有命令显式指定 `COMPOSE_PROJECT_NAME` 与 `COMPOSE_FILE`；演练项目必须使用独立容器、网络、数据卷和端口，不能指向共享 PostgreSQL/Redis。
- 命令在安装目录（默认 `/opt/sextans/<version>`）下执行；离线包装机安装见 `deploy/README.md`。
- `pgbackrest-repo` volume 可写；`BACKUP_DIR`（默认 `./backups`）可写。
- 演练前记录基线数据：至少一个演示账号、一个会话与一条消息（`SEED_DEMO=true` 时可用 `demo` / `demo1234` 登录创建）。

## 演练步骤

### 1. 准备基线数据

1. 登录 Web（<http://localhost:8080>）创建一个会话并发送一条消息，记录会话 ID（`S1`）与消息内容。
2. 记录当前 UTC 时间 `T0`（例如 `2026-12-19 08:00:00+00`）。
3. 通过控制面导出一个实验方案（或在 MinIO `artifacts` bucket 中放置一个对象），记录对象 key。

### 2. 执行全量备份

```bash
./deploy/backup/backup.sh --type full
```

确认：

- `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" exec -T -u postgres postgres pgbackrest --stanza=sextans info` 显示新的 full backup 且状态为 `ok`。
- `backups/minio/artifacts` 与 `backups/minio/corpus` 包含基线对象。
- `backups/last-backup.txt` 已更新。

### 3. 制造可恢复的变更

1. 在 Web 中再发送一条消息或创建第二个会话（记录为 `S2`），记录 UTC 时间 `T1`（`T1 > T0`）。
2. 等待约 1 分钟，让 WAL 归档完成（`archive_timeout=60`）。
3. 记录 PITR 目标时间 `T_target`：略晚于 `T0`、早于 `T1`（例如 `T0 + 10s`）。

### 4. 执行时间点恢复

```bash
./deploy/backup/restore.sh --target-time "<T_target>"
```

脚本会先校验目标时间与 pgBackRest 备份（不通过则不会停止任何服务），随后停止全部应用服务（含 `control-plane-celery-worker`）、PostgreSQL 与 Redis，将 `pgdata` 与 Redis 数据快照到 `SNAPSHOT_PARENT/<时间戳>`（默认 `./restore-snapshots/<时间戳>`），调用 `pgbackrest --delta --type=time --target=<T_target> --target-action=promote restore` 恢复，等待 PostgreSQL 就绪（超时视为失败），清空 Redis 中的旧 Streams/队列状态，恢复 MinIO bucket，重启 PostgreSQL 与全部应用服务，并等待健康检查通过。若恢复失败或超时，脚本会从快照回退 `pgdata` 与 Redis 并重启原栈。

### 5. 验证

1. `curl -fsS http://127.0.0.1:8000/readyz` 返回 200 且 `checks` 全部 `ok`。
2. 登录 Web，确认会话 `S1` 与基线消息存在；`S2` 不存在（或 `T1` 之后的数据未恢复），证明 PITR 生效。
3. 确认 MinIO 中基线对象可下载（实验方案导出文件）。
4. 确认审计日志 `audit_log` 中 `T_target` 之前的记录完整，且 `T_target` 之后的记录不存在。
5. 记录恢复耗时（从执行 `restore.sh` 到健康检查通过）作为 RTO 参考。

### 6. 清理与记录

- 演练结束后可重新执行一次全量备份：`./deploy/backup/backup.sh --type full`。
- 在运维记录中登记：演练日期、备份时间点、`T_target`、RTO、验证结果与发现的问题。

## 故障排查

| 现象 | 处理 |
| --- | --- |
| `pgbackrest` 报 stanza 不存在 | 运行 `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" exec -T -u postgres postgres pgbackrest --stanza=sextans stanza-create` 后重新备份 |
| `restore` 报目标时间超出 WAL 范围 | 检查显式项目内 `pgbackrest --stanza=sextans info` 的 WAL 归档范围，确认 `archive_timeout` 与归档状态 |
| 恢复后 `readyz` 中 `postgres` 为 `error` | 查看 `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" logs postgres`，确认数据目录权限与恢复日志 |
| MinIO 恢复后对象缺失 | 检查 `BACKUP_DIR/minio` 内容与 `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" --profile backup run --rm minio-restore` 输出 |
| 恢复失败或 PostgreSQL 就绪超时 | 脚本已自动从 `SNAPSHOT_PARENT/<时间戳>` 回退 `pgdata` 与 Redis 并重启原栈；查看恢复日志，必要时调大 `PG_READY_TIMEOUT` 后重试 |
| 需要恢复到最新备份而非指定时间 | 不传 `--target-time`，执行 `./deploy/backup/restore.sh` |

## 全量档案、协作记忆与消费者验收（#124）

`restore.sh` 的容器健康检查只证明服务启动，不能证明数据可恢复。交付验收必须先用真实公开 API 生成并封存证据，再执行全量备份、隔离环境中的变更、恢复和继续消费：

```bash
export COMPOSE_PROJECT_NAME=sextans-restore-drill
export COMPOSE_FILE="$PWD/docker-compose.yml"
export PYTHONPATH="$PWD/deploy${PYTHONPATH:+:$PYTHONPATH}"
FAKE_LLM_SCRIPT=delivery_demo docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" up -d --no-build agent-runtime
python3 deploy/backup/verify_recovery.py --create-smoke \
  --with-confirmation --compose-file "$COMPOSE_FILE" --project "$COMPOSE_PROJECT_NAME" \
  --evidence /tmp/delivery-evidence.json
./deploy/backup/backup.sh --type full --backup-parent ./backups
./deploy/backup/restore.sh \
  --backup-dir "$(cat backups/last-backup.txt)" \
  --verify-task-id "$(python3 -c 'import json; print(json.load(open("/tmp/delivery-evidence.json"))["task_id"])')" \
  --verify-evidence /tmp/delivery-evidence.json \
  --verify-report /tmp/recovery-report.json \
  --verify-continued-work
```

`delivery_demo` 是显式选择的确定性开发/验收脚本，不影响默认模型行为。它通过现有 MCP 和 API 调用写入工具原始结果、热点笔记及索引、协作者任务。验收比对 raw record 的公开列表、详情、原始字节、SHA256、字节数、完整性与序号，以及热点笔记历史、索引和协作者；`--with-confirmation` 还会通过公开 API 确认真实主助手 gate，并用同一幂等键重放，要求回执一致。恢复后除公开 raw/记忆/协作证据外，还比对 `ReviewConfirmation`、`InterruptResume`、actor/work operation 与已投递 lease，并通过真实 `PostgresOperationStore` 和 `OperationResumeReceiptStore` 重读回执、尝试重复 claim；已投递 lease 必须拒绝再次投递。随后通过真实消费者事务重放一个已处理事件，要求 Inbox/Outbox、消息、工具调用、确认回执和终态 operation 计数均不变；`--verify-continued-work` 继续创建并完成新工作，再次验证无重复外部效果。

### 最终树隔离验收脚本（privileged environment）

最终合并树若需要一次性复验“真实构建离线包 → 隔离安装 → 真实 MinIO/PostgreSQL/Redis 备份恢复 → 恢复后继续消费 / 真实 E2E”，在具备 Docker daemon、Docker Compose 插件与可构建镜像的特权验收机上执行：

```bash
./deploy/acceptance/run_final_tree_acceptance.sh
# 仅查看隔离项目名、端口与步骤（不访问 Docker、不创建文件）：
./deploy/acceptance/run_final_tree_acceptance.sh --dry-run
# 不运行 Playwright 真实 E2E：
./deploy/acceptance/run_final_tree_acceptance.sh --skip-e2e
```

脚本会：

- 默认生成独立项目名 `sextans-final-<UTC时间>-<pid>`，为所有服务分配不同的本机端口和独立 Compose 子网，并把 `COMPOSE_PROJECT_NAME` 写入安装目录 `.env`；拒绝 `sextans`、`sextans124fresh11`、`sextans126-acceptance` 以及已存在的项目名。
- 不继承当前 shell 的 `COMPOSE_FILE`、`COMPOSE_PROJECT_NAME`、备份/恢复目录或宿主机端口变量，避免指向共享 `sextans` 项目或共享卷。
- 构建最终树离线包到 `dist/final-acceptance/<stamp>/package`（默认读取 `VERSION`，可用 `--version` 指定独立包/镜像 tag 以避免覆盖现有本地镜像），安装到同一工作目录下的 `install/`，使用显式开发验收夹具 `FAKE_LLM_SCRIPT=delivery_demo`（确定性脚本，**不是**真实 LLM 效果评估）启动隔离栈。
- 通过公开 API 创建并封存带人工确认的交付证据，执行真实 `pgBackRest` + MinIO 全量备份，再执行恢复、公开/持久身份/消费者重放校验和 `--verify-continued-work` 继续消费验证，最后对恢复后的真实栈运行 `pnpm --filter @sextans/web e2e:real`（可用 `--skip-e2e` 省略）。
- 仅对该隔离项目的 `.env` 追加其 Web/E2E 来源的 `CSRF_TRUSTED_ORIGINS`（Vite 代理会改写 Host，浏览器仍保留自身 Origin）并提高该隔离栈的 `RATE_LIMIT_READ`/`RATE_LIMIT_WRITE`，避免人工确认与逐条公开档案校验触发生产限流；不修改共享 `sextans` 项目或任何其他项目。
- 所有证据保存在工作目录（`delivery-evidence.json`、`continued-evidence.json`、`recovery-report.json`、`backups/`、`restore-snapshots/`、`restore-diagnostics/`）。脚本不会自动删除容器、网络或卷；检查证据后，仅按脚本末尾打印的 `docker compose -p <独立项目> -f <安装目录>/docker-compose.yml down -v --remove-orphans` 清理该隔离项目。

若 Docker CLI/daemon 或 Compose 插件不可用，脚本以非零状态明确失败，不会降级为静态检查或触碰共享项目。当前工作树的最终验收证据与是否已执行该脚本见 `docs/acceptance/113-unified-research-agent.md`。

### 一致性与不可逆边界

- PostgreSQL 是 pgBackRest ACID 物理备份；MinIO 镜像在其后完成，**不是跨数据库和对象存储的分布式事务**。manifest 明确记录两个边界、对象路径、长度与 SHA256，并在停服务前校验。数据库停止点前的对象可能比元数据新，pending/staging 不得被当作完整档案。
- Redis 仅作传输与重放，不作为档案或任务事实来源。恢复时会清除隔离栈的 Redis 旧传输状态；Inbox/Outbox、operation 和消费者回执以 PostgreSQL 为准。不得把这一操作用于共享 Redis。
- raw archive 是 append-only。恢复不更新已确认 raw 内容、哈希或序号，不删除 trajectory，不用 Redis 过期策略做保留政策。对账会报告缺失、长度/哈希异常、无引用 final 对象和过期 staging 对象；自动删除不属于恢复操作。
- `ARCHIVE_WARNING_BYTES` 和 `ARCHIVE_FAIL_CLOSED_BYTES` 均为显式新写入硬门槛；到达 warning 即停止新写入并报警，fail-closed 是更严重状态。须由运维扩容并重新评估阈值，不能通过静默删除档案解除。
- 恢复是对所选备份的时间回退。备份后的数据可能不再出现在恢复后的数据库；对象镜像中保留的较新对象会作为 orphan 异常处理，不能擅自重新关联。失败回滚只回退 PostgreSQL/Redis 快照，必须保留日志和对象 manifest 由人工分析。
- 已有数据库的 initdb 不会自动执行。升级脚本先执行 raw archive 与 memory 索引迁移，再重放幂等的 `02-runtime-least-privilege.sql`。跨 schema 授权由表所有者完成，memory 角色仅有必要的 raw SELECT，无更新/删除权限。
- runtime 的 `operation_event_receipt` / `operation_delivery_receipt` 仅保存工具幂等和投递回执，不是 raw archive。外部 operation 身份采用使用 `ON UPDATE CASCADE` 保留这些引用；旧镜像回滚时只能删除仍为未决占位的记录及其 runtime 回执，不能删除已接受或已完成的 operation。Redis 使用项目独立的 `redisdata` 卷做失败回滚快照，不作为档案事实源。
- 升级或恢复后必须运行 `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" --profile operations run --rm --no-deps operations`，验证缺失服务、bucket 实际 put/get、对象对账、容量和持久化投递状态。`operations-exporter` 只发布元数据指标，不发布 payload、prompt、记忆摘要、SQL 或团队任务正文。

离线包包含 `sextans-operations` 镜像、所有 init/迁移 SQL、运维与恢复脚本。空库安装先执行 control-plane 迁移，再启动 memory 等迁移服务。旧库升级必须保留数据卷，不能用空库重建代替升级测试。
