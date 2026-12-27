# 离线升级与回滚演练记录（Upgrade / Rollback Drill）

目标：验证离线包升级会同步新版本的 `docker-compose.yml` 与 `deploy/`（含 bind mount 文件），生产 `.env` 除 `SEXTANS_VERSION` 外不被覆盖；并验证回滚会把部署定义与镜像一起恢复到匹配版本且不破坏升级后写入的数据。

建议频率：每次发布前，或改动 `docker-compose.yml` / `deploy/` 下 bind mount 文件后。

## 最近一次记录

- 日期：2026-12-28（UTC 2026-12-27 16:14–17:05）
- 环境：Docker 29.5.2 / Docker Compose v5.5.1；隔离 Compose 项目 `sextans81drilltopo`（独立容器、网络、卷、子网 `10.231.90.0/24`、loopback 端口 63330–63339），不触碰共享 `sextans` 项目。
- 版本：`0.3.1`（旧拓扑：`default` 带固定 IPAM 子网、`edge` 动态、`web` 动态地址、控制面默认信任整段 `COMPOSE_SUBNET`）→ 升级到 `0.3.2`（新拓扑：`edge` 带固定 IPAM 子网、`web` 静态 `WEB_EDGE_IP`、控制面默认 `TRUSTED_PROXY_CIDRS=<WEB_EDGE_IP>/32`）→ 回滚到 `0.3.1`。
- 结论：**通过**。拓扑检测、子网预检、按旧定义 `down --remove-orphans` 重建网络（保留命名卷）、升级与回滚后的镜像/拓扑恢复、`.env` 仅 `SEXTANS_VERSION` 变化且回滚后字节级恢复、升级后标记数据在回滚后保留，以及健康检查与冒烟均通过。
- 证据目录：`/tmp/sextans-issue-81/drill-topology-evidence/`（临时证据，未入库）：`initial.env`（0600）、`install-0.3.1.log`、`baseline-0.3.1.txt`、`baseline-0.3.1.env`、`bootstrap.txt`、`upgrade.log`、`after-upgrade-0.3.2.txt`、`env-diff-after-upgrade.txt`、`marker-after-upgrade.txt`、`rollback.log`、`after-rollback-0.3.1.txt`、`marker-after-rollback.txt`、`upgrade-web-edge-ip-10.231.90.2-collision.log`。

### 演练包构造（如实说明）

- `0.3.1` 包：由 `git archive origin/develop`（提交 `71b8114`，`VERSION=0.3.1`）按旧 `build_package.sh` 打包，镜像取自本机已有 `sextans-*:0.3.1`。
- `0.3.2` 包：`docker-compose.yml`、`deploy/`、`README.md`、`.env.example`、`VERSION` 与 `CHANGELOG.md` 取自本分支工作树；包副本中的 `## [Unreleased]` 标题改为 `## [0.3.2] - 2026-12-27`（仅用于通过 `check-changelog`，工作树 `CHANGELOG.md` 未改）。为保证不重建镜像，把已有 `sextans-*:0.3.1` 临时打标签为 `:0.3.2` 并写入 `images.tar`；演练结束后删除这些临时标签与镜像，已有 `:0.2.0`/`:0.3.0`/`:0.3.1` 与第三方镜像未删除。manifest 校验通过（`verified 73 files for sextans-offline 0.3.2`）。
- 因应用镜像内容与 0.3.1 相同，数据库迁移与 alembic 均为 no-op；本演练验证的是拓扑检测、预检、网络重建、卷与数据保留、`.env` 保护、镜像切换、健康检查与冒烟，不验证镜像内应用代码差异。

### 环境与基线

