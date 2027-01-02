import { expect, test, type Page } from "@playwright/test";

const MOCK_API_PORT = process.env.MOCK_API_PORT ?? "8010";
const SURFACES = [
  "hot_note",
  "memory_index",
  "activity_timeline",
  "team_board",
  "review_detail",
  "validation_detail",
];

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

async function expectNativeRegions(page: Page, includeLiveStream = true) {
  const pinned = page.getByRole("region", { name: "置顶记忆卡片", exact: true });
  await expect(pinned.getByText("上下文目标：核对含硫添加剂")).toBeVisible();
  await expect(pinned.getByText("固定热点：配方相容性")).toBeVisible();
  await expect(pinned.getByText("版本 3")).toBeVisible();
  await expect(
    pinned.locator("li", { hasText: "context-goal" }).getByRole("link", { name: "原始事实 #1" }),
  ).toHaveAttribute("href", "/api/sessions/s1/raw-records/raw-ctx-1");

  const unpinned = page.getByRole("region", { name: "未置顶记忆卡片", exact: true });
  await expect(unpinned.getByText("上下文记忆摘要", { exact: true })).toBeVisible();
  await expect(
    unpinned.locator("li", { hasText: "context-memory" }).getByRole("link", { name: "原始事实 #1" }),
  ).toHaveAttribute("href", "/api/sessions/s1/raw-records/raw-ctx-1");

  const timeline = page.getByRole("region", { name: "统一事件流" });
  await expect(timeline.getByText("团队任务更新")).toBeVisible();
  await expect(timeline.getByText("团队定向消息")).toBeVisible();

  const team = page.getByRole("region", { name: "协作者团队" });
  await expect(team.getByText("上下文任务：核对证据", { exact: true })).toBeVisible();
  await expect(team.getByText("已完成").first()).toBeVisible();
  await expect(team.getByText("上下文任务详情")).toBeVisible();
  await expect(team.getByText("上下文任务结果")).toBeVisible();
  await expect(team.getByText("上下文定向消息")).toBeVisible();
  await expect(team.getByLabel("请求主助手调整任务")).toBeVisible();

  const stream = page.getByRole("region", { name: "消息流" });
  if (includeLiveStream) {
    await expect(stream.getByText("已放行").first()).toBeVisible();
    await expect(stream.getByText("常规查询，符合当前任务范围").first()).toBeVisible();
    await expect(stream.locator('[data-query-record="call-ctx-validate"]')).toBeVisible();
    await expect(stream.getByText("领域服务返回成功，领域核验未通过")).toBeVisible();
    await expect(stream.getByText(/锂盐超量/).first()).toBeVisible();
    await expect(stream.locator(".query-validation-issues").first()).toBeVisible();
  } else {
    await expect(stream.getByText("探索记录，不能确认为正式候选")).toBeVisible();
    await expect(stream.getByText(/锂盐超量/).first()).toBeVisible();
    await expect(stream.locator(".artifact-validation-issues").first()).toBeVisible();
  }
}

async function expectNoSurfaceReplacement(page: Page) {
  await expect(page.locator("[data-generated-surface]")).toHaveCount(0);
  await expect(page.locator("[data-legacy-surface-replay]")).toHaveCount(0);
  await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
  await expect(page.getByText("此界面暂不可用，已降级为文字说明。")).toHaveCount(0);
}

test.describe("上下文与协作区域原生展示", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("旧会话与无生成界面事件时固定展示保持原样", async ({ page }) => {
    await login(page);
    const pinned = page.getByRole("region", { name: "置顶记忆卡片", exact: true });
    await expect(pinned.getByText("验证低温配方")).toBeVisible();
    await expect(pinned.getByText("离子电导率")).toBeVisible();
    await expect(pinned.getByText("版本 1")).toBeVisible();
    await expect(page.locator("[data-generated-surface]")).toHaveCount(0);
    await expect(page.locator("[data-legacy-surface-replay]")).toHaveCount(0);
    await expect(pinned.locator("iframe")).toHaveCount(0);
    await expect(page.getByRole("region", { name: "未置顶记忆卡片", exact: true })).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });

  test("新会话六个明细 surface 请求被拒绝，六区域原生组件完整保留且刷新后不变", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "上下文展示");
    await expect(page.getByText("右侧明细区域已由原生组件展示。")).toBeVisible();

    await expectNativeRegions(page);
    await expectNoSurfaceReplacement(page);
    const stream = page.getByRole("region", { name: "消息流" });
    await expect(stream.getByText("已拒绝").first()).toBeVisible();

    await page.reload();
    await expectNativeRegions(page, false);
    await expectNoSurfaceReplacement(page);
    expect(pageErrors).toEqual([]);
  });

  for (const prompt of ["上下文降级", "上下文错配"]) {
    test(`偶发非 message interface.generated 事件不挂载生成界面也不替换原生区域（${prompt}）`, async ({ page }) => {
      const pageErrors: string[] = [];
      page.on("pageerror", (error) => pageErrors.push(error.message));
      await login(page);
      await send(page, prompt);
      await expect(page.getByText("右侧明细区域已由原生组件展示。").last()).toBeVisible();
      await expectNativeRegions(page);
      await expectNoSurfaceReplacement(page);

      await page.reload();
      await expectNativeRegions(page, false);
      await expectNoSurfaceReplacement(page);
      expect(pageErrors).toEqual([]);
    });
  }

  test("旧归档的非 message surface 记录只读回放且不替换任何原生区域", async ({ page, request }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__seed-legacy-surfaces`);
    await page.reload();

    await expectNativeRegions(page, false);
    await expect(page.locator("[data-generated-surface]")).toHaveCount(0);
    const replays = page.locator("[data-legacy-surface-replay]");
    await expect(replays).toHaveCount(6);
    const surfaces = await replays.evaluateAll((nodes) =>
      nodes.map((node) => node.getAttribute("data-legacy-surface-replay")),
    );
    expect([...surfaces].sort()).toEqual([...SURFACES].sort());
    for (const surface of SURFACES) {
      const block = page.locator(`[data-legacy-surface-replay="${surface}"]`);
      await expect(block.getByText("历史生成明细（只读回放）")).toBeVisible();
      if (surface === "hot_note" || surface === "memory_index") {
        await expect(block.locator('iframe[data-free-view="frame"]')).toHaveCount(0);
        await expect(block.getByText("数据引用暂不可用，无法显示自由视图。")).toBeVisible();
      } else {
        await expect(block.locator('iframe[data-free-view="frame"]')).toHaveCount(1);
      }
    }

    const cards = page.getByRole("region", { name: "记忆卡片", exact: true });
    await expect(cards.getByText("上下文目标：核对含硫添加剂")).toBeVisible();
    await expect(cards.getByText("固定热点：配方相容性")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });
});
