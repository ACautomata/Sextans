# 恢复演练文档（Restore Drill）

目标：验证 PostgreSQL 时间点恢复（pgBackRest PITR）与 MinIO bucket 恢复流程可用，并记录恢复时间（RTO）与数据完整性。

建议频率：每季度一次，或在升级/变更备份配置后执行。演练在测试环境或独立主机上进行，不要在生产栈上直接演练。

## 前置条件

- 已部署的 Sextans 栈健康检查通过。所有命令显式指定 `COMPOSE_PROJECT_NAME` 与 `COMPOSE_FILE`；演练项目必须使用独立容器、网络、数据卷和端口，不能指向共享 PostgreSQL/Redis。
- 命令在安装目录（默认 `/opt/sextans/<version>`）下执行；离线包装机安装见 `deploy/README.md`。
- `pgbackrest-repo` volume 可写；`BACKUP_DIR`（默认 `./backups`）可写。
- 快照预检要求 `SNAPSHOT_DIR` 所在文件系统至少有 `SNAPSHOT_MIN_FREE_MB`（默认 1024）MB 可用；保留策略由 `SNAPSHOT_RETENTION_COUNT`（默认 3）与 `SNAPSHOT_RETENTION_DAYS`（默认 30）控制。恢复快照不是长期备份，长期保留由 pgBackRest 策略与 `BACKUP_DIR` 封存备份负责。
- `restore.sh` 在标准 rootful Docker 上推荐以 `sudo` 运行（调用用户需能访问 Docker socket；具备 `docker` 组权限的用户也可直接运行）；预恢复快照由宿主调用者写入 `SNAPSHOT_DIR`（默认 `./restore-snapshots/<时间戳>`，以 `0700` 创建），不依赖容器内 postgres uid 对宿主目录的写权限。详见下文「预恢复快照权限模型与真实演练记录」。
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

脚本会先校验目标时间与 pgBackRest 备份（不通过则不会停止任何服务），随后停止全部应用服务（含 `control-plane-celery-worker`）、PostgreSQL 与 Redis，将 `pgdata`（宿主侧重定向写 `.partial` → `tar -tzf -` 校验 → 改名为 `pgdata.tar.gz`）与 Redis 数据快照到 `SNAPSHOT_PARENT/<时间戳>`（默认 `./restore-snapshots/<时间戳>`），调用 `pgbackrest --delta --type=time --target=<T_target> --target-action=promote restore` 恢复，等待 PostgreSQL 就绪（超时视为失败），清空 Redis 中的旧 Streams/队列状态，恢复 MinIO bucket，重启 PostgreSQL 与全部应用服务，并等待健康检查通过。若恢复失败或超时，脚本会从快照回退 `pgdata` 与 Redis 并重启原栈。
成功恢复并完成校验后，脚本按 `SNAPSHOT_RETENTION_COUNT`（默认 3）与 `SNAPSHOT_RETENTION_DAYS`（默认 30）清理 `SNAPSHOT_PARENT` 中的旧快照（保留最近 N 个或 D 天内的快照，当前快照不删）；失败/回滚路径不裁剪快照，当前快照写入 `.keep` 保留回滚与诊断现场。

### 5. 验证

1. `curl -fsS http://127.0.0.1:8000/readyz` 返回 200 且 `checks` 全部 `ok`。
2. 登录 Web，确认会话 `S1` 与基线消息存在；`S2` 不存在（或 `T1` 之后的数据未恢复），证明 PITR 生效。
3. 确认 MinIO 中基线对象可下载（实验方案导出文件）。
4. 确认审计日志 `audit_log` 中 `T_target` 之前的记录完整，且 `T_target` 之后的记录不存在。
5. 记录恢复耗时（从执行 `restore.sh` 到健康检查通过）作为 RTO 参考。

### 6. 清理与记录

- 演练结束后可重新执行一次全量备份：`./deploy/backup/backup.sh --type full`。
- 恢复快照不是长期备份；长期保留仍由 pgBackRest 策略与 `BACKUP_DIR` 封存备份负责。查看保留结果或手工清理：

  ```bash
  # 预览将要删除 / 保留的快照（不删除文件）
  python3 ./deploy/backup/prune_snapshots.py prune --snapshot-parent ./restore-snapshots --dry-run
  # 按默认策略清理（去掉 --dry-run）
  python3 ./deploy/backup/prune_snapshots.py prune --snapshot-parent ./restore-snapshots
  # 回滚/失败或手工标记的快照带 .keep，确认无需保留后手工删除整目录
  rm -rf ./restore-snapshots/<时间戳>
  ```

- `restore-diagnostics/` 不会被自动清理；确认无需排查后手工删除 `./restore-snapshots/restore-diagnostics/<时间戳>`。
- 在运维记录中登记：演练日期、备份时间点、`T_target`、RTO、验证结果与发现的问题。

## 故障排查

