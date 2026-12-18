import { expect, test } from "@playwright/test";

const MOCK_API_PORT = process.env.MOCK_API_PORT ?? "8010";

test.describe("关键路径 @smoke", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("登录 → 流式回复 → 工具调用 → 自动审核升级 → 人工确认 → 交接确认 → 下游会话只读上级", async ({
    page,
  }) => {
    await page.goto("/");
    await expect(page.getByRole("heading", { name: "电池化工智能工作台" })).toBeVisible();
    await page.getByLabel("账号").fill("lin");
    await page.getByLabel("密码").fill("secret");
    await page.getByRole("button", { name: "登录" }).click();

    await expect(
      page.getByRole("heading", { name: "高镍三元电解液添加剂筛查" }),
    ).toBeVisible();
    const composer = page.getByPlaceholder("描述你的研发目标…");
    await composer.fill("帮我批量计算 25 个候选分子的物性");
    await page.getByRole("button", { name: "发送" }).click();

    // 流式回复
    await expect(page.getByText("正在检索化合物库，并计算候选分子物性…")).toBeVisible();

    // 工具调用展示 + 自动审核升级为需确认
    await expect(page.getByText("自动审核 · 需您确认").first()).toBeVisible();
    await expect(page.getByText("物性数据库计算").first()).toBeVisible();
    await expect(page.getByText("批量计算大量分子的物性").first()).toBeVisible();
    const confirmCard = page.locator(".confirm-card");
    await expect(confirmCard.getByRole("button", { name: "确认" })).toBeVisible();

    // 人工确认后恢复执行
    await confirmCard.getByRole("button", { name: "确认" }).click();
    await expect(
      page.getByText("批量物性计算已按您的确认完成，候选分子物性已整理。"),
    ).toBeVisible();
    await expect(page.getByText("自动审核 · 已放行").first()).toBeVisible();
    await expect(page.getByText("候选分子（2 个）").first()).toBeVisible();

    // 交接说明 → 预览 → 确认
    await page.getByRole("button", { name: "交接 → 配方筛查" }).click();
    const instructionDialog = page.getByRole("dialog", { name: "交接说明" });
    await instructionDialog.getByLabel("交接说明（可选）").fill("优先考虑成膜性能");
    await instructionDialog.getByRole("button", { name: "生成交接文档" }).click();

    const preview = page.getByRole("dialog", { name: "交接文档预览" });
    await expect(preview).toBeVisible();
    await expect(preview.getByLabel("任务说明")).toHaveValue(
      "基于上游候选分子筛选满足高镍三元电解液要求的配方。",
    );
    await preview.getByRole("button", { name: "确认交接" }).click();

    // 跳转到下游会话
    await expect(
      page.getByRole("heading", { name: "高镍三元电解液添加剂筛查 · 配方筛查" }),
    ).toBeVisible();
    await expect(
      page.getByText("交接文档 · 来自「高镍三元电解液添加剂筛查」"),
    ).toBeVisible();
    await expect(page.getByText("已根据交接文档开始配方筛查。")).toBeVisible();

    // 下游只读访问上级产物
    await expect(page.getByText("来自上级会话 · 只读").first()).toBeVisible();

    // 上级会话交接后只读
    const lineage = page.getByRole("complementary", { name: "会话脉络" });
    await lineage
      .getByRole("button", { name: /高镍三元电解液添加剂筛查/ })
      .first()
      .click();
    await expect(page.getByPlaceholder("上级会话只读")).toBeDisabled();
  });
});
