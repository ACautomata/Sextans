# 离线升级与回滚演练记录（Upgrade / Rollback Drill）

目标：验证全新安装使用默认 `WEB_EDGE_IP`（`.2`）时不会与 Docker 动态地址分配冲突；验证离线包升级会同步新版本的 `docker-compose.yml` 与 `deploy/`（含 bind mount 文件），生产 `.env` 除 `SEXTANS_VERSION` 外不被覆盖；并验证回滚会把部署定义与镜像一起恢复到匹配版本且不破坏升级后写入的数据。

建议频率：每次发布前，或改动 `docker-compose.yml` / `deploy/` 下 bind mount 文件后。

## 最近一次记录

- 日期：2026-12-28（UTC 2026-12-27 17:25–17:35）
- 环境：Docker 29.5.2 / Docker Compose v5.5.1；隔离 Compose 项目 `sextans81drilltopo`（独立容器、网络、卷、子网 `10.231.90.0/24`、loopback 端口 63330–63339），不触碰共享 `sextans` 项目。
- 关键配置：`WEB_EDGE_IP=10.231.90.2`（与默认值同段低位 `.2`，未使用高位地址规避）；`TRUSTED_PROXY_CIDRS` 未在 `.env` 中设置，由 compose 默认推导。
- 版本：全新安装 `0.3.2`（新拓扑：`edge` 带固定 IPAM 子网、`web` 静态 `WEB_EDGE_IP`、控制面默认 `TRUSTED_PROXY_CIDRS=<WEB_EDGE_IP>/32`）；以及 `0.3.1`（旧拓扑：`default` 带固定 IPAM 子网、`edge` 动态、`web` 动态地址、控制面默认信任整段 `COMPOSE_SUBNET`）升级到 `0.3.2` 后回滚到 `0.3.1`。
- 结论：**通过**。全新安装、旧拓扑升级与回滚均使用 `.2` 成功；拓扑检测、子网预检、带排除静态地址 `--ip-range` 的 `edge` 网络预建、按旧定义 `down --remove-orphans` 重建网络（保留命名卷）、镜像/拓扑切换、`.env` 仅 `SEXTANS_VERSION` 变化且回滚后字节级恢复、升级后标记数据在回滚后保留，以及健康检查与冒烟均通过。
- 证据目录：`/tmp/sextans-issue-81/drill-topology-evidence/`（临时证据，未入库）：`initial.env`（0600）、`initial.env.sha256`、`old-package-verify.txt`、`new-package-verify.txt`、`fresh-install-0.3.2.log`、`after-fresh-install-0.3.2.txt`、`smoke-fresh-install-0.3.2.log`、`install-0.3.1.log`、`baseline-0.3.1.txt`、`baseline-0.3.1.env`、`bootstrap.txt`、`upgrade.log`、`after-upgrade-0.3.2.txt`、`env-diff-after-upgrade.txt`、`marker-after-upgrade.txt`、`rollback.log`、`after-rollback-0.3.1.txt`、`marker-after-rollback.txt`。

### 演练包构造（如实说明）

- `0.3.1` 包：由 `git archive origin/develop`（提交 `71b8114`，`VERSION=0.3.1`）按旧 `build_package.sh` 打包，镜像取自本机已有 `sextans-*:0.3.1`；manifest 校验通过（`verified 62 files for sextans-offline 0.3.1`）。
- `0.3.2` 包：`docker-compose.yml`、`deploy/`、`README.md`、`.env.example`、`VERSION` 与 `CHANGELOG.md` 取自本分支工作树；包副本中的 `## [Unreleased]` 标题改为 `## [0.3.2] - 2026-12-27`（仅用于通过 `check-changelog`，工作树 `CHANGELOG.md` 保持 `Unreleased`）。为保证不重建镜像，把已有 `sextans-*:0.3.1` 临时打标签为 `:0.3.2` 并写入 `images.tar`；演练结束后删除这些临时标签，已有 `:0.2.0`/`:0.3.0`/`:0.3.1` 与第三方镜像未删除。manifest 校验通过（`verified 73 files for sextans-offline 0.3.2`）。
- 因应用镜像内容与 0.3.1 相同，数据库迁移与 alembic 均为 no-op；本演练验证的是安装/升级/回滚脚本、拓扑检测、预检、网络与地址分配、卷与数据保留、`.env` 保护、镜像切换、健康检查与冒烟，不验证镜像内应用代码差异。

