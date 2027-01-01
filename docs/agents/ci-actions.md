# CI Action 固定与权限策略

本仓库自维护的 workflow（`ci.yml`、`claude.yml`）中所有 `uses:` 引用的 action 都固定到完整的 40 位 commit SHA，并在行尾保留 `# vX.Y.Z` 版本注释（对应上游发布 tag）。不接受 `@v4`、`@main` 等浮动引用；`docker run` 使用的容器镜像沿用 digest（`@sha256:...`）。

`.github/workflows/git-flow-lint.yml`、`issue-branch-lifecycle.yml`、`claude-review.yml` 与 `.github/sagittarius/` 由 Sagittarius 插件（`sagittarius@sagittarius`）部署，是插件原样资产、不手工编辑（升级或补齐时运行 `/sagittarius:init`），因此不在本仓库 action 固定策略范围内。`ai-review.yml`、`nightly.yml` 等旧工作流已移除。

固定版本只为选择已验证的基线，不借机跨 major 升级 action。所有选中 commit 均以 `gh api repos/<owner>/<repo>/commits/<sha>` 核对过 GitHub 签名验证（`verified=true`）。

## 固定清单

| Action | 来源版本 | 固定引用 | 使用它的 workflow |
| --- | --- | --- | --- |
| `actions/checkout` | `v4.4.0` | `actions/checkout@11d5960a326750d5838078e36cf38b85af677262` | `ci.yml` |
| `actions/checkout` | `v6.1.0` | `actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803` | `claude.yml` |
| `actions/setup-node` | `v4.4.0` | `actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020` | `ci.yml` |
| `actions/upload-artifact` | `v4.6.2` | `actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02` | `ci.yml` |
| `astral-sh/setup-uv` | `v5.4.2` | `astral-sh/setup-uv@d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86` | `ci.yml` |
| `pnpm/action-setup` | `v4.3.0` | `pnpm/action-setup@b906affcce14559ad1aafd4ab0e942779e9f58b1` | `ci.yml` |
| `dorny/paths-filter` | `v3.0.4` | `dorny/paths-filter@0e4a8c6effa4802afeda77dc8d303f8176d7dfad` | `ci.yml` |
| `ACautomata/claude-code-action` | `main` | `ACautomata/claude-code-action@e7ba820d035e8ef761a9dbea3acf78bed5f895f6` | `claude.yml` |

## 例外

- `ACautomata/claude-code-action` 是本仓库自有的 fork，没有可引用的上游发布 tag，因此固定到审核过的 `main` commit，注释保持 `# main`。除该例外外的 action 必须使用 `# vX.Y.Z` 注释。

## 权限约束

仓库自维护的 workflow 显式声明最小权限，并在 `packages/evals/tests/test_ci_workflows.py` 中以精确映射断言，任何新增的写权限都会让测试失败（Sagittarius 插件部署的 3 个 workflow 不在该断言范围内）：

- `ci.yml`：顶层 `contents: read`、`pull-requests: read`，所有 job 继承，不声明 job 级权限。
- `claude.yml`：顶层 `permissions: {}`；仅 `claude` job 声明 `contents: write`、`pull-requests: write`、`issues: write`、`actions: read`。
- 上述工作流禁止 `id-token`、`write-all`、`read-all`。

## 更新步骤

1. 选定已验证的基线 tag（不跨 major 追赶新版本；升级 major 需单独验证）。
2. 用 `gh api repos/<owner>/<repo>/commits/<tag> --jq .sha` 或 `git ls-remote --tags https://github.com/<owner>/<repo>.git` 取得 tag 指向的完整 commit SHA；annotated tag 取 `^{}` 解引用后的 commit，并确认 SHA 属于该 tag。
3. 同时更新 `.github/workflows/*.yml` 的 `@<sha> # vX.Y.Z` 与本文件清单；`packages/evals/tests/test_ci_workflows.py` 会校验固定、版本注释、权限映射与清单同步。

Sagittarius 插件部署的 3 个 workflow 与其 runner 脚本由插件管理，不适用上述步骤；升级时运行 `/sagittarius:init`。
