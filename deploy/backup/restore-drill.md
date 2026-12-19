# 恢复演练文档（Restore Drill）

目标：验证 PostgreSQL 时间点恢复（pgBackRest PITR）与 MinIO bucket 恢复流程可用，并记录恢复时间（RTO）与数据完整性。

建议频率：每季度一次，或在升级/变更备份配置后执行。演练在测试环境或独立主机上进行，不要在生产栈上直接演练。

## 前置条件

- 已部署的 Sextans 栈（`docker compose up -d` 健康检查通过）。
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

- `docker compose exec -T -u postgres postgres pgbackrest --stanza=sextans info` 显示新的 full backup 且状态为 `ok`。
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

脚本会先校验目标时间与 pgBackRest 备份（不通过则不会停止任何服务），随后停止全部应用服务（含 `control-plane-celery-worker`）、PostgreSQL 与 Redis，将 `pgdata` 与 Redis 数据快照到 `BACKUP_DIR/snapshots/<时间戳>`，调用 `pgbackrest --delta --type=time --target=<T_target> --target-action=promote restore` 恢复，等待 PostgreSQL 就绪（超时视为失败），清空 Redis 中的旧 Streams/队列状态，恢复 MinIO bucket，重启 PostgreSQL 与全部应用服务，并等待健康检查通过。若恢复失败或超时，脚本会从快照回退 `pgdata` 与 Redis 并重启原栈。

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
| `pgbackrest` 报 stanza 不存在 | 运行 `docker compose exec -T -u postgres postgres pgbackrest --stanza=sextans stanza-create` 后重新备份 |
| `restore` 报目标时间超出 WAL 范围 | 检查 `pgbackrest --stanza=sextans info` 的 WAL 归档范围，确认 `archive_timeout` 与归档状态 |
| 恢复后 `readyz` 中 `postgres` 为 `error` | 查看 `docker compose logs postgres`，确认数据目录权限与恢复日志 |
| MinIO 恢复后对象缺失 | 检查 `BACKUP_DIR/minio` 内容与 `docker compose --profile backup run --rm minio-restore` 输出 |
| 恢复失败或 PostgreSQL 就绪超时 | 脚本已自动从 `BACKUP_DIR/snapshots/<时间戳>` 回退 `pgdata` 与 Redis 并重启原栈；查看恢复日志，必要时调大 `PG_READY_TIMEOUT` 后重试 |
| 需要恢复到最新备份而非指定时间 | 不传 `--target-time`，执行 `./deploy/backup/restore.sh` |
