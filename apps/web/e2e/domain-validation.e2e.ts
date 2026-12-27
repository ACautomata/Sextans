import { expect, test, type Page } from "@playwright/test";

const MOCK_API_PORT = process.env.MOCK_API_PORT ?? "8010";

async function login(page: Page) {
  await page.goto("/");
  await page.getByLabel("账号").fill("lin");
  await page.getByLabel("密码").fill("secret");
  await page.getByRole("button", { name: "登录" }).click();
}

async function send(page: Page, text: string) {
  await page.getByPlaceholder("描述你的研发目标…").fill(text);
  await page.getByRole("button", { name: "发送" }).click();
}

test.describe("确定性核验与原子发布", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("不合法提案 → 修正 → 独立确认 → 重放同一产物，伪造与篡改不发布", async ({ page }) => {
    await login(page);
    await send(page, "不合法配方");
    await expect(page.getByText("领域服务返回成功，领域核验未通过").first()).toBeVisible();
    await expect(page.getByText("禁用组分与配比之和违反硬约束，请修正后重试")).toBeVisible();
    await expect(page.getByRole("heading", { name: "127 已核验候选" })).toHaveCount(0);
    await page.getByText("核验范围与依据").first().click();
    await expect(page.getByText(/rules-v127/)).toBeVisible();

    await send(page, "修正后重试");
    await expect(page.getByText("需要您确认").first()).toBeVisible();
    await expect(page.getByRole("heading", { name: "127 已核验候选" })).toHaveCount(0);
    await page.locator(".confirm-card").getByRole("button", { name: "确认" }).click();
    await expect(page.getByText("领域服务返回成功，领域核验通过").first()).toBeVisible();
    await expect(page.getByText("独立人工确认后已发布；核验通过仍需人工判断")).toBeVisible();
    await expect(page.getByRole("heading", { name: "127 已核验候选" })).toHaveCount(1);
    await page.reload();
    await expect(page.getByText("独立人工确认后已发布；核验通过仍需人工判断")).toBeVisible();
    await expect(page.getByRole("heading", { name: "127 已核验候选" })).toHaveCount(1);

    await send(page, "重复发布");
    await expect(page.getByText("需要您确认").first()).toBeVisible();
    await page.locator(".confirm-card").getByRole("button", { name: "确认" }).click();
    await expect(page.getByText("独立人工确认后已发布；核验通过仍需人工判断").last()).toBeVisible();
    await expect(page.getByRole("heading", { name: "127 已核验候选" })).toHaveCount(1);

    await send(page, "伪造 passed 发布");
    await expect(page.getByText("伪造 passed 的报告已被权威校验拒绝，未发布候选")).toBeVisible();
    await expect(page.getByText("伪造正式候选")).toHaveCount(0);
    await send(page, "篡改已核验载荷");
    await expect(page.getByText("核验后修改的载荷哈希不匹配，未发布候选")).toBeVisible();
    await expect(page.getByText("篡改后的正式候选")).toHaveCount(0);
    await send(page, "无规则覆盖");
    await expect(page.getByText("领域服务返回成功，无法判定").first()).toBeVisible();
    await expect(page.getByRole("heading", { name: "127 已核验候选" })).toHaveCount(1);
  });
});
