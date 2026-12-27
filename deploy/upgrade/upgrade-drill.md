# 离线升级与回滚演练记录（Upgrade / Rollback Drill）

目标：验证使用默认同段低位 `WEB_EDGE_IP`（`.2`）时，直接 `docker compose up`、全新安装、离线升级与回滚都不会与 Docker 动态地址分配冲突；验证离线包升级会同步新版本的 `docker-compose.yml` 与 `deploy/`（含 bind mount 文件），生产 `.env` 除 `SEXTANS_VERSION` 外不被覆盖；并验证回滚会把部署定义与镜像一起恢复到匹配版本且不破坏升级后写入的数据。

建议频率：每次发布前，或改动 `docker-compose.yml` / `deploy/` 下 bind mount 文件后。

## 最近一次记录

- 日期：2026-12-28（UTC 2026-12-27 18:20–18:58）
- 环境：Docker 29.5.2 / Docker Compose v5.5.1；隔离 Compose 项目 `sextans81drilltopo`（独立容器、网络、卷），不触碰共享 `sextans` 项目。
- 隔离配置：
  - 基线配置：子网 `10.231.90.0/24`、端口 63330–63339、`WEB_EDGE_IP=10.231.90.2`、`COMPOSE_IP_RANGE=10.231.90.128/25`，用于直接 `docker compose up` 验证。
  - 替代配置：子网 `10.232.90.0/24`、端口 63340–63349、`WEB_EDGE_IP=10.232.90.2`、`COMPOSE_IP_RANGE=10.232.90.128/25`，用于全新安装与升级/回滚验证（演练期间基线子网/端口被同机其他演练资源占用）。
- 关键配置：`WEB_EDGE_IP` 为与默认值同段低位 `.2`，未使用高位地址规避；未在 `.env` 中设置 `TRUSTED_PROXY_CIDRS`，由 compose 默认推导为 `<WEB_EDGE_IP>/32`。
- 版本：直接 `docker compose up` 与全新安装 `0.3.2`（新拓扑：`edge` 带固定 IPAM 子网与 `ip_range`、`web` 静态 `WEB_EDGE_IP`、控制面默认 `TRUSTED_PROXY_CIDRS=<WEB_EDGE_IP>/32`）；以及 `0.3.1`（旧拓扑：`default` 带固定 IPAM 子网、`edge` 动态、`web` 动态地址、控制面默认信任整段 `COMPOSE_SUBNET`）升级到 `0.3.2` 后回滚到 `0.3.1`。
- 结论：**通过**。直接 `docker compose up`、全新安装、旧拓扑升级与新拓扑回滚均使用 `.2` 成功；拓扑检测（含 `ip_range`）、子网/动态范围预检、声明了排除静态地址 `ip_range` 的 `edge` 网络创建与复用校验、按旧定义 `down --remove-orphans` 重建网络（保留命名卷）、镜像/拓扑切换、`.env` 仅 `SEXTANS_VERSION` 变化且回滚后字节级恢复、升级后标记数据在回滚后保留，以及健康检查与冒烟均通过。
- 证据目录：`/tmp/sextans-issue-81/drill-topology-evidence/`（临时证据，未入库）：`initial.env`（0600）、`initial.env.sha256`、`old-package-verify.txt`、`new-package-verify.txt`、`plain-compose-up.log`、`plain-compose-health.log`、`after-plain-compose-0.3.2.txt`、`fresh-install-0.3.2-alt.log`、`after-fresh-install-0.3.2-alt.txt`、`smoke-fresh-install-0.3.2-alt.log`、`alt.env`、`alt.env.sha256`、`rollback2-install-0.3.1.log`、`rollback2-baseline.env`、`rollback2-baseline.sha256`、`rollback2-upgrade.log`、`rollback2-after-upgrade.txt`、`rollback2-marker-create.log`、`rollback2-rollback.log`、`rollback2-after-rollback.txt`。

### 演练包构造（如实说明）

