# 离线升级与回滚演练记录（Upgrade / Rollback Drill）

目标：验证离线包升级会同步新版本的 `docker-compose.yml` 与 `deploy/`（含 bind mount 文件），生产 `.env` 除 `SEXTANS_VERSION` 外不被覆盖；并验证回滚会把部署定义与镜像一起恢复到匹配版本且不破坏升级后写入的数据。

建议频率：每次发布前，或改动 `docker-compose.yml` / `deploy/` 下 bind mount 文件后。

## 最近一次记录

- 日期：2026-12-27（UTC 13:18–13:23）
- 环境：本地 Docker 29.5.2（Docker Compose v2），隔离 Compose 项目 `sextans89drill2712`（独立容器、网络、卷、子网 `10.231.89.0/24` 与 11 个 loopback 端口），不触碰共享 `sextans` 项目。
- 版本：从 `0.2.0` 升级到 `0.3.0`，再回滚到 `0.2.0`。
- 结论：**通过**。升级后新 compose 环境变量与 bind mount 文件均生效，`.env` 仅 `SEXTANS_VERSION` 变化；回滚后镜像、compose 与 bind mount 文件恢复为 `0.2.0` 匹配版本，升级后新增数据仍在。

### 演练包构造（如实说明）

为隔离“部署定义同步”这一待验证行为，两个离线包使用同一批由本分支构建的应用镜像（构建后分别打 `:0.3.0` 与 `:0.2.0` 标签），差异仅在部署定义：

- `0.2.0` 包：由上一版安装脚本（不含部署定义同步）构建；`docker-compose.yml` 的 `control-plane.environment` 不含 `TRUSTED_PROXY_CIDRS`；`deploy/operations/preflight.py`（bind mount 到 operations 服务）带旧版本内容标记。
- `0.3.0` 包：由本分支 `build_package.sh` 构建；compose 含 `TRUSTED_PROXY_CIDRS: ${TRUSTED_PROXY_CIDRS:-${COMPOSE_SUBNET:-172.28.0.0/24}}`；`deploy/operations/preflight.py` 为当前版本内容。

由于应用镜像内容相同，升级中的数据库迁移与 alembic 均为 no-op；本演练验证的是 compose、`.env`、bind mount 文件、备份、健康检查、冒烟与回滚边界，不验证镜像内应用代码差异。

### 执行步骤与结果

1. **安装 0.2.0 生产式配置**

   安装前在安装目录准备好 `.env`（`DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false`、真实 `DJANGO_SECRET_KEY` / `INTERNAL_JWT_SECRET`、已替换的 PostgreSQL 与 MinIO 凭据、`SEED_DEMO=false`，并设置隔离端口、`COMPOSE_SUBNET`、`TRUSTED_PROXY_CIDRS=10.231.89.0/24`，文件权限 `0600`），再执行：

   ```bash
   COMPOSE_PROJECT_NAME=sextans89drill2712 ./deploy/offline/install.sh \
     --package sextans-offline-0.2.0.tar.gz --install-dir <install> --timeout 600
   ```

   结果：退出码 0，全部服务 healthy，operations preflight 返回 `{"status": "ok", ...}`。

2. **升级前基线**（`evidence/baseline-0.2.0.txt`）

   - `VERSION=0.2.0`
   - `install/docker-compose.yml` 中 `TRUSTED_PROXY_CIDRS` 行数为 0
   - control-plane 容器镜像 `sextans-control-plane:0.2.0`，容器环境变量 `TRUSTED_PROXY_CIDRS` 为 `ABSENT`
   - operations-exporter 容器内 `/workspace/preflight.py` SHA256 与宿主机 `install/deploy/operations/preflight.py` 均为
     `88fea7402a62d4d1ae474bc5abb7d6e8097f0c19f8471dfebafb72f79d9fa448`
   - `install/.env` SHA256：`b0699fd4f946f6da6cd37c4038d7268b8a5c56fdba060d23e9b7c98bc9280bf9`

3. **校验新包并一次性更新旧安装目录中的升级脚本**

   `0.2.0` 安装目录中的旧 `upgrade.sh` 不含部署定义同步（`grep -c deployment_sync == 0`）。按 `deploy/README.md`「升级与回滚」的旧版本引导步骤，先校验新包 manifest（`verified 64 files for sextans-offline 0.3.0`），再把新包的 `deploy/upgrade/upgrade.sh`、`rollback.sh`、`deployment_sync.py` 复制到安装目录。

