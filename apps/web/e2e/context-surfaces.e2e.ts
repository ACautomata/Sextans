import { expect, test, type Page } from "@playwright/test";

const MOCK_API_PORT = process.env.MOCK_API_PORT ?? "8010";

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

test.describe("上下文与协作展示迁移", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("旧会话与无生成界面事件时固定展示保持原样", async ({ page }) => {
    await login(page);
    const hot = page.getByRole("region", { name: "热点笔记" });
    await expect(hot.getByText("验证低温配方")).toBeVisible();
    await expect(hot.getByText("离子电导率")).toBeVisible();
    await expect(hot.getByText("版本 1")).toBeVisible();
    await expect(hot.locator('[data-generated-surface]')).toHaveCount(0);
    await expect(hot.locator("iframe")).toHaveCount(0);
    await expect(page.getByRole("region", { name: "语义记忆索引" }).getByText("暂无记忆索引")).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
  });

  test("各内容区域渲染生成的明细界面并注入权威数据，原生状态与刷新恢复并存", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "上下文展示");
    await expect(page.getByText("已生成上下文与协作明细界面。")).toBeVisible();

    const hot = page.getByRole("region", { name: "热点笔记" });
    await expect(hot.locator('[data-generated-surface="hot_note"][data-surface-state="openui"]')).toBeVisible();
    await expect(hot.frameLocator('[data-free-view="frame"]').getByText("注入热点:上下文目标：核对含硫添加剂:3")).toBeVisible();
    // The fixed detail body gives way to the generated detail; native metadata and source links stay.
    await expect(hot.getByText("固定热点：配方相容性")).toHaveCount(0);
    await expect(hot.getByText("版本 3")).toBeVisible();
    await expect(hot.getByText("作者：u1")).toBeVisible();
    await expect(hot.getByRole("link", { name: "原始事实 #1" })).toHaveAttribute(
      "href",
      "/api/sessions/s1/raw-records/raw-ctx-1",
    );

    const memory = page.getByRole("region", { name: "语义记忆索引" });
    await expect(memory.frameLocator('[data-free-view="frame"]').getByText("注入记忆:上下文记忆摘要:2")).toBeVisible();
    await expect(memory.getByText("上下文记忆摘要", { exact: true })).toHaveCount(0);
    await expect(memory.getByRole("link", { name: "原始事实 #1" })).toHaveAttribute(
      "href",
      "/api/sessions/s1/raw-records/raw-ctx-1",
    );
    const memorySrc = (await memory.locator('[data-free-view="frame"]').getAttribute("srcdoc")) ?? "";
    expect(memorySrc).not.toContain("ctx-secret-key");

    const timeline = page.getByRole("region", { name: "统一事件流" });
    await expect(timeline.frameLocator('[data-free-view="frame"]').getByText("注入活动:true:true")).toBeVisible();
    // The generated timeline replaces the native activity cards (not additive).
    await expect(timeline.getByText("团队任务更新")).toHaveCount(0);
    await expect(timeline.getByText("团队定向消息")).toHaveCount(0);
    await expect(timeline.getByText("查看原始依据")).toHaveCount(0);

    const team = page.getByRole("region", { name: "协作者团队" });
    await expect(team.frameLocator('[data-free-view="frame"]').getByText(
      "注入看板:上下文任务：核对证据:completed:1",
    )).toBeVisible();
    // Native task status badge, structural title and adjustment form stay;
    // native task/message detail is replaced by the generated board.
    await expect(team.getByText("上下文任务：核对证据", { exact: true })).toBeVisible();
    await expect(team.getByText("已完成").first()).toBeVisible();
    await expect(team.getByLabel("请求主助手调整任务")).toBeVisible();
    await expect(team.getByText("上下文任务详情")).toHaveCount(0);
    await expect(team.getByText("上下文任务结果")).toHaveCount(0);
    await expect(team.getByText("上下文定向消息")).toHaveCount(0);
    await expect(team.locator('[aria-label="团队消息"]')).toHaveCount(0);

    const stream = page.getByRole("region", { name: "消息流" });
    await expect(stream.locator('[data-generated-surface="review_detail"]')).toBeVisible();
    await expect(stream.locator('[data-generated-surface="review_detail"]').frameLocator(
      '[data-free-view="frame"]',
    ).getByText("注入审核:call-ctx-validate:allow")).toBeVisible();
    await expect(stream.locator('[data-generated-surface="validation_detail"]')).toBeVisible();
    await expect(stream.locator('[data-generated-surface="validation_detail"]').frameLocator(
      '[data-free-view="frame"]',
    ).getByText("注入核验:failed:2")).toBeVisible();
    // Native audit states and deterministic validation conclusions remain rendered.
    await expect(stream.getByText("已放行").first()).toBeVisible();
    await expect(stream.getByText("常规查询，符合当前任务范围").first()).toBeVisible();
    await expect(stream.getByText("领域服务返回成功，领域核验未通过")).toBeVisible();
    await expect(stream.getByText(/领域核验/).first()).toBeVisible();
    // Native query/validation detail bodies are replaced (not appended to).
    await expect(stream.locator('[data-query-record="call-ctx-validate"]')).toHaveCount(0);
    await expect(stream.getByText("锂盐超量")).toHaveCount(0);
    await expect(stream.locator(".artifact-validation-issues")).toHaveCount(0);
    await expect(stream.locator(".query-validation-issues")).toHaveCount(0);

    // Regions do not cross-render each other's surfaces.
    await expect(stream.locator('[data-generated-surface="hot_note"]')).toHaveCount(0);
    await expect(stream.locator('[data-generated-surface="team_board"]')).toHaveCount(0);
    await expect(hot.locator('[data-generated-surface="team_board"]')).toHaveCount(0);
    await expect(page.locator('[data-generated-surface="hot_note"]')).toHaveCount(1);
    await expect(page.locator('[data-generated-surface="validation_detail"]')).toHaveCount(1);
    await expect(page.getByRole("alert")).toHaveCount(0);

    await page.reload();
    await expect(
      hot.frameLocator('[data-free-view="frame"]').getByText("注入热点:上下文目标：核对含硫添加剂:3"),
    ).toBeVisible();
    await expect(
      memory.frameLocator('[data-free-view="frame"]').getByText("注入记忆:上下文记忆摘要:2"),
    ).toBeVisible();
    await expect(
      timeline.frameLocator('[data-free-view="frame"]').getByText("注入活动:true:true"),
    ).toBeVisible();
    await expect(
      team.frameLocator('[data-free-view="frame"]').getByText("注入看板:上下文任务：核对证据:completed:1"),
    ).toBeVisible();
    await expect(team.getByText("上下文任务详情")).toHaveCount(0);
    await expect(team.getByText("上下文任务结果")).toHaveCount(0);
    await expect(
      stream.locator('[data-generated-surface="review_detail"]').frameLocator(
        '[data-free-view="frame"]',
      ).getByText("注入审核:call-ctx-validate:allow"),
    ).toBeVisible();
    await expect(
      stream.locator('[data-generated-surface="validation_detail"]').frameLocator(
        '[data-free-view="frame"]',
      ).getByText("注入核验:failed:2"),
    ).toBeVisible();
    await expect(stream.getByText("探索记录，不能确认为正式候选")).toBeVisible();
    // Replacement stays effective for restored validation reports after reload.
    await expect(stream.locator(".artifact-validation-issues")).toHaveCount(0);
    await expect(stream.getByText("锂盐超量")).toHaveCount(0);
    await expect(hot.getByText("版本 3")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("非法明细程序降级为固定展示，不空白不报错，刷新后仍保留固定展示", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "上下文降级");
    await expect(page.getByText("已生成上下文与协作明细界面。")).toBeVisible();
    const hot = page.getByRole("region", { name: "热点笔记" });
    await expect(hot.locator('[data-generated-surface="hot_note"][data-surface-state="fallback"]')).toBeVisible();
    await expect(hot.getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    await expect(hot.getByText("上下文目标：核对含硫添加剂")).toBeVisible();
    await expect(hot.getByText("固定热点：配方相容性")).toBeVisible();
    await expect(hot.locator("iframe")).toHaveCount(0);
    await expect(page.locator('[data-generated-interface="openui"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);

    // Other regions without a valid generated interface keep their fixed displays.
    const timeline = page.getByRole("region", { name: "统一事件流" });
    await expect(timeline.getByText("团队任务更新")).toBeVisible();
    await expect(timeline.getByText("查看原始依据").first()).toBeVisible();
    const team = page.getByRole("region", { name: "协作者团队" });
    await expect(team.getByText("上下文任务详情")).toBeVisible();
    await expect(team.getByText("上下文任务结果")).toBeVisible();
    const stream = page.getByRole("region", { name: "消息流" });
    await expect(stream.locator('[data-query-record="call-ctx-validate"]')).toBeVisible();
    await expect(stream.getByText("锂盐超量").first()).toBeVisible();
    await expect(stream.getByText("已放行").first()).toBeVisible();

    await page.reload();
    await expect(hot.getByText("上下文目标：核对含硫添加剂")).toBeVisible();
    await expect(hot.getByText("固定热点：配方相容性")).toBeVisible();
    await expect(hot.locator('[data-generated-surface="hot_note"]')).toHaveCount(0);
    await expect(hot.locator("iframe")).toHaveCount(0);
    await expect(timeline.getByText("团队任务更新")).toBeVisible();
    await expect(team.getByText("上下文任务详情")).toBeVisible();
    await expect(stream.getByText("锂盐超量").first()).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("引用错误区域的明细界面降级为固定展示，不串扰其他区域", async ({ page }) => {
    await login(page);
    await send(page, "上下文错配");
    await expect(page.getByText("已生成上下文与协作明细界面。")).toBeVisible();
    const hot = page.getByRole("region", { name: "热点笔记" });
    await expect(hot.locator('[data-generated-surface="hot_note"][data-surface-state="fallback"]')).toBeVisible();
    await expect(hot.getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    await expect(hot.getByText("上下文目标：核对含硫添加剂")).toBeVisible();
    await expect(hot.locator("iframe")).toHaveCount(0);
    await expect(page.locator('[data-generated-interface="openui"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });
});
