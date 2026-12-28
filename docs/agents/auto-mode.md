# Auto mode 规则与代理硬边界

本仓库对用户与项目规则分三层落地：

1. **确定性 lint / 布局检查**：能从 AST 或目录结构确定性判定的部分由 `.githooks/lib/lint_python.py`（配置 `python-rules.toml`）和 `tests/test_repo_layout.py` 检查。
2. **Auto mode 分类器规则（`autoMode.soft_deny` 与 `autoMode.hard_deny`）**：来源都是仓库根 `auto-mode.toml`，由自举幂等合并进用户级 `settings.json`。
3. **确定性 `PreToolUse` hook 硬边界**：不依赖模型分类判断，在每次匹配的 `Agent` / 文件写入工具 / `Bash` 调用前同步检查并阻断违规调用。

## 1. Auto mode `soft_deny` 与 `hard_deny`

### 官方能力核对（2026-12-29，Claude Code v2.1.352）

2026-12-29 直接核对 Claude Code 官方文档（<https://code.claude.com/docs/en/auto-mode-config.md>、<https://code.claude.com/docs/en/settings-reference.md>、<https://code.claude.com/docs/en/permissions.md>、<https://code.claude.com/docs/en/hooks.md>）与本机 Claude Code 2.1.352 二进制（`claude auto-mode defaults` / `claude auto-mode config` 均输出 `hard_deny`）确认：

- `autoMode` 官方字段为 `environment`、`allow`、`soft_deny`、`hard_deny`（以及布尔 `classifyAllShell`）。**`autoMode.hard_deny` 是真实官方字段，并非虚构。**
- 分类器内优先级（官方原文语义）：`hard_deny` 最先判定，**用户明确意图与 `autoMode.allow` 例外都不能覆盖它**；`soft_deny` 其次，可被 `allow` 或用户明确意图解除；`allow` 最后作为 soft 规则的例外。数组字面量 `"$defaults"` 表示并入官方内置规则（内置 `hard_deny` 含 Data Exfiltration 规则）；缺少 `"$defaults"` 会整体替换该数组的内置规则。
- **读取范围**：分类器只从用户级 `~/.claude/settings.json`（或 `$CLAUDE_CONFIG_DIR/settings.json`）、managed settings、`--settings` 读取 `autoMode`（`soft_deny` 与 `hard_deny` 一样），**不读项目 `.claude/settings.json` / `.claude/settings.local.json`**（防止仓库内容注入 `allow` 规则）。因此本仓库由 `make auto-mode` / `make bootstrap-auto` 将 `auto-mode.toml` 合并到用户级 settings。
- **边界性质**：`hard_deny` 虽然是分类器中的硬阻断层，但仍是 auto mode LLM 分类器的自然语言规则——只在 auto mode（及配置了服务端分类器审查的路径）审查工具调用时生效；普通 `default`/`acceptEdits`/`bypassPermissions` 模式不走该分类器；Code Mode 下对整段代码统一审查而非逐个内部工具调用。官方文档明确说明：工具模式级的确定性阻断用 `permissions.deny` 或 hook。

### 同步行为

- 唯一来源是仓库根 `auto-mode.toml` 的 `[auto_mode].soft_deny` 与可选的 `[auto_mode].hard_deny`（非空字符串数组；`soft_deny` 必填，`hard_deny` 非空时才同步 `hard_deny` 键，避免纯 `soft_deny` 配置多出键）。
- 命令入口（均走根 Makefile）：
  - `make auto-mode`：只同步 soft/hard deny 条目（`--auto-mode-only`）。
  - `make bootstrap` / `make bootstrap-auto`（SessionStart hook 自动运行）：在自举流程中一并同步，settings 与 `hard_deny` 一起在同一次原子写入中更新。