| 现象 | 处理 |
| --- | --- |
| `pgbackrest` 报 stanza 不存在 | 运行 `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" exec -T -u postgres postgres pgbackrest --stanza=sextans stanza-create` 后重新备份 |
| `restore` 报目标时间超出 WAL 范围 | 检查显式项目内 `pgbackrest --stanza=sextans info` 的 WAL 归档范围，确认 `archive_timeout` 与归档状态 |
| 恢复后 `readyz` 中 `postgres` 为 `error` | 查看 `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" logs postgres`，确认数据目录权限与恢复日志 |
| MinIO 恢复后对象缺失 | 检查 `BACKUP_DIR/minio` 内容与 `docker compose -p "$COMPOSE_PROJECT_NAME" -f "$COMPOSE_FILE" --profile backup run --rm minio-restore` 输出 |
| 恢复失败或 PostgreSQL 就绪超时 | 脚本已自动从 `SNAPSHOT_PARENT/<时间戳>` 回退 `pgdata` 与 Redis 并重启原栈；查看恢复日志，必要时调大 `PG_READY_TIMEOUT` 后重试 |
| 快照步骤报 `pgdata snapshot failed` | 确认 `SNAPSHOT_DIR` 及其父目录对调用者（`sudo` 时为 root）可写；脚本会删除 `.partial` 并重启原栈，不会保留半成品 |
| 回滚报 `cannot restore pgdata snapshot: ...` / `rollback aborted` | 预恢复快照 `SNAPSHOT_DIR/pgdata.tar.gz` 缺失或无法通过 `tar -tzf -` 校验；回滚会在删除任何 `pgdata` 文件前中止并保留原数据，查看 `SNAPSHOT_PARENT/restore-diagnostics/<时间戳>` 后人工恢复 |
| 需要恢复到最新备份而非指定时间 | 不传 `--target-time`，执行 `./deploy/backup/restore.sh` |
| 预检报 `insufficient disk space for restore snapshot` | 释放 `SNAPSHOT_DIR` 所在文件系统空间，或按实际环境调低 `SNAPSHOT_MIN_FREE_MB`；此时尚未停止任何服务 |
| 报 `invalid SNAPSHOT_RETENTION_COUNT` / `SNAPSHOT_RETENTION_DAYS` / `SNAPSHOT_MIN_FREE_MB` | 这些配置必须是非负整数；按需调整后重试，非法值不会停止服务 |
| 成功恢复后提示 `snapshot retention cleanup failed` / 需要清理旧快照 | 恢复本身已成功；检查 `SNAPSHOT_PARENT` 权限与路径后用 `prune_snapshots.py prune --dry-run` 预览并清理，带 `.keep` 或 `.in-progress`/`.partial` 的快照不会被删除 |

## 预恢复快照权限模型与真实演练记录

### 权限模型

- 预恢复 `pgdata` 快照由宿主调用者写文件：容器只以 `postgres` 用户读取 `/var/lib/postgresql/data` 并把 tar 流写到 stdout（`docker compose ... run -T --pull never --rm --no-deps --user postgres --entrypoint tar postgres -czf - -C /var/lib/postgresql/data .`），宿主重定向到 `SNAPSHOT_DIR/pgdata.tar.gz.partial`。不依赖容器 uid 对宿主目录的写权限。
- `SNAPSHOT_DIR` 以 `0700` 创建（已有目录会收紧为 `0700`）；`pgdata.tar.gz` 以 `umask 077` 创建为 `0600`，仅调用者（`sudo` 时为 root）可读写。
- 快照先写 `.partial`，经 `tar -tzf -` 完整校验后才 `mv` 为 `pgdata.tar.gz`；失败会删除 `.partial` 并重启原栈。
- 回滚先检查归档存在且调用者可读，再 `tar -tzf -` 校验，通过后才以 `postgres` 用户删除并解包 `pgdata`；归档缺失或损坏时在删除前中止，`pgdata` 原样保留，诊断信息保存在 `SNAPSHOT_PARENT/restore-diagnostics/<时间戳>`。

### 真实演练记录（2026-12-27）

环境：Linux 虚拟机（Colima，Ubuntu 24.04.4 LTS，ext4 根文件系统，Docker Engine 29.5.2 rootful，Docker Compose v5.5.1）。演练使用隔离 Compose 项目 `sextans87drill`，源码副本位于 `/opt/sextans-drill`；此前在 macOS 宿主上执行 `sudo` 需要密码，因此在运行 rootful Docker daemon 的 Linux 虚拟机内以 `sudo` 执行，确保宿主目录权限为标准 Linux DAC 语义（非 virtiofs 宽松映射）。

1. 复现旧行为（容器 postgres 写 root 所有的 0755 宿主目录）：

   ```bash
   sudo install -d -m 0755 /opt/sextans-drill/old-snapshot-probe
   sudo env COMPOSE_PROJECT_NAME=sextans87drill SEXTANS_VERSION=0.3.1 \
     docker compose -p sextans87drill -f docker-compose.yml run --pull never --rm --no-deps \
     --user postgres -v /opt/sextans-drill/old-snapshot-probe:/snapshot --entrypoint tar postgres \
     -czf /snapshot/pgdata.tar.gz -C /var/lib/postgresql/data .
   # tar (child): /snapshot/pgdata.tar.gz: Cannot open: Permission denied，退出码 2
   ```

