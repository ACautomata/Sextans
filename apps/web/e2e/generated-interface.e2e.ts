import { expect, test, type Page } from "@playwright/test";

async function login(page: Page) {
  await page.goto("/");
  await page.getByLabel("账号").fill("lin");
  await page.getByLabel("密码").fill("secret");
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page.getByRole("complementary", { name: "会话脉络" })).toBeVisible();
}

async function send(page: Page, text: string) {
  await page.getByLabel("研发目标").fill(text);
  await page.getByRole("button", { name: "发送" }).click();
}

test.describe("受控生成式界面", () => {
  test.beforeEach(async ({ request }) => {
    await request.post("http://127.0.0.1:8010/__reset");
  });

  test("生成界面：完整结束后渲染受控表格，保留审核状态，刷新经原始运行记录恢复", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "生成界面");
    await expect(page.getByText("已通过受控组件生成候选分子界面。")).toBeVisible();
    const ready = page.locator('[data-generated-interface="openui"]');
    await expect(ready).toHaveCount(1);
    await expect(ready.getByText("候选分子")).toBeVisible();
    await expect(ready.getByText("候选 A")).toBeVisible();
    await expect(ready.getByText("CCO")).toBeVisible();
    await expect(ready.getByRole("table")).toBeVisible();

    await expect(page.getByText("自动审核").first()).toBeVisible();
    await expect(page.getByText("已放行").first()).toBeVisible();
    await expect(page.getByText("生成界面").first()).toBeVisible();
    await expect(page.getByText("界面描述符合受控组件与确定性要求").first()).toBeVisible();

    await page.reload();
    await expect(page.locator('[data-generated-interface="openui"]').getByText("候选 A")).toBeVisible();
    await expect(page.getByText("已通过受控组件生成候选分子界面。")).toBeVisible();
    await expect(page.locator('[data-generated-interface="openui"]').getByRole("table")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("降级界面：非法组件降级为纯文本，不空白不报错，刷新后仍降级", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "降级界面");
    await expect(page.getByText("已生成界面，但内容不符合受控要求，已降级为文字说明。")).toBeVisible();
    const fallback = page.locator('[data-generated-interface="fallback"]');
    await expect(fallback.first()).toBeVisible();
    await expect(fallback.first().getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    await expect(page.locator('[data-generated-interface="openui"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);

    await page.reload();
    await expect(page.locator('[data-generated-interface="fallback"]').first()).toBeVisible();
    await expect(page.getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("旧会话与无生成界面事件流保持原样", async ({ page }) => {
    await login(page);
    const lineage = page.getByRole("complementary", { name: "会话脉络" });
    const historical = lineage.getByRole("region", { name: "历史阶段会话（只读）" });
    await historical
      .getByRole("button", { name: /历史高镍三元电解液添加剂筛查：配方筛查/ })
      .click();
    await expect(page.getByText("来自「历史高镍三元电解液添加剂筛查」的交接文档")).toBeVisible();
    await expect(page.locator(".generated-interface")).toHaveCount(0);

    await lineage.getByRole("button", { name: /高镍三元电解液添加剂筛查/ }).first().click();
    await send(page, "修订");
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toBeVisible();
    await expect(page.locator(".generated-interface")).toHaveCount(0);
  });
});
