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

Git Flow + Conventional Commits (`gitflow.toml`); process in `docs/agents/git-flow.md`.

Short-lived branches (`feature/*`, `release/*`, `hotfix/*`) are deleted **only** by GitHub Actions when their linked issues close. Never merge PRs with `--delete-branch`, and never delete them via `git push --delete` or the API. Merge feature/release/hotfix PRs with squash; merge `main` → `develop` sync PRs with a merge commit.

Every task runs through the root `Makefile` (`make help`); run `make check` before pushing. Governance checks (`make lint-git`, `make lint-python`, `make test-agent`) follow the Ordo template; product checks run with `make lint-app` and `make test-app`.

Judgment-only rules from `~/.claude/rules/` are enforced as auto mode soft deny in `auto-mode.toml` (`make auto-mode` syncs them; see `docs/agents/auto-mode.md`). Hard agent boundaries (implementer subagents require native `isolation="worktree"`, merger runs in the integration worktree; file writes only inside git repos/worktrees, project dir, and system tmp) are configured as `autoMode.hard_deny` in `auto-mode.toml` and deterministically enforced by a `PreToolUse` hook (`make hard-boundaries`; see `docs/agents/auto-mode.md`).