### 根因与脚本修正（默认 `.2` 的确定性处理）

1. 拓扑重建/全新安装后，Docker 动态 IPAM 从子网最低空闲地址开始分配；若基础设施容器先于静态 `web` 获得地址，最低的 `.2` 会被动态容器占用，随后 `web` 请求静态 `WEB_EDGE_IP=10.231.90.2` 时报 `Address already in use`。单纯把 `web` 与基础设施放进同一个 `docker compose up --no-deps` 批次依赖 Compose 对多个服务的启动顺序，实测并不稳定；并且在 `control-plane` 启动前启动 `web` 还会让 nginx 解析不到当前控制面上游。
2. 修正方式（`deploy/upgrade/network_topology.py web-address` + `install.sh` / `upgrade.sh` / `rollback.sh`）：
   - `web-address` 从目标 compose（按 `.env` 与当前 shell 环境解析 `COMPOSE_SUBNET`/`WEB_EDGE_IP`）读取 `web` 的静态 IPv4 地址，并计算同子网内**排除该静态地址**的 `--ip-range`（如 `10.231.90.0/24` 中静态 `.2` 对应动态半段 `10.231.90.128/25`）；无静态 `web` 地址的旧拓扑（退出码 `4`）跳过预建。
   - `upgrade.sh` / `rollback.sh` 在同步与备份前解析该保留地址，拓扑变化时按旧定义 `down --remove-orphans`（不带 `-v`）后，以 `docker network create --driver bridge --subnet ... --ip-range ... --label com.docker.compose.project=<project> --label com.docker.compose.network=edge <project>_edge` 预建 Compose 将复用的 `edge` 网络；随后用 `--no-deps` 启动 `postgres redis minio-permissions minio`（`web` 不放入基础设施批次），等待基础设施健康后单独启动 `minio-init`，继续迁移/逆序重启（拓扑变化时滚动重启跳过 `web`），最后执行 `--force-recreate web` 在 `control-plane` 恢复后启动 `web` 并让 nginx 解析当前上游。
   - `install.sh` 在加载镜像后解析 `web-address` 并预建带排除地址 `--ip-range` 的 `edge` 网络（重装时复用已有网络），以 `--no-deps` 启动 `postgres redis minio-permissions minio`，基础设施健康后单独启动 `minio-init`，迁移完成后 `up -d --no-build --pull never` 启动全部服务，再 `--force-recreate web`。
   - 所有 `edge` 动态容器（`.128/25` 内）与静态 `web`（`.2`）因此不再竞争同一地址；该方案不修改上游 compose 拓扑与默认 `WEB_EDGE_IP` 值。脚本测试覆盖了预建网络参数/顺序、基础设施与 `minio-init` 批次、拓扑变化时跳过 `web` 重启、`--force-recreate web` 及 `web-address` 解析/失败路径。

### 环境与基线

