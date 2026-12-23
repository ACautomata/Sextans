import { expect, test } from "@playwright/test";

const MOCK_API_PORT = process.env.MOCK_API_PORT ?? "8010";

async function loginAndSend(page: import("@playwright/test").Page, text: string) {
  await page.goto("/");
  await page.getByLabel("账号").fill("lin");
  await page.getByLabel("密码").fill("secret");
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page.getByRole("heading", { name: "高镍三元电解液添加剂筛查" })).toBeVisible();
  await page.getByPlaceholder("描述你的研发目标…").fill(text);
  await page.getByRole("button", { name: "发送" }).click();
}

test.describe("异步 MCP 操作", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("操作中、等待、补充输入、恢复、完成与断线重放", async ({ page }) => {
    await loginAndSend(page, "执行异步物性核验");
    await expect(page.getByText("操作已提交，等待完成")).toBeVisible();
    await expect(page.getByText("等待异步操作完成；您可以继续输入，结果到达后会自动恢复。")).toBeVisible();
    const composer = page.getByPlaceholder("描述你的研发目标…");
    await expect(composer).toBeEnabled();
    await composer.fill("异步等待期间补充纯度约束");
    await page.getByRole("button", { name: "发送" }).click();
    await expect(page.getByText("异步等待期间补充纯度约束").last()).toBeVisible();
    await page.reload();
    await expect(page.getByText("等待异步操作完成；您可以继续输入，结果到达后会自动恢复。")).toBeVisible();
    await expect(page.getByText("确定性异步核验已完成，计算结果为 42。")).toBeVisible();
    await expect(page.getByText("操作已完成，正在恢复助手")).toHaveCount(1);
    await expect(page.getByText("等待您确认后继续。")).toHaveCount(0);
  });

  test("异步失败展示真实失败结果，不伪称成功", async ({ page }) => {
    await loginAndSend(page, "执行异步失败核验");
    await expect(page.getByText("操作失败", { exact: true })).toBeVisible();
    await expect(page.getByText("异步操作失败：确定性异步核验失败。")).toBeVisible();
    await expect(page.getByText("确定性异步核验已完成，计算结果为 42。")).toHaveCount(0);
  });
});
