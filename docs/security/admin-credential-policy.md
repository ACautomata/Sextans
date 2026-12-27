# 管理员口令、凭据输入与数据库 URL 凭据：来源核查与决策

核查日期：2026-12-27。维护者要求基于 Anthropic、OpenAI 最新公开资料及权威密码学认证指南重新核查；以下是实际查阅的来源，区分可验证事实、厂商特定方案与本项目适用建议。

## 可验证的权威基线

- **NIST SP 800-63B-4**（2025-07-31 发布，https://doi.org/10.6028/NIST.SP.800-63B-4 ，https://pages.nist.gov/800-63-4/sp800-63b.html ）§3.1.1.2：
  - 单因子口令最小 15 个字符/码点；仅作为多因子一部分的口令最小 8 个码点；应允许至少 64 个码点；每个 Unicode 码点计为一个字符。
  - 应接受可打印 ASCII、空格和 Unicode；不得施加字符类型组合规则；不得要求定期更换口令（除非有泄露证据）。
  - 设立或修改口令时应将**整条口令**与已知常用、预期或已泄露口令的阻断列表比较；拒绝时说明原因并给出引导。不得只比较子串。
  - 口令须加盐哈希存储（盐至少 32 位、每个口令唯一），使用经批准的、工作因子尽可能高的口令哈希方案；可另用独立保存的密钥做一次 keyed hash/encryption。
- **OWASP Authentication Cheat Sheet**（https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html ）：无 MFA 时少于 15 个字符视为弱口令，有 MFA 时少于 8 个字符视为弱口令；至少支持 64 个字符；允许全部字符（含 Unicode 与空白）、不设组成规则；用 Have I Been Pwned 的 Pwned Passwords 或本地列表阻断常见/泄露口令。
- **OWASP Password Storage Cheat Sheet**（https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html ）：首选 Argon2id，最低 `m=19456 KiB, t=2, p=1`；不可用时 scrypt `N=2^17, r=8, p=1`；遗留 bcrypt 工作因子 ≥10（输入上限 72 字节）；需 FIPS-140 时用 PBKDF2-HMAC-SHA256 ≥600,000 次迭代。每个口令唯一盐；工作因子应随硬件提升。

## Anthropic 与 OpenAI 公开资料（厂商特定方案，不是通用口令散列标准）

- **Anthropic**
  - Claude Code Security（https://code.claude.com/docs/en/security ）与 Authentication（https://code.claude.com/docs/en/authentication ）：强调把凭据保存在系统密钥链（macOS Keychain）或权限 `0600` 的文件、通过受控的凭据脚本/短期凭据访问；公开文档讨论的是**客户端凭据存储与输入**，没有发布面向第三方的口令散列算法。
  - API key 最佳实践（https://support.claude.com/en/articles/9767949-api-key-best-practices-keep-your-keys-safe-and-secure ）：不让秘密进入代码、配置或公开渠道，使用秘密管理与轮换。
  - Cyber Verification Program Security Requirements（https://support.claude.com/en/articles/17202708-cyber-verification-program-security-requirements ，2026-12 更新）：要求参与该项目的账户使用抗钓鱼 MFA（FIDO2/WebAuthn 等）并逐步取消长期静态 API key，并引用 NIST SP 800-63B-4。这是 Anthropic 对其安全项目的准入要求，不是第三方口令存储算法规范。
- **OpenAI**
  - Keeping your OpenAI account secure（https://help.openai.com/en/articles/8304786-keeping-your-openai-account-secure ）：推荐密码管理器生成唯一口令、启用 MFA、出现泄露迹象立即更换；API key 安全最佳实践（https://help.openai.com/en/articles/5112595-best-practices-for-api-key-safety ）推荐秘密管理、避免写入代码和客户端。
  - Advanced Account Security（2026-04-30，https://openai.com/index/advanced-account-security/ ）：面向高风险消费级账户，要求 passkey/安全密钥并禁用口令登录。这是 OpenAI 的产品功能选择，依赖 passkey/WebAuthn，本项目本轮不引入。
  - `openai/skills` 的 `security-best-practices` 参考（https://github.com/openai/skills/blob/main/skills/.curated/security-best-practices/references/python-fastapi-web-server-security.md 、`python-django-web-server-security.md`）：工程基线要求使用强慢口令哈希（Argon2id/bcrypt 等成熟库，不自行实现），Python/Django 场景优先使用 Django 内置 hasher 并配置口令校验器。
- 结论：Anthropic 与 OpenAI 均未公开一项可直接采用的“最新密码学成果”作为第三方口令散列标准；它们公开的是各自产品与项目的凭据管理方案。可验证的通用基线来自 NIST 与 OWASP。

## 本项目适用建议与实现

- **长度与内容**：本地管理员是单因子口令，最低 15 个 Unicode 码点（`len()` 按码点计数），上限 1024 码点；不设字符组合规则；允许空格与 Unicode；拒绝空白口令与控制字符（Unicode `Cc`/`Cs`）。与用户名、租户 slug、租户名称相同（忽略大小写）时拒绝。
- **泄露口令检查**：按整条口令忽略大小写比较内置基线（SecLists `Pwdb_top-1000.txt`，MIT，https://github.com/danielmiessler/SecLists ）；运维可通过 `SEXTANS_ADMIN_PASSWORD_BLOCKLIST_FILE` 追加每行一个口令的本地列表。离线交付不调用外部 HIBP API。
- **口令散列**：采用 Django 5.2 内置 `Argon2PasswordHasher`（Argon2id，默认 `m=102400 KiB, t=2, p=8`，独立随机盐），高于 OWASP 最低参数；`PASSWORD_HASHERS` 保留 PBKDF2-SHA256（Django 默认 1,000,000 次迭代，高于 OWASP 600,000 次）等以校验既有哈希，不强制重置。未知用户登录使用同参数的 Argon2 虚拟哈希维持时序一致。
- **安全输入**：交互 TTY 使用 `getpass` 隐藏回显并确认；非交互自动化使用 `--password-stdin` 从管道/文件描述符读取；`SEXTANS_ADMIN_PASSWORD` 保留但文档明确进程环境（`/proc/<pid>/environ`、`docker inspect`、`ps e`）与 `docker compose exec -e VAR=...` 会泄露到 shell 历史/进程参数；`--password` 仅兼容保留且不推荐。没有在示例命令中放置真实秘密。
- **数据库口令与 URL**：`.env` 中的数据库口令是原始值，initdb 与 `control-plane` 的 `POSTGRES_PASSWORD` 按原始值使用；compose 把同一原始值直接拼进其他服务的 `DATABASE_URL`，因此 compose 场景限制为 URL 非保留字符 `A-Z a-z 0-9 - . _ ~`。手动编写完整 `DATABASE_URL` 的独立部署才需要对密码部分做 URL 编码；`DatabaseUrlParser` 对完成后 URL 做百分号解码并按 libpq 规则加引号，与 agent-runtime / memory 的现有解析行为一致。
- **未采用**：passkey/WebAuthn、强制 MFA、企业口令轮换、外部 secret manager、对既有用户强制重置（按 issue 范围）。