- 安装目录 `.env` 由 0.3.1 包 `.env.example` 加 `initial.env` 覆盖项生成（权限 0600）：`COMPOSE_PROJECT_NAME=sextans81drilltopo`、`COMPOSE_SUBNET=10.231.90.0/24`、`WEB_EDGE_IP=10.231.90.250`、未设置 `TRUSTED_PROXY_CIDRS`、`DJANGO_DEBUG=false`、`ALLOW_DEV_DEFAULTS=false`、`SEED_DEMO=false`、真实密钥与 loopback 端口 63330–63339。
- 0.3.1 安装后基线（`baseline-0.3.1.txt`）：
  - `VERSION=0.3.1`；旧 compose SHA256 `c0b5e26df2094410c75b28b7c71a00c432737b2528db6acec4e5439884b74ff5`（`default` 带固定 IPAM、`internal`、`edge` 无 IPAM；`web` 为 `networks: [edge]`）。
  - 实际网络只有 `<project>_edge`（动态 `172.19.0.0/16`）与 `<project>_internal`（`172.18.0.0/16`）；旧 compose 声明的 `default` 未被实际创建。
  - `web` 镜像 `sextans-web:0.3.1`，动态地址 `172.19.0.15`，`IPAMConfig` 为空；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.231.90.0/24`（旧 compose 默认整段 `COMPOSE_SUBNET`）。
  - `install/.env` SHA256 `ee0f00c2d8d959b7b34450919f0e384af1637eb886976910fb60b53e6995356c`（保存为 `baseline-0.3.1.env`）；`web /healthz`、`control-plane /readyz` 均为 200。

### 关键发现与本分支修正（如实说明）

1. 使用建议的 `WEB_EDGE_IP=10.231.90.2` 首次升级时，`web` 启动报 `Address already in use`：`edge` 网络重建后，Docker 动态分配把最低空闲地址 `.2` 先分给了 `redis`，之后请求静态 `.2` 的 `web` 无法挂载（证据 `upgrade-web-edge-ip-10.231.90.2-collision.log`）。隔离最小实验确认这是新拓扑默认值 `WEB_EDGE_IP=.2` 与 Docker 动态地址分配顺序的冲突，也会影响全新安装与默认 `.2` 配置；本分支未修改上游 compose 拓扑与默认值，演练改用同一子网内的合法高位地址 `WEB_EDGE_IP=10.231.90.250`（避开动态分配起点，仍验证默认推导 `TRUSTED_PROXY_CIDRS=<WEB_EDGE_IP>/32`）。建议后续单独修复默认静态地址或为 `edge` 网络限定动态 `ip_range`。
2. 修正拓扑重建顺序（`upgrade.sh` / `rollback.sh`）：用 `--no-deps` 同批启动 `postgres redis minio-permissions minio web`，确保 `web` 在动态地址分配前预留静态地址；基础设施健康后单独启动 `minio-init`；拓扑变化时在滚动重启结束后执行 `--force-recreate web`，因为 `web` 提前启动时 nginx 已解析 `control-plane` 上游（首次演练中 `/healthz`、`/readyz` 返回 502，重建后恢复 200 且冒烟通过）。脚本测试已覆盖这些顺序。

### 执行步骤与结果

1. **旧版本引导**：0.3.1 安装目录的旧 `upgrade.sh`/`rollback.sh` 不含 `deployment_sync`/`network_topology`，且安装目录无 `subnet_preflight.py`（`bootstrap.txt`）；按手册先把新包的 `upgrade.sh`、`rollback.sh`、`deployment_sync.py`、`network_topology.py` 更新到安装目录（哈希与 0.3.2 包一致）。

2. **真实升级**（`upgrade.log`）：退出码 0。输出 `compose network topology changed: network 'default' removed; network 'edge' ipam subnet added: 10.231.90.0/24; service 'web' ipv4_address on network 'edge' changed from none to 10.231.90.250`；预检通过（`COMPOSE_SUBNET=10.231.90.0/24 WEB_EDGE_IP=10.231.90.250 is available for the compose edge network`）；加载镜像后按旧定义 `down --remove-orphans`（无 `-v`）停止并移除旧容器与旧网络，按新定义创建 `edge=10.231.90.0/24` 与 `internal` 并同批启动基础设施与 `web`；`minio-init` 在基础设施健康后单独启动；迁移 no-op；滚动重启结束后 `--force-recreate web`；最终 `all services healthy`、operations preflight `ok`、`smoke verification passed`、`upgraded 0.3.1 -> 0.3.2`。

3. **升级后验证**（`after-upgrade-0.3.2.txt`、`env-diff-after-upgrade.txt`）：
   - `VERSION=0.3.2`；`install/docker-compose.yml` SHA256 `08f2164200603e1876efb7450558ff9dc6267a2ad3edfdd953b07187acc67e67` 与 0.3.2 包一致；`.sextans-previous-deploy` 保存 0.3.1 compose（`c0b5e26d…b74ff5`）。
   - 网络：`<project>_edge` 子网 `10.231.90.0/24`，`<project>_internal` 存在，`<project>_default` 不存在。
   - `web` 镜像 `sextans-web:0.3.2`，edge 地址与 `IPAMConfig.IPv4Address` 均为 `10.231.90.250`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.231.90.250/32`（`.env` 未设置该键，证明默认推导生效）。
   - 运行中的 `sextans-*` 镜像均为 `:0.3.2`；命名卷 `pgdata`/`redisdata`/`miniodata`/`pgbackrest-repo` 全部保留。
   - `.env` 与基线相比仅 `SEXTANS_VERSION: 0.3.1 -> 0.3.2` 一行变化。
   - 在 `sextans` 数据库创建 `drill_topology_marker` 并插入 `1 | issue-81-topology-upgrade-2026-12-28`（`marker-after-upgrade.txt`）。
   - `web /healthz`、`/readyz`、`/` 均 200，控制面 `/metrics` 可读取 `sextans_build_info`。

