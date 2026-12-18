import { expect, test } from "@playwright/test";

const MOCK_API_PORT = process.env.MOCK_API_PORT ?? "8010";

async function login(page: import("@playwright/test").Page) {
  await page.goto("/");
  await page.getByLabel("账号").fill("lin");
  await page.getByLabel("密码").fill("secret");
  await page.getByRole("button", { name: "登录" }).click();
  await expect(
    page.getByRole("heading", { name: "高镍三元电解液添加剂筛查" }),
  ).toBeVisible();
}

async function send(page: import("@playwright/test").Page, text: string) {
  await page.getByPlaceholder("描述你的研发目标…").fill(text);
  await page.getByRole("button", { name: "发送" }).click();
}

test.describe("完整 E2E 流程", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("自动审核拒绝路径展示拒绝原因且不执行工具", async ({ page }) => {
    await login(page);
    await send(page, "尝试越权校验配方");
    await expect(page.getByText("自动审核 · 已拒绝").first()).toBeVisible();
    await expect(page.getByText("该查询不在当前已启用能力允许的范围内").first()).toBeVisible();
    await expect(
      page.getByText("该查询超出当前已启用能力的范围，已拒绝执行。"),
    ).toBeVisible();
  });

  test("人工编辑参数后确认恢复执行", async ({ page }) => {
    await login(page);
    await send(page, "批量计算候选分子物性");
    await expect(page.getByText("自动审核 · 需您确认").first()).toBeVisible();
    const confirmCard = page.locator(".confirm-card");
    await confirmCard.getByRole("button", { name: "编辑参数" }).click();
    const editor = confirmCard.getByLabel("查询参数");
    await editor.fill('{"smiles":["C1=COC(=O)O1"],"properties":["molecular_weight"]}');
    await confirmCard.getByRole("button", { name: "提交修改" }).click();
    await expect(
      page.getByText("批量物性计算已按您的确认完成，候选分子物性已整理。"),
    ).toBeVisible();
    await expect(page.getByText("自动审核 · 已放行").first()).toBeVisible();
  });

  test("人工拒绝后跳过工具并继续回复", async ({ page }) => {
    await login(page);
    await send(page, "批量计算候选分子物性");
    await expect(page.getByText("自动审核 · 需您确认").first()).toBeVisible();
    await page.locator(".confirm-card").getByRole("button", { name: "拒绝" }).click();
    await expect(page.getByText("自动审核 · 已拒绝").first()).toBeVisible();
    await expect(
      page.getByText("已按您的拒绝跳过该查询，未执行批量物性计算。"),
    ).toBeVisible();
  });

  test("产物卡片确认后状态变为已确认", async ({ page }) => {
    await login(page);
    await send(page, "批量计算候选分子物性");
    await page.locator(".confirm-card").getByRole("button", { name: "确认" }).click();
    await expect(
      page.getByText("批量物性计算已按您的确认完成，候选分子物性已整理。"),
    ).toBeVisible();
    await expect(page.locator(".artifact-card")).toHaveCount(2);
    const artifact = page.locator(".artifact-card").last();
    await artifact.getByRole("button", { name: "确认" }).click();
    await expect(artifact.locator(".artifact-status")).toHaveText("已确认");
    await expect(artifact.getByText("已确认 · 可作为交接的引用产物")).toBeVisible();
  });

  test("切换自动/手动审核模式", async ({ page }) => {
    await login(page);
    const toggle = page.getByRole("button", { name: "自动模式" });
    await expect(toggle).toBeVisible();
    await toggle.click();
    await expect(page.getByRole("button", { name: "手动模式" })).toBeVisible();
  });

  test("下游会话初始化失败后可重试初始化", async ({ page }) => {
    await login(page);
    await page.getByRole("button", { name: "交接 → 配方筛查" }).click();
    const instructionDialog = page.getByRole("dialog", { name: "交接说明" });
    await instructionDialog.getByLabel("交接说明（可选）").fill("初始化失败");
    await instructionDialog.getByRole("button", { name: "生成交接文档" }).click();
    const preview = page.getByRole("dialog", { name: "交接文档预览" });
    await preview.getByRole("button", { name: "确认交接" }).click();

    await expect(page.getByText("下游会话初始化失败，交接文档已保留。")).toBeVisible();
    await page.getByRole("button", { name: "重试初始化" }).click();
    await expect(page.getByText("已根据交接文档开始配方筛查。")).toBeVisible();
    await expect(page.getByText("下游会话初始化失败，交接文档已保留。")).toHaveCount(0);
  });

  test("退出登录返回登录页", async ({ page }) => {
    await login(page);
    await page.getByRole("button", { name: "退出登录" }).click();
    await expect(page.getByRole("heading", { name: "电池化工智能工作台" })).toBeVisible();
    await expect(page.getByRole("button", { name: "登录" })).toBeVisible();
  });
});
