# CI Action 固定与权限策略

`.github/workflows/` 下所有 `uses:` 引用的 action 都固定到完整的 40 位 commit SHA，并在行尾保留 `# vX.Y.Z` 版本注释（对应上游发布 tag）。不接受 `@v4`、`@main` 等浮动引用；`docker run` 使用的容器镜像沿用 digest（`@sha256:...`）。当前纳入范围的工作流为 `ci.yml`、`ai-review.yml`、`claude.yml`、`git-flow-lint.yml` 与 `issue-branch-lifecycle.yml`；`nightly.yml` 已在 0.2.0 移除。

固定版本只为选择已验证的基线，不借机跨 major 升级 action。所有选中 commit 均以 `gh api repos/<owner>/<repo>/commits/<sha>` 核对过 GitHub 签名验证（`verified=true`）。

## 固定清单

| Action | 来源版本 | 固定引用 | 使用它的 workflow |
| --- | --- | --- | --- |
| `actions/checkout` | `v4.4.0` | `actions/checkout@11d5960a326750d5838078e36cf38b85af677262` | `ci.yml`、`ai-review.yml`、`git-flow-lint.yml`、`issue-branch-lifecycle.yml` |
| `actions/checkout` | `v6.1.0` | `actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803` | `claude.yml` |
| `actions/setup-python` | `v5.6.0` | `actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065` | `ai-review.yml`、`git-flow-lint.yml`、`issue-branch-lifecycle.yml` |
| `actions/setup-node` | `v4.4.0` | `actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020` | `ci.yml` |
| `actions/upload-artifact` | `v4.6.2` | `actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02` | `ci.yml`、`ai-review.yml` |
| `actions/download-artifact` | `v4.3.0` | `actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093` | `ai-review.yml` |
| `astral-sh/setup-uv` | `v5.4.2` | `astral-sh/setup-uv@d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86` | `ci.yml` |
| `pnpm/action-setup` | `v4.3.0` | `pnpm/action-setup@b906affcce14559ad1aafd4ab0e942779e9f58b1` | `ci.yml` |
| `dorny/paths-filter` | `v3.0.4` | `dorny/paths-filter@0e4a8c6effa4802afeda77dc8d303f8176d7dfad` | `ci.yml` |
| `ACautomata/claude-code-action` | `main` | `ACautomata/claude-code-action@e7ba820d035e8ef761a9dbea3acf78bed5f895f6` | `ai-review.yml`、`claude.yml` |

## 例外

- `ACautomata/claude-code-action` 是本仓库自有的 fork，没有可引用的上游发布 tag，因此固定到审核过的 `main` commit，注释保持 `# main`。除该例外外的 action 必须使用 `# vX.Y.Z` 注释。

## 权限约束

各工作流显式声明最小权限，并在 `packages/evals/tests/test_ci_workflows.py` 中以精确映射断言，任何新增的写权限都会让测试失败：

- `ci.yml`：顶层 `contents: read`、`pull-requests: read`，所有 job 继承，不声明 job 级权限。
- `git-flow-lint.yml`：顶层 `contents: read`。
- `issue-branch-lifecycle.yml`：顶层 `contents: write`、`issues: write`、`pull-requests: read`（用于关闭 issue 与清理已关闭 issue 对应的短期分支）。
- `ai-review.yml`：顶层 `permissions: {}`；仅 `prepare` 与 `publish` 拥有 `issues: write`、`pull-requests: write`，运行模型的 `review` job 只读。
- `claude.yml`：顶层 `permissions: {}`；仅 `claude` job 声明 `contents: write`、`pull-requests: write`、`issues: write`、`actions: read`。
- 所有工作流禁止 `id-token`、`write-all`、`read-all`。

## 更新步骤

1. 选定已验证的基线 tag（不跨 major 追赶新版本；升级 major 需单独验证）。
2. 用 `gh api repos/<owner>/<repo>/commits/<tag> --jq .sha` 或 `git ls-remote --tags https://github.com/<owner>/<repo>.git` 取得 tag 指向的完整 commit SHA；annotated tag 取 `^{}` 解引用后的 commit，并确认 SHA 属于该 tag。
3. 同时更新 `.github/workflows/*.yml` 的 `@<sha> # vX.Y.Z` 与本文件清单；`packages/evals/tests/test_ci_workflows.py` 会校验固定、版本注释、权限映射与清单同步。