- 合并幂等、只增不删：目标数组缺失时写入 `["$defaults", ...规则]`；已有数组时保持原顺序（含用户自定义条目与原有 `"$defaults"` 位置），只追加缺失条目，不重复、不擅自补 `"$defaults"`，不动 `autoMode.environment` / `autoMode.allow` 或其他 settings 键。从 `auto-mode.toml` 删除条目不会自动清除用户 settings 中已有条目（需手动清理）。
- 类型损坏（`autoMode` 非对象、`soft_deny`/`hard_deny` 非字符串列表等）或 JSON/TOML 读取失败时只告警、不改写文件；写入先写同目录临时文件再原子替换，`settings.json` 为符号链接时更新链接目标并保留链接与原权限。
- 同步后可用 `claude auto-mode config`（只读打印生效的四个列表）确认。测试使用一次性 `CLAUDE_CONFIG_DIR` 隔离验证，不改动真实用户级 settings。

## 2. 两条硬边界规则与机制选择

用户要求的两条硬边界：

1. 实现代理必须使用原生 `isolation="worktree"`，merger 在集成 worktree 操作。
2. 除了 git 仓库、项目目录、worktree、系统的各个 tmp 目录外，其他位置禁止写。

两条规则同时写入 `auto-mode.toml` 的 `[auto_mode].hard_deny`（auto mode 分类器层，用户意图不可解除）并配置到 `.claude/settings.json` 的 **`PreToolUse` hook**（所有权限模式下的确定性层）。**绝不只加 `soft_deny` 冒充 hard deny。**

### 为什么不单独依赖 `permissions.deny` / `blockWritesOutsideWorkingDirectories`

2026-12-29 核对官方 `permissions.md` / `settings-reference.md`：

- `permissions.deny` 的 `Edit(path)` 规则（覆盖 Write/Edit/NotebookEdit/MultiEdit；`Write(path)` 规则本身不匹配）无法表达“目录白名单之外一律拒绝”：deny 永远优先于 allow，`!` 反规则也不能重新打开已被整体按目录屏蔽的路径。参数规则如 `Agent(isolation:worktree)` / `Agent(isolation:*)` **不匹配省略了 `isolation` 参数**的调用，因此 `permissions.deny` 无法表达“实现代理必须显式带 `isolation=worktree`”。
- `Bash(...)` deny 规则是命令文本前缀/通配匹配，挡不住解释器子进程间接写文件（官方明确举例 `python -c` 脚本内 `open().write()`）、别名路径等变体；`Edit` 规则在常规权限流里只覆盖部分可静态分析的重定向与 `tee`，在 auto / bypassPermissions 等模式下覆盖更窄。
- `permissions.blockWritesOutsideWorkingDirectories: true` 虽能在所有模式阻断文件工具越界写，但它会在子代理 worktree 位于工作目录之外时拒绝 `isolation: worktree` 子代理的文件编辑（会话主检出根之外 spawn 的 worktree 正属此类），并移除 `EnterWorktree`/`ExitWorktree` 工具，且官方明确它不约束 Bash shell 写入。因此本项目不启用它。

## 3. 确定性 `PreToolUse` hook（`.github/hard_boundaries.py`）

### 接线与运行方式

- 策略与 CLI：`.github/hard_boundaries.py`（纯类封装，过 `make lint-python` 与 ruff）；Makefile 目标 `make hard-boundaries` 从 stdin 读取 PreToolUse JSON 并输出判定 JSON。
- Shell 包装：`.claude/hooks/hard-boundaries.sh`，调用 `make -s --no-print-directory -C "$repo_root" hard-boundaries`，保持仓库“任务逻辑在代码、Make 目标只调用”的布局（`tests/test_repo_layout.py` 强制）。
- `.claude/settings.json` 注册：`hooks.PreToolUse` 中 matcher 为精确工具名列表 `Write|Edit|MultiEdit|NotebookEdit|Bash|Agent`（兼容策略中也处理旧名 `Task` 与 `Monitor`），handler 带 `"timeout": 30` 和 `"onFailure": "block"`（Claude Code v2.1.295+：超时、进程启动失败或非 0/2 退出都会阻断调用，而不是放行）。脚本本身失败时也以 exit 2 失败关闭。
- **不绕过现有 deny 与审查**：策略通过时 stdout 为空（exit 0，不返回 `permissionDecision: "allow"`），调用继续走正常权限流（`permissions.deny`/`ask` 规则、用户级 settings 中的 deny、auto mode 分类器照常评估）。官方说明 hook 的 `"allow"` 在 settings 文件中也可能跳过 auto mode 分类器审查，因此本 hook **永不输出 `allow`**。只有拒绝时输出 `hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: ...}`（exit 0）。无法解析的 stdin 或内部评估异常也输出 fail-closed 的 `deny` JSON。