- `0.3.1` 包：由 `git archive origin/develop`（提交 `71b8114`，`VERSION=0.3.1`）按旧 `build_package.sh` 打包，镜像取自本机已有 `sextans-*:0.3.1`；manifest 校验通过（`verified 62 files for sextans-offline 0.3.1`）。
- `0.3.2` 包：`docker-compose.yml`、`deploy/`、`README.md`、`.env.example`、`VERSION` 与 `CHANGELOG.md` 取自本分支工作树；包副本中的 `## [Unreleased]` 标题改为 `## [0.3.2] - 2026-12-27`（仅用于通过 `check-changelog`，工作树 `CHANGELOG.md` 保持 `Unreleased`）。为保证不重建镜像，把已有 `sextans-*:0.3.1` 临时打标签为 `:0.3.2` 并写入 `images.tar`；已有 `:0.2.0`/`:0.3.0`/`:0.3.1` 与第三方镜像未删除。manifest 校验通过（`verified 73 files for sextans-offline 0.3.2`），包内 compose SHA256 为 `7a4323f6c82a26a6414e0094e86365e119e3cd9f7eef7ce5bb7f57654f4db5ba`。
- 因应用镜像内容与 0.3.1 相同，数据库迁移与 alembic 均为 no-op；本演练验证的是 compose 拓扑与网络、安装/升级/回滚脚本、拓扑检测、预检、地址分配、卷与数据保留、`.env` 保护、镜像切换、健康检查与冒烟，不验证镜像内应用代码差异。

### 根因与修正

1. 拓扑重建/全新安装后，Docker 动态 IPAM 从子网最低空闲地址开始分配；若基础设施容器先于静态 `web` 获得地址，最低的 `.2` 会被动态容器占用，随后 `web` 请求静态 `WEB_EDGE_IP=.2` 时报 `Address already in use`。单纯把 `web` 与基础设施放进同一个 `docker compose up --no-deps` 批次依赖 Compose 对多个服务的启动顺序，实测并不稳定；且 `web` 若在 `control-plane` 迁移/启动前启动，nginx 会解析不到当前控制面上游。
2. `docker-compose.yml` 的 `edge` 网络显式声明 `ip_range: ${COMPOSE_IP_RANGE:-172.28.0.128/25}`，让任意直接 `docker compose up`（`make up`、`docker compose --profile vllm up`）也由 Compose 自身创建带排除范围的网络，而不是只在脚本预建网络时生效。
3. 脚本与配置：
   - `deploy/offline/subnet_preflight.py` 校验 `COMPOSE_SUBNET`、`COMPOSE_IP_RANGE` 与 `WEB_EDGE_IP` 三者关系（范围合法、位于子网内、不包含静态地址），冲突时给出精确的 `COMPOSE_IP_RANGE` 修复值；预检 Docker 网络冲突时同时比较 `IPRange`。
   - `deploy/upgrade/network_topology.py` 解析并比较网络 `ip_range` 增删改；`web-address` 使用 compose 解析出的 `COMPOSE_IP_RANGE`（或计算排除静态地址的半段）并校验；`check-network-ipam` 在 `install.sh` 复用已有网络前校验其 subnet 与 ip_range。
   - `install.sh` / `upgrade.sh` / `rollback.sh` 导出有效 `COMPOSE_SUBNET`/`COMPOSE_IP_RANGE`/`WEB_EDGE_IP`，预建与 compose 声明一致的 `edge` 网络（重装复用前校验已有网络）；`upgrade.sh`/`rollback.sh` 在拓扑变化时按旧定义 `down --remove-orphans`（不带 `-v`）后重建，再以 `--no-deps` 启动基础设施（`web` 不放入基础设施批次），基础设施健康后单独启动 `minio-init`，滚动重启跳过 `web`，最后 `--force-recreate web` 在 `control-plane` 恢复后启动；回滚到无静态 `web` 地址的旧拓扑时跳过预建。
   - 全新卷上直接 `docker compose up` 还暴露了 initdb 早期执行 `02-runtime-least-privilege.sql` 与迁移后对象授权的问题：`postgres` 的 initdb 只挂载并执行 `01-schemas.sql` 与 `03-existing-database-provisioning.sql`，建表后的跨 schema 授权保留在迁移后由安装/升级脚本执行的 `02-runtime-least-privilege.sql`；`agent-runtime` 改为在 `control-plane` 健康（其 entrypoint 执行迁移）后启动，避免直接 compose 启动时的新库启动死锁。
   - 该方案不修改默认 `WEB_EDGE_IP=.2`；自定义 `COMPOSE_SUBNET` 的用户须按 `.env.example` 与 `CHANGELOG.md` 升级说明同时设置位于子网内且排除 `WEB_EDGE_IP` 的 `COMPOSE_IP_RANGE`。

### 环境与基线