- 安装目录 `.env` 由 `0.3.1` 包 `.env.example` 加 `initial.env` 覆盖项生成（权限 0600）：`COMPOSE_PROJECT_NAME=sextans81drilltopo`、`COMPOSE_SUBNET=10.231.90.0/24`、`WEB_EDGE_IP=10.231.90.2`、未设置 `TRUSTED_PROXY_CIDRS`、`DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false`、`SEED_DEMO=false`、真实密钥与 loopback 端口 63330–63339。
- 0.3.1 安装后基线（`baseline-0.3.1.txt`、`install-0.3.1.log`）：
  - `VERSION=0.3.1`；旧 compose SHA256 `c0b5e26df2094410c75b28b7c71a00c432737b2528db6acec4e5439884b74ff5`（`default` 带固定 IPAM、`internal`、`edge` 无 IPAM；`web` 为 `networks: [edge]`）。
  - 实际网络只有 `<project>_edge`（动态 `172.19.0.0/16`）与 `<project>_internal`（`172.18.0.0/16`）；旧 compose 声明的 `default` 未被实际创建。
  - `web` 镜像 `sextans-web:0.3.1`，动态地址 `172.19.0.18`，无静态 `IPAMConfig`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.231.90.0/24`（旧 compose 默认整段 `COMPOSE_SUBNET`）。
  - `install/.env` SHA256 `a7de447bcc79d9c370f8b425cd209a09e12f46a217d5e873859fe9bc807defbb`（保存为 `baseline-0.3.1.env`）；`web /healthz`、`control-plane /readyz` 均为 200。
- 0.3.2 包 compose SHA256 `08f2164200603e1876efb7450558ff9dc6267a2ad3edfdd953b07187acc67e67`。

### 执行步骤与结果

1. **全新安装 0.3.2（`fresh-install-0.3.2.log`、`after-fresh-install-0.3.2.txt`、`smoke-fresh-install-0.3.2.log`）**：`install.sh --package sextans-offline-0.3.2.tar.gz --install-dir <install-fresh> --env-file initial.env`。成功完成：`edge` 预建为 `Subnet=10.231.90.0/24 IPRange=10.231.90.128/25 Gateway=10.231.90.128`（labels 含 compose project/network）；`web` 静态 `IPAMConfig={"IPv4Address":"10.231.90.2"}`，其余 18 个动态容器位于 `10.231.90.129`–`10.231.90.146`，无地址冲突；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.231.90.2/32`；运行中的 `sextans-*` 镜像均为 `:0.3.2`；最终 `all services healthy`、operations 输出 `{"status": "ok", ...}`；`smoke.sh` 退出 0 输出 `smoke verification passed`，`web /healthz`、`/readyz`、`control-plane /readyz` 均 200。安装后清理该隔离项目（`down -v --remove-orphans`）再开始旧版本基线。

2. **旧版本安装与引导（`install-0.3.1.log`、`baseline-0.3.1.txt`、`bootstrap.txt`）**：按上节基线安装 0.3.1；随后按手册把 0.3.2 包的 `upgrade.sh`、`rollback.sh`、`deployment_sync.py`、`network_topology.py` 一次性复制到 0.3.1 安装目录（哈希与 0.3.2 包逐项一致）。