### 规则 1：Agent `isolation="worktree"` 强制与角色分类

`AgentIsolationPolicy` 按固定顺序识别角色（不误伤只读代理优先）：

1. `merger`：`subagent_type` 为 `merger`，或 `name` 含 `merger` 词元（兼容 `merger193` 数字后缀），或 `description` 含独立 `merger` 词。
2. `readonly`：`subagent_type` 为 `Explore`、`Plan`、`claude-code-guide`、`statusline-setup` 或各类 `review`/`reviewer`/`judge` 类型；`name` 含 `explore`/`explorer`/`review`/`reviewer`/`judge`/`plan` 等词元（如 `feature-reviewer`、`spec192-explorer`）；或 `description` 以 `review`/`code review`/`explore` 等开头。不检查 `prompt` 中的实现类词汇，避免“探索某 feature 的实现”被误判。
3. `implementer`：`subagent_type` 为 `feature`、`refactoring`、`refactor`、`bug-fix`、`bugfix`、`perf-issue`、`perf`、`implementer`、`implement`、`implementation`、`coder` 等；`name` 含 `implementer`/`implement`/`impl`/`feature`/`refactor`/`bugfix` 等词元（如 `ticket193-implementer`）；`description` 含 `implement`/`implementer`/`implementation` 或明确的“实现 + feature/功能/模块/代理”表述。`subagent_type` 为 `Agent`/`Task` 且 `isolation` 严格等于 `"worktree"` 时放行；否则（缺失、`"remote"`、其他值）返回 `deny`，原因里明确提示重新发起调用并显式带上 `isolation="worktree"`。
   - 选择 **deny 并给出可操作原因** 而非 hook `updatedInput` 改写：官方文档指出 auto mode 中无 `permissionDecision` 的 `updatedInput` 可能被服务端审查拒绝且重试时丢弃 `updatedInput`（`Agent` 不在免拒绝工具列表内），带 `"allow"` 的改写又可能跳过分类器审查；deny 确定性最高且不绕过任何现有规则。
4. 其他（`other`）：如未带实现信号的 `general-purpose`/`claude`/`fork` 普通调用，直接放行。

### 规则 2：写入路径白名单与 Bash 写入检查

`WritePathPolicy` 计算允许写入的真实路径根（`realpath` 后比较，避免 `/tmp` 与 `/private/tmp`、macOS `/var` 与 `/private/var` 别名差异）：

- **当前 git 仓库根与 git common dir**：`git -C <cwd> rev-parse --show-toplevel --git-common-dir`（解析为真实绝对路径，含主仓库 `.git` 以支持 worktree 内 git commit 写对象/索引/refs）。
- **所有 linked worktrees（含主 checkout）**：`git -C <cwd> worktree list --porcelain` 的全部 `worktree` 行路径。
- **项目目录**：环境变量 `CLAUDE_PROJECT_DIR`（会话起始项目目录）及（若其在 git 仓库内）由上述 git 根覆盖；另外 **不把裸 `cwd` 本身无条件加入白名单**（防止会话恰好在 `/etc` 等非仓库目录启动时把该目录整体变成可写），仅通过上述 git 根、项目目录或 tmp 根放行。
- **系统 tmp**：`/tmp`、`/private/tmp`、`/var/tmp`、`/private/var/tmp` 的真实路径，以及环境变量 `TMPDIR`、`TMP`、`TEMP` 和 `tempfile.gettempdir()` 的真实路径（覆盖 macOS 每用户 `$TMPDIR` 即 `/var/folders/.../T`）。
- 例外仅 `/dev/null`（如 `cmd > /dev/null`）。