- 替代配置 `.env`（`alt.env`，权限 0600）字段：`COMPOSE_PROJECT_NAME=sextans81drilltopo`、`COMPOSE_SUBNET=10.232.90.0/24`、`COMPOSE_IP_RANGE=10.232.90.128/25`、`WEB_EDGE_IP=10.232.90.2`、未设置 `TRUSTED_PROXY_CIDRS`、`DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false`、`SEED_DEMO=false`、`LLM_PROVIDER=scripted`、真实演练密钥与 loopback 端口 63340–63349。
- 0.3.1 安装后基线（`rollback2-install-0.3.1.log`、`rollback2-baseline.env`、`rollback2-baseline.sha256`）：
  - `VERSION=0.3.1`；旧 compose SHA256 `c0b5e26df2094410c75b28b7c71a00c432737b2528db6acec4e5439884b74ff5`（`default` 带固定 IPAM、`internal`、`edge` 无 IPAM；`web` 为 `networks: [edge]`）。
  - 实际网络只有 `<project>_edge`（动态 `172.19.0.0/16`）与 `<project>_internal`；旧 compose 声明的 `default` 未被实际创建。
  - `install/.env` SHA256 `8fd70554aaef93aeba3b5c5e06e5282972abb7e35b528e4971eed09e6481e624`；`web /healthz`、`control-plane /readyz` 均为 200。

### 执行步骤与结果

1. **直接 `docker compose up -d`（`plain-compose-up.log`、`plain-compose-health.log`、`after-plain-compose-0.3.2.txt`）**：在 0.3.2 包目录使用基线 `.env` 且不经过任何安装/升级脚本执行 `docker compose up -d`。退出码 0；Compose 自行创建的 `sextans81drilltopo_edge` 为 `subnet=10.231.90.0/24 ip_range=10.231.90.128/25 gateway=10.231.90.128`；`web` 静态地址 `10.231.90.2`，其余 18 个容器动态地址位于 `10.231.90.129`–`10.231.90.146`；`healthcheck.py` 返回 `all services healthy`，`web /` 返回 200。

2. **全新安装 0.3.2（`fresh-install-0.3.2-alt.log`、`after-fresh-install-0.3.2-alt.txt`、`smoke-fresh-install-0.3.2-alt.log`）**：使用替代配置执行 `install.sh --package sextans-offline-0.3.2.tar.gz --install-dir <install-fresh> --env-file alt.env`。预检通过 `COMPOSE_SUBNET=10.232.90.0/24 COMPOSE_IP_RANGE=10.232.90.128/25 WEB_EDGE_IP=10.232.90.2`；`web` 静态 `IPAMConfig={"IPv4Address":"10.232.90.2"}`，其余 18 个容器位于 `10.232.90.129`–`10.232.90.146`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.232.90.2/32`；运行中 `sextans-*` 镜像均为 `:0.3.2`；最终 `all services healthy`、`smoke verification passed`，`web /healthz`、`/readyz`、`control-plane /readyz` 均 200。

3. **旧版本安装与引导（`rollback2-install-0.3.1.log`、`rollback2-baseline.*`）**：用 0.3.1 离线包按替代配置安装旧拓扑基线；随后按手册把 0.3.2 包的 `upgrade.sh`、`rollback.sh`、`deployment_sync.py`、`network_topology.py` 一次性复制到 0.3.1 安装目录（复制前核对哈希与 0.3.2 包一致）。

4. **真实升级（`rollback2-upgrade.log`、`rollback2-after-upgrade.txt`）**：退出码 0。输出 `compose network topology changed: network 'default' removed; network 'edge' ipam subnet added: 10.232.90.0/24; network 'edge' ip_range added: 10.232.90.128/25; service 'web' ipv4_address on network 'edge' changed from none to 10.232.90.2`；预检通过；全量备份、加载镜像、同步部署定义后按旧定义 `down --remove-orphans`（无 `-v`）停止并移除旧容器与旧网络，`docker network create` 预建 `edge`，以新 compose 启动基础设施（不含 `web`）并等待健康后单独启动 `minio-init`；迁移 no-op；滚动重启除 `web` 外的服务，最后 `--force-recreate web`；最终 `all services healthy`、operations preflight `ok`、`smoke verification passed`、`upgraded 0.3.1 -> 0.3.2`。
   - 升级后：`VERSION=0.3.2`；安装 `docker-compose.yml` SHA256 `7a4323f6c82a26a6414e0094e86365e119e3cd9f7eef7ce5bb7f57654f4db5ba` 与 0.3.2 包一致；`.sextans-previous-deploy` 保存 0.3.1 compose（`c0b5e26d…b74ff5`）。
   - 网络：`<project>_edge` 为 `subnet=10.232.90.0/24 iprange=10.232.90.128/25 gateway=10.232.90.128`；`web` 静态地址与 `IPAMConfig.IPv4Address` 均为 `10.232.90.2`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.232.90.2/32`（`.env` 未设置该键，默认推导生效）。
   - 运行中的 `sextans-*` 镜像均为 `:0.3.2`；命名卷全部保留；`sextans` 数据库创建 `drill_topology_marker` 并写入 `1 | issue-81-topology-rollback2-2026-12-28`。
   - `.env` 与基线相比仅 `SEXTANS_VERSION: 0.3.1 -> 0.3.2` 一行变化。
   - `web /healthz`、`/readyz`、`/` 均 200。