3. **真实升级（`upgrade.log`、`after-upgrade-0.3.2.txt`、`env-diff-after-upgrade.txt`、`marker-after-upgrade.txt`）**：退出码 0，耗时约 1 分钟（含全量备份约 3 秒）。输出 `compose network topology changed: network 'default' removed; network 'edge' ipam subnet added: 10.231.90.0/24; service 'web' ipv4_address on network 'edge' changed from none to 10.231.90.2`；预检通过（`COMPOSE_SUBNET=10.231.90.0/24 WEB_EDGE_IP=10.231.90.2 is available for the compose edge network`）；备份、加载镜像、同步部署定义后按旧定义 `down --remove-orphans`（无 `-v`）停止并移除旧容器与旧网络，`docker network create` 预建 `edge`（日志中可见返回的网络 ID），以新 compose 启动基础设施（不含 `web`）并等待健康后启动 `minio-init`，迁移 no-op，滚动重启除 `web` 外的服务，最后 `--force-recreate web`；最终 `all services healthy`、operations preflight `ok`、`smoke verification passed`、`upgraded 0.3.1 -> 0.3.2`。
   - 升级后：`VERSION=0.3.2`；安装 `docker-compose.yml` SHA256 `08f21642…7e67` 与 0.3.2 包一致；`.sextans-previous-deploy` 保存 0.3.1 compose（`c0b5e26d…b74ff5`）。
   - 网络：`<project>_edge` 子网 `10.231.90.0/24`、`IPRange=10.231.90.128/25`、`Gateway=10.231.90.128`，`<project>_internal` 存在，`<project>_default` 不存在。
   - `web` 镜像 `sextans-web:0.3.2`，edge 地址与 `IPAMConfig.IPv4Address` 均为 `10.231.90.2`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.231.90.2/32`（`.env` 未设置该键，证明默认推导生效）。
   - 运行中的 `sextans-*` 镜像均为 `:0.3.2`；命名卷 `pgdata`/`redisdata`/`miniodata`/`pgbackrest-repo` 全部保留；`sextans` 数据库创建 `drill_topology_marker` 并插入 `1 | issue-81-topology-upgrade-2026-12-28`。
   - `.env` 与基线相比仅 `SEXTANS_VERSION: 0.3.1 -> 0.3.2` 一行变化（`env-diff-after-upgrade.txt`）。
   - `web /healthz`、`/readyz`、`/` 均 200，控制面 `/readyz` 200，`/metrics` 的 `sextans_build_info{version="0.3.2"}` 可读取。

4. **真实回滚（`rollback.log`、`after-rollback-0.3.1.txt`、`marker-after-rollback.txt`）**：退出码 0，耗时约 59 秒。输出 `compose network topology changed: network 'default' added; network 'edge' ipam subnet removed: 10.231.90.0/24; service 'web' ipv4_address on network 'edge' changed from 10.231.90.2 to none`；预检通过；目标旧拓扑无静态 `web` 地址，跳过 `docker network create` 预建；加载 0.3.1 镜像并按 0.3.2 旧定义 `down --remove-orphans`；按 0.3.1 compose 创建旧网络并启动基础设施（不含 `web`），健康后启动 `minio-init`，逆序重启跳过 `web`，结束后 `--force-recreate web`；最终 `all services healthy`、`smoke verification passed`、`rolled back 0.3.2 -> 0.3.1`。
   - 回滚后：`VERSION=0.3.1`；安装 `docker-compose.yml` SHA256 回到 `c0b5e26df2094410c75b28b7c71a00c432737b2528db6acec4e5439884b74ff5`（与基线一致）；`.sextans-previous-deploy` 保存 0.3.2 compose（`08f21642…7e67`）。
   - 网络恢复为旧拓扑实际形态：`<project>_edge` 动态子网 `172.18.0.0/16`（无 IPRange），`<project>_internal` `172.19.0.0/16`，`<project>_default` 不存在；`web` 无静态 `IPAMConfig`，动态地址 `172.18.0.20`。
   - `control-plane` 与全部运行中 `sextans-*` 镜像回到 `:0.3.1`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.231.90.0/24`（旧默认）。
   - `install/.env` SHA256 与基线完全一致（`a7de447bcc79d9c370f8b425cd209a09e12f46a217d5e873859fe9bc807defbb`，`cmp` 字节级相同）。
   - `drill_topology_marker` 中 `1 | issue-81-topology-upgrade-2026-12-28` 仍在；`web /healthz`、`/readyz`、`/` 均 200，控制面 `/readyz` 200，`/metrics` 的 `sextans_build_info{version="0.3.1"}` 可读取。

5. **清理**：执行 `docker compose -p sextans81drilltopo -f <install>/docker-compose.yml down -v --remove-orphans` 删除本次隔离项目的容器、网络与卷；删除演练工作目录和临时 `sextans-*:0.3.2` 标签/镜像；保留已有 `:0.2.0`/`:0.3.0`/`:0.3.1` 与第三方镜像；核实共享 `sextans` 项目与 `sextansordertest` 无残留。证据目录保留。

### 覆盖范围说明

- 真实 Docker 演练覆盖：全新安装 0.3.2 使用 `.2` 的地址保留/健康/冒烟；旧拓扑安装到新拓扑升级（拓扑检测、子网预检、按旧定义重建网络、带排除地址 `--ip-range` 的 `edge` 预建、静态地址与 `TRUSTED_PROXY_CIDRS` 默认推导、`.env` 仅版本变化、命名卷与数据保留、镜像切换、健康检查/冒烟）；以及新拓扑回滚到旧拓扑（跳过静态地址预建、反向重建、旧拓扑与镜像恢复、数据保留、`.env` 字节级恢复）。
- 校验失败、预检失败、拓扑比较失败、`web-address` 解析失败、服务启动失败的明确报错与恢复路径由脚本测试覆盖（`deploy/offline/tests/test_upgrade_deployment_sync.py`、`test_deploy_artifacts.py`、`test_network_topology.py` 使用 Docker stub 与故障注入），本次未在真实 Docker 中注入这些故障。