4. **真实回滚**（`rollback.log`）：退出码 0。输出 `compose network topology changed: network 'default' added; network 'edge' ipam subnet removed: 10.231.90.0/24; service 'web' ipv4_address on network 'edge' changed from 10.231.90.250 to none`；预检通过；加载 0.3.1 镜像并按 0.3.2 旧定义 `down --remove-orphans`；按 0.3.1 compose 同批启动基础设施与 `web`，基础设施健康后启动 `minio-init`，逆序重启后 `--force-recreate web`；`all services healthy`、`smoke verification passed`、`rolled back 0.3.2 -> 0.3.1`。

5. **回滚后验证**（`after-rollback-0.3.1.txt`、`marker-after-rollback.txt`）：
   - `VERSION=0.3.1`；`install/docker-compose.yml` SHA256 回到 `c0b5e26df2094410c75b28b7c71a00c432737b2528db6acec4e5439884b74ff5`（与基线一致）；`.sextans-previous-deploy` 保存 0.3.2 compose（`08f21642…7e67`）。
   - 网络恢复为旧拓扑实际形态：`<project>_edge` 动态子网 `172.18.0.0/16`，`<project>_internal` `172.19.0.0/16`，`<project>_default` 不存在；`web` 无静态 `IPAMConfig`，动态地址 `172.18.0.4`。
   - `control-plane` 与全部运行中 `sextans-*` 镜像回到 `:0.3.1`；`control-plane` 环境 `TRUSTED_PROXY_CIDRS=10.231.90.0/24`（旧默认）。
   - `install/.env` SHA256 与基线完全一致（`ee0f00c2d8d959b7b34450919f0e384af1637eb886976910fb60b53e6995356c`，字节级相同）。
   - `drill_topology_marker` 中 `1 | issue-81-topology-upgrade-2026-12-28` 仍在；`web /healthz`、`/readyz`、`/` 均 200。

6. **清理**：执行 `docker compose -p sextans81drilltopo -f <install>/docker-compose.yml down -v --remove-orphans` 删除本次隔离项目的容器、网络与卷；删除演练工作目录、临时安装目录和临时 `sextans-*:0.3.2` 标签/镜像；保留已有 `:0.2.0`/`:0.3.0`/`:0.3.1` 与第三方镜像。证据目录保留。

### 覆盖范围说明

- 真实 Docker 演练覆盖：旧拓扑安装到新拓扑升级（拓扑检测、子网预检、按旧定义重建网络、静态地址与 `TRUSTED_PROXY_CIDRS` 默认推导、`.env` 仅版本变化、命名卷与数据保留、镜像切换、健康检查/冒烟），以及新拓扑回滚到旧拓扑（反向重建、旧拓扑与镜像恢复、数据保留、`.env` 字节级恢复）。
- 校验失败、预检失败、拓扑比较失败、服务启动失败的明确报错与恢复路径由脚本测试覆盖（`deploy/offline/tests/test_upgrade_deployment_sync.py` 使用 Docker stub 与故障注入），本次未在真实 Docker 中注入这些故障。