5. **真实回滚（`rollback2-rollback.log`、`rollback2-after-rollback.txt`）**：退出码 0。输出 `compose network topology changed: network 'default' added; network 'edge' ipam subnet removed: 10.232.90.0/24; network 'edge' ip_range removed: 10.232.90.128/25; service 'web' ipv4_address on network 'edge' changed from 10.232.90.2 to none`；预检通过；加载 0.3.1 镜像并按 0.3.2 旧定义 `down --remove-orphans`；目标旧拓扑无静态 `web` 地址，跳过 `docker network create` 预建；按 0.3.1 compose 启动基础设施（不含 `web`）并等待健康后启动 `minio-init`，逆序重启跳过 `web`，结束后 `--force-recreate web`；最终 `all services healthy`、`smoke verification passed`、`rolled back 0.3.2 -> 0.3.1`。
   - 回滚后：`VERSION=0.3.1`；安装 `docker-compose.yml` SHA256 回到 `c0b5e26df2094410c75b28b7c71a00c432737b2528db6acec4e5439884b74ff5`（与基线一致）；`.sextans-previous-deploy` 保存 0.3.2 compose（含 `ip_range`）。
   - 网络恢复为旧拓扑实际形态：`<project>_edge` 动态子网 `172.19.0.0/16`（无 IPRange），`web` 无静态 `IPAMConfig`，动态地址 `172.19.0.20`。
   - 全部运行中 `sextans-*` 镜像回到 `:0.3.1`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.232.90.0/24`（旧默认）。
   - `install/.env` SHA256 与基线完全一致（`8fd70554aaef93aeba3b5c5e06e5282972abb7e35b528e4971eed09e6481e624`，`cmp` 字节级相同）。
   - `drill_topology_marker` 中 `1 | issue-81-topology-rollback2-2026-12-28` 仍在；`web /healthz`、`/readyz`、`/` 均 200。

6. **清理**：执行 `docker compose -p sextans81drilltopo -f <install>/docker-compose.yml down -v --remove-orphans` 删除本次隔离项目的容器、网络与卷；演练临时 `:0.3.2` 标签与演练工作目录不属于发布产物，在发布前清理；保留已有 `:0.2.0`/`:0.3.0`/`:0.3.1` 与第三方镜像。证据目录保留。

### 覆盖范围说明

- 真实 Docker 演练覆盖：直接 `docker compose up` 由 Compose 自身按 `ip_range` 创建网络且 `web` 取得静态 `.2`；全新安装 0.3.2；旧拓扑安装到新拓扑升级（拓扑检测含 `ip_range`、预检、按旧定义重建网络、带排除地址 `ip_range` 预建、静态地址与 `TRUSTED_PROXY_CIDRS` 默认推导、`.env` 仅版本变化、命名卷与数据保留、镜像切换、健康检查/冒烟）；以及新拓扑回滚到旧拓扑（跳过静态地址预建、反向重建、旧拓扑与镜像恢复、数据保留、`.env` 字节级恢复）。
- 校验失败、预检失败、拓扑比较失败、`web-address`/`check-network-ipam` 解析失败、已有网络不匹配、服务启动失败的明确报错与恢复路径由脚本测试覆盖（`deploy/offline/tests/test_upgrade_deployment_sync.py`、`test_deploy_artifacts.py`、`test_network_topology.py`、`test_subnet_preflight.py`、`test_compose_config_consistency.py` 使用 Docker stub 与故障注入），本次未在真实 Docker 中注入这些故障。
