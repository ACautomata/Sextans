# Auto mode soft deny

`~/.claude/rules/` 的规则分两层落地：能从 AST 或目录结构确定性判定的部分由 `.githooks/lib/lint_python.py`（配置见 `python-rules.toml`）和 `tests/test_repo_layout.py` 检查；剩余无法确定性化的判断性规则（接口参数类型、类职责拆分、数据类里的业务逻辑、架构内外层划分与富领域模型、任务逻辑放代码而非 Makefile 内联、子代理模型档位等）用 Claude Code auto mode 分类器的 `autoMode.soft_deny` 约束。

## 规则源文件与同步

- 唯一来源是仓库根的 `auto-mode.toml`（`[auto_mode].soft_deny`），条目按对应条款（`python.md`、`architecture.md`、`pstack-models.md`）注释。
- 分类器只读用户级 `~/.claude/settings.json`（或 `$CLAUDE_CONFIG_DIR/settings.json`）、managed settings 与 `--settings`，不读项目 `.claude/settings.json` / `.claude/settings.local.json`，所以规则由仓库自举合并进用户级 settings：
  - `make auto-mode`：只同步 soft deny 条目（`--auto-mode-only`）。
  - `make bootstrap` / `make bootstrap-auto`（SessionStart 自动运行）：在自举流程中一并同步。
- 合并幂等且只增不删：没有 `autoMode.soft_deny` 时写入 `"$defaults"` 加全部规则；已有列表时按原顺序只追加缺失条目，不重复、不擅自补 `"$defaults"`。从 `auto-mode.toml` 删除条目不会移除用户 settings 的已有条目，需要手动清理。
- 数组里的字面量 `"$defaults"` 表示拼接内置 soft deny 规则；缺少它时整个数组会替换内置规则。若用户原有列表故意不含 `"$defaults"`，同步时尊重其替换语义。
- 写入是原子的：先写同目录临时文件再替换；`settings.json` 是符号链接时更新链接目标并保留链接与原文件权限。
- 同步后可用 `claude auto-mode config` 确认生效配置。

## 约束性质

- soft deny 是软约束：分类器阻断匹配的工具调用，但用户明确的意图（或 `autoMode.allow` 条目）可以解除；需要不可解除的硬边界时用 `permissions.deny` 或 hook。
- 规则文本会被分类器读取，Claude 也可读，不要写入敏感信息。
- 确定性 lint 已覆盖的规则不在此重复；整体设计是否合理、命名是否贴切、领域规则是否正确等仍由代码审查、测试与 issue 验收把关。
