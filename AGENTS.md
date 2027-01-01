## Agent skills

### Issue tracker

Issues and specs live as GitHub issues in `ACautomata/Sextans`, managed with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles map to the default label strings (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout: `GLOSSARY.md` at the repo root and ADRs under `docs/adr/`. See `docs/agents/domain.md`.

### Generative UI

OpenUI adapter, pinned versions, generated spec/prompt artifacts and the upgrade flow live in `docs/agents/generative-ui.md`.

## Coding rules

Language-specific coding rules (including the TypeScript exemption from the standalone-function rule) live in `docs/agents/coding-rules.md`.

## Development workflow

Git Flow + Conventional Commits、Python OOP 静态检查、auto mode 权限规则和 PR AI 审查均由 **Sagittarius** 插件（`sagittarius@sagittarius`）提供，规则以插件内置配置为准（见 `/sagittarius:gitflow` skill）。仓库不再保存 `gitflow.toml`、`python-rules.toml`、`auto-mode.toml`、`.githooks/` 或 Ordo 自举/审查脚本。

- 本地分支创建、提交、推送、合并由 Sagittarius 的 PreToolUse hooks 约束；手动检查用 `/sagittarius:lint`。
- 短期分支（`feature/*`、`release/*`、`hotfix/*`）只由生命周期自动化在关联 issue 关闭且无 open PR 后删除；禁止 `--delete-branch`、`git push --delete` 或网页/API 手动删除。
- 合并方式：`feature/*`、`release/*`、`hotfix/*` 用 squash；`main` → `develop` 同步 PR 用 merge commit。
- 仓库级权限规则（`autoMode` / `permissions.deny`）由用户显式运行 `/sagittarius:sync` 同步到用户级 `~/.claude/settings.json`。
- 所有任务通过根目录 `Makefile` 运行（`make help`）；推送前运行 `make check`。产品检查用 `make lint-app` 与 `make test-app`。