2. 预恢复快照成功（文档推荐的 `sudo` 调用，目标时间位于备份之后、变更之前）：

   ```bash
   sudo env COMPOSE_PROJECT_NAME=sextans87drill SEXTANS_VERSION=0.3.1 \
     ./deploy/backup/restore.sh --target-time "2026-12-27 13:19:22+00" \
     --backup-dir "$(cat backups/last-backup.txt)"
   # 退出码 0，最后输出 restore complete / all services healthy
   ```

   结果：`restore-snapshots/20261227T132012Z` 为 `drwx------ root:root`，`pgdata.tar.gz` 为 `-rw------- root:root`（4551348 bytes，`tar -tzf -` 可完整列出 1584 个条目，无 `.partial` 残留）；`pitr_drill` 表仅保留基线行 `1|baseline-before-backup`，目标时间之后的 `2|after-pitr-target` 已被 PITR 排除；MinIO `artifacts/pitr-drill-baseline.txt` 恢复为 `baseline-object` 且 `verify_restore.py` 校验 `{"status": "verified", "verified_objects": 1}`；`/var/lib/postgresql/data` 及 `PG_VERSION`、`base/1` 属主为 `postgres:postgres`（999:999），`pg_isready` 返回 accepting connections，全部服务健康。

3. 普通调用者（具备 `docker` 组权限、非 root）执行同一恢复（`SNAPSHOT_PARENT=/opt/sextans-drill/normal-restore-snapshots`）：

   ```bash
   COMPOSE_PROJECT_NAME=sextans87drill SEXTANS_VERSION=0.3.1 \
     SNAPSHOT_PARENT=/opt/sextans-drill/normal-restore-snapshots \
     ./deploy/backup/restore.sh --target-time "2026-12-27 13:19:22+00" \
     --backup-dir "$(cat backups/last-backup.txt)"
   # 退出码 0，restore complete / all services healthy
   ```

   结果：`normal-restore-snapshots/20261227T132619Z` 为 `drwx------ junran:junran`，`pgdata.tar.gz` 为 `-rw------- junran:junran`；恢复后数据库同样只含基线行。

4. 快照损坏时回滚在删除 `pgdata` 之前中止：在恢复过程中由后台进程截断新快照，并在末尾传入缺失 `--verify-report` 的 `--verify-task-id` 触发回滚：

   ```bash
   sudo env COMPOSE_PROJECT_NAME=sextans87drill SEXTANS_VERSION=0.3.1 \
     ./deploy/backup/restore.sh --target-time "2026-12-27 13:19:22+00" \
     --backup-dir "$(cat backups/last-backup.txt)" --verify-task-id corrupt-snapshot-drill
   # 退出码 1；stderr：
   # gzip: stdin: not in gzip format
   # cannot restore pgdata snapshot: archive failed readability verification .../pgdata.tar.gz
   # rollback aborted: pgdata snapshot ... could not be restored; see error above
   ```

   结果：`restore-diagnostics/20261227T132155Z/` 保留 `context.txt`、`compose-ps.txt`、`compose-logs.txt`；回滚未删除 `pgdata`，`docker compose start postgres` 后 PostgreSQL 正常启动且 `pitr_drill` 仍为 `1|baseline-before-backup`。

5. 完整快照的真实回滚解包（损坏快照之后以同一命令、无截断，`--verify-task-id intact-rollback-drill` 触发回滚）：退出码 1（仅因注入的验证参数缺失触发回滚），日志无 `cannot restore pgdata snapshot` 错误；回滚解包后 `/var/lib/postgresql/data`、`PG_VERSION`、`base`、`base/1` 及顶层文件属主均为 `postgres:postgres`（999:999），`pg_isready` 正常、`pitr_drill` 仅含基线行，`deploy/offline/healthcheck.py` 输出 `all services healthy`。

> 遗留（不在 #87 范围）：上述真实环境中 `sudo ./deploy/backup/backup.sh --type full` 的 MinIO mirror 容器（`bitnamilegacy/minio`，uid 1001）无法写入 docker 以 root 0755 自动创建的 `${BACKUP_DIR}/minio`，备份在 `mkdir: cannot create directory '/backup/minio/artifacts': Permission denied` 失败；本次演练以临时 compose 副本给 `minio-mirror` 增加 `user: "0:0"` 完成备份前置条件（`backup manifest verified: 20261227T131914Z-full`），未修改仓库内 `backup.sh`/`docker-compose.yml`。存量 pgBackRest repo 属主迁移同样另行处理。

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

若 Docker CLI/daemon 或 Compose 插件不可用，脚本以非零状态明确失败，不会降级为静态检查或触碰共享项目。是否已执行该脚本以最终验收记录为准。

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