4. **执行真实升级**

   ```bash
   COMPOSE_PROJECT_NAME=sextans89drill2712 \
   BASE_URL=http://127.0.0.1:${WEB_HOST_PORT} API_URL=http://127.0.0.1:${CONTROL_PLANE_HOST_PORT} \
     ./deploy/upgrade/upgrade.sh --package sextans-offline-0.3.0.tar.gz --timeout 600
   ```

   结果（`evidence/upgrade.log`）：退出码 0；实际执行全量备份 `sealed backup complete (full): <install>/backups/20261227T131850Z-full`；`docker load` 载入 0.3.0 镜像；`synced deployment definitions 0.3.0 into <install> (previous 0.2.0 saved in <install>/.sextans-previous-deploy)`；迁移步骤均使用同步后的 compose；滚动重启后 `all services healthy`、operations preflight `ok`、`smoke verification passed`。

5. **升级后验证**（`evidence/after-upgrade-0.3.0.txt`）

   - `VERSION=0.3.0`；`install/docker-compose.yml` 含 `TRUSTED_PROXY_CIDRS`，SHA256 `c0b5e26df2094410c75b28b7c71a00c432737b2528db6acec4e5439884b74ff5` 与新包完全一致
   - 宿主机 `install/deploy/operations/preflight.py` 与容器内 `/workspace/preflight.py` 的 SHA256 均为
     `2d6df63c66c49d607a888a7e0cb4ec1a53d919185afbd7c3df540b4286190e9b`（与新包一致，证明 bind mount 文件随同步与容器重建生效）
   - control-plane 容器镜像 `sextans-control-plane:0.3.0`，容器环境变量 `TRUSTED_PROXY_CIDRS=10.231.89.0/24`（来自生产 `.env`，证明新 compose 变量透传生效）
   - `diff initial.env install/.env` 仅有 `SEXTANS_VERSION: 0.2.0 -> 0.3.0` 一行变化，其余生产配置字节级不变
   - `.sextans-previous-deploy` 保存了 `0.2.0` 的 compose（不含 `TRUSTED_PROXY_CIDRS`）与旧 `preflight.py`
   - `web /healthz` 返回 200

6. **写入升级后新数据**

   在升级后的 PostgreSQL 中创建 `drill_upgrade_marker` 并插入一行：
   `1 | written after upgrading to 0.3.0`（`evidence/new-data-after-upgrade.txt`）。

7. **执行真实回滚**

   ```bash
   ./deploy/upgrade/rollback.sh --package sextans-offline-0.2.0.tar.gz --timeout 600
   ```

   结果（`evidence/rollback.log`）：退出码 0；manifest 校验通过；`docker load` 载入 0.2.0 镜像；同步 `0.2.0` 部署定义并更新 `.env` 的 `SEXTANS_VERSION=0.2.0`；逆序重启后 `all services healthy`、`smoke verification passed`，输出 `rolled back 0.3.0 -> 0.2.0`。

8. **回滚后验证**（`evidence/after-rollback-0.2.0.txt`）

   - `VERSION=0.2.0`；`install/docker-compose.yml` 不含 `TRUSTED_PROXY_CIDRS`，SHA256 `00f3e138b5e53981de22673f6cdb85ee45fa40129ac880445dee3755235b7725` 与 `0.2.0` 包一致
   - 宿主机与容器内 `/workspace/preflight.py` SHA256 均回到 `88fea7402a62d4d1ae474bc5abb7d6e8097f0c19f8471dfebafb72f79d9fa448`
   - control-plane 与 operations-exporter 镜像均为 `:0.2.0`；control-plane 容器环境变量 `TRUSTED_PROXY_CIDRS` 再次为 `ABSENT`（新部署配置未留给旧镜像）
   - `install/.env` 与演练前 `initial.env` 字节级一致（`cmp` 通过）
   - `.sextans-previous-deploy` 保存了回滚前的 `0.3.0` 定义（compose 含 `TRUSTED_PROXY_CIDRS`）
   - `drill_upgrade_marker` 中 `1 | written after upgrading to 0.3.0` 仍存在；`web /healthz` 与 `control-plane /readyz` 均返回 200

9. **清理**

   ```bash
   docker compose -p sextans89drill2712 -f <install>/docker-compose.yml down -v --remove-orphans
   ```

   仅删除本次隔离项目的容器、网络与卷；证据日志保存在演练工作目录（未入库）。

### 覆盖范围说明

- 真实 Docker 演练覆盖：离线包真实安装、真实全量备份、真实升级（compose 变量透传、bind mount 文件、`.env` 保护、版本元数据）、真实回滚（部署定义与镜像匹配、数据保留）与健康检查/冒烟。
- 校验失败、复制失败、服务启动失败的明确报错与恢复路径由脚本测试覆盖（`deploy/offline/tests/test_upgrade_deployment_sync.py` 使用 Docker stub 与故障注入），本次未在真实 Docker 中注入这些故障。
