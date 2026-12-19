# 客户介绍静态页

面向化工与电池化工企业的单页介绍，展示顺序固定为：分层能力框架、五类专业能力、前端静态示意、管理员与普通用户权限。

## 公开内容边界

**本目录内容按公开资料维护。** GitHub Pages 站点可能向互联网公开，即使源代码仓库为 Private。禁止加入真实客户资料、内部报告、账号、密钥、未公开规则或配方。界面中的数据均为虚构示例。

页面不加载第三方字体、脚本或统计服务，不连接生产后端，也不发布现有 `docs/` 内部文档。

## 本地验证

在仓库根目录运行：

```bash
pnpm install --frozen-lockfile
pnpm --filter @sextans/customer-showcase check
pnpm --filter @sextans/customer-showcase test
pnpm --filter @sextans/customer-showcase build
```

构建产物写入 `apps/customer-showcase/dist/`，不进入 Git。浏览器回归测试（需要 Playwright Chromium）：

```bash
pnpm --filter @sextans/customer-showcase exec playwright install chromium
pnpm --filter @sextans/customer-showcase exec playwright test
```

## GitHub Pages

`.github/workflows/customer-pages.yml` 在本目录、工作流或工作区锁文件变更合入 `main` 后构建并发布，也支持手动触发。工作流仅上传 `dist/`，不上传整个仓库。

首次合并前，需要仓库管理员在 **Settings → Pages → Build and deployment → Source** 选择 **GitHub Actions**。Private 仓库使用 Pages 需要账号计划支持；如需限制站点访问者，必须另行确认企业计划与 Pages 可见性配置，不能依赖仓库私有状态。

## 内容维护

- 业务能力以 `GLOSSARY.md` 与五个 `services/mcp/*/src/*/server.py` 的当前功能为准。
- 角色权限以 `services/control-plane/application/identity/model.py` 为准。
- 界面是重新绘制的静态示意，不是后端可交互页面；改动功能文案时应同步检查其专业边界和“静态示意”标识。