检查范围：

- **文件工具**：`Write`/`Edit`/`MultiEdit` 取 `file_path`、`NotebookEdit` 取 `notebook_path`（相对路径相对 hook 输入 `cwd` 解析；Claude Code 官方保证传入 hook 前已展开为绝对路径，测试同时覆盖相对路径）。用 `os.path.realpath`（对不存在的末级文件也会解析所有已存在的祖先符号链接，并解析悬空符号链接目标本身）判定最终真实路径是否落在任一允许根内（边界按目录分隔符比较，防止 `/opt/proj_evil` 伪装 `/opt/proj` 前缀）。
- **Bash 命令**：先剥离 heredoc 正文（防止正文里的 `>` 被当成重定向），按引号状态把换行转为 `;`、反引号转为括号子命令，用 POSIX `shlex`（保留标点符号）分词并切分 `&&`/`||`/`;`/`|`/`|`&`/`&`/换行/`(` / `)` 段；跟踪各段 `cd` 后目录（含 `;`、`&&`、换行与 `( ... )` 内相对解析）；递归检查 `sh`/`bash`/`zsh` 的 `-c`/`-lc` 脚本（深度上限 4）。识别的写目标：
  - 重定向 `>`、`>>`、`>|`、`&>`、`&>>`、`<>`、非 fd 复制的 `>&`（跳过 `2>&1` 等文件描述符复制、`<`/`<<<` 输入重定向，支持 `2>file` 数字 fd 前缀）；
  - `tee`、`touch`、`mkdir`、`rm`、`rmdir`、`unlink`、`cp`（目的及 `-t`）、`mv`（所有源与目的，源删除也受约束）、`ln`（目的及 `-t`）、`install`、`sed -i`/`--in-place`、`perl -i` 文件操作数、`dd of=`、`chmod`/`chown`/`chgrp`/`truncate`；
  - `git worktree add`（目标目录，支持 `git -C` 基准目录与 `-b` 等参数）、`git worktree remove/move`、`git clone`（目的目录，长度 >=2 参数时检查最后一个位置参数）；
  - `curl -o/--output`、`wget -O/--output-document`（排除 `-` 标准输出）。
  - 路径展开支持 `~` 和 `$VAR`/`${VAR}`（从 hook 环境取值）；写目标含未知环境变量、`$(...)`/反引号命令替换、引号不闭合导致 `shlex` 报错、重定向缺目标时 **fail-closed 拒绝**。含 glob（`*`/`?`/`[]`）的写目标用 `glob.glob` 检查每个已匹配路径并检查非 glob 父目录都在允许根内。`sudo`/`env`/`command`/`nohup` 等简单包装前缀会先剥离再识别内层命令；`/bin/rm` 等带目录的可执行文件按 basename 识别。

## 4. 已知限制与剩余边界（非绝对防护）

以下部分当前工具/机制无法 100% 静态或会话内保证，已在此明确列出而不声称绝对防护：

1. **Bash 写入分析是确定性的命令文本检查，不是操作系统沙箱**：任意代码通过 `python3 -c "open(...).write()"`、`python script.py`、`node -e`、外部脚本、`make` 内部 recipe 子 shell 或解释器间接写文件时，文件路径不出现在外层 Bash 命令文本中，本 hook 无法静态得知。混淆写法（变量间接展开 `${!name}`、拼接构造路径字符串、函数/别名包装、通过 `xargs`/`find -exec` 传递目标、非 `of=` 形式的底层写入 syscall 程序、复杂的 shell 语法解析边界）同样可能漏检。要做到 OS 级强制约束所有子进程的 Bash 写入，需另外启用 Claude Code Bash 沙箱（`sandbox.enabled: true` + `sandbox.allowUnsandboxedCommands: false`，配合 `sandbox.filesystem` 允许当前 worktree、linked worktrees 与 tmp），或在容器/外部隔离环境运行；本仓库不默认开启沙箱以免改变整个会话网络与工具行为。Claude Code 自身进程内写入（计划文件、scratchpad、auto memory 等不经文件工具/ Bash 工具的部分）不受本 hook 约束。
2. **符号链接 TOCTOU**：hook 在工具执行前用 `realpath` 检查（已覆盖现存与悬空符号链接逃逸），但检查到工具实际写入之间若外部进程并发替换符号链接，存在极短 TOCTOU 窗口（无 OS 沙箱时无法根除）。
3. **Agent 角色识别边界**：分类依据 `subagent_type`、`name`、简短 `description` 的确定性信号，不读长 `prompt`（避免自引用描述互相误伤）。若实现代理以中性 `general-purpose`/`claude` 类型 + 不含实现信号的中性名称/描述发起，归类为 `other` 不会被强制 worktree。`merger` 允许不带 `isolation`（因而留在会话的集成 worktree），但 hook 不校验其合并目标分支或提交内容；merger 显式带 `isolation` 也不拦截。
4. **frontmatter `isolation: worktree` 与显式参数差异**：hook 看到的是 `Agent` 工具调用的原始 `tool_input`，不包含 agent 定义 `.claude/agents/*.md` frontmatter 中的 `isolation: worktree`。若某 agent 类型仅靠 frontmatter 隔离、调用时未显式写 `isolation="worktree"`，会被本 hook 拒绝并在原因中提示显式补上参数（安全方向 fail-closed）。
5. **配置加载与禁用开关**：项目 settings 中的 hook 需要工作区已信任（workspace trust）才会运行；在会话启动根（`CLAUDE_PROJECT_DIR`）之外的 worktree 检出里改动 `.claude/settings.json` 不会替换当前会话已加载的项目配置根设置——需合并进项目配置根（主 checkout 或会话启动目录）后对新会话生效。用户或 managed settings 的 `disableAllHooks: true`、`--settings` 禁用、`EnterPlanMode` 等用户级 `permissions.deny` 优先级遵循 Claude Code 自身规则；本仓库不修改用户级 `permissions.deny` 也不会放开任何已被 deny 的工具。
6. **`hard_deny` 分类器层的固有边界**：auto mode 之外的模式不经过分类器；Code Mode 对整段代码整体分类；分类器规则文本对 Claude 可见（不可放秘密）。因此确定性兜底由上面的 `PreToolUse` hook 承担，两者互补。

## 测试

- `tests/test_auto_mode.py`：soft/hard deny 同步幂等、保留用户条目与 `"$defaults"` 位置、只增不删、dry-run、损坏 JSON/TOML/类型 fail-safe、原子写与符号链接、真实 `claude auto-mode config`（存在 `claude` CLI 时在隔离 `CLAUDE_CONFIG_DIR` 中验证）。
- `tests/test_hard_boundaries.py`：允许/拒绝路径、git 仓库与 linked worktree（含非项目目录下的 worktree 根）与 git 元数据目录、项目目录、系统 tmp（`/tmp`、`/private/tmp`、`/var/tmp`、`TMPDIR` 自定义）、符号链接逃逸与悬空符号链接、Bash 重定向/`tee`/`cp`/`mv`/`rm`/`sed -i`/`dd`/`git worktree add`/`curl` 等及 `cd`/子 shell/`bash -c` 嵌套、Agent implementer/merger/Explore/reviewer 分类、CLI/Makefile/脚本 fail-closed 与 `.claude/settings.json` 接线（`onFailure: block`、永不返回 `allow`）。

运行：`make test-agent`（治理测试全量）与 `make lint-python`。
