import { expect, test } from "@playwright/test";

test("三个界面示意可通过鼠标和键盘切换", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("./");
  await expect(page.getByRole("heading", { name: "分层能力框架" })).toBeVisible();
  await expect(page.locator("#panel-overview")).toBeVisible();
  await expect(page.locator("#panel-formulation")).toBeHidden();
  await page.locator(".layered-architecture").screenshot({ path: testInfo.outputPath("architecture-desktop.png") });
  await page.getByRole("tab", { name: "02 配方结果" }).click();
  await expect(page.locator("#panel-formulation")).toBeVisible();
  await expect(page.locator("#panel-overview")).toBeHidden();
  await page.locator("#panel-formulation").screenshot({ path: testInfo.outputPath("formulation-desktop.png") });
  await page.getByRole("tab", { name: "02 配方结果" }).press("ArrowRight");
  await expect(page.getByRole("tab", { name: /实验方案/ })).toBeFocused();
  await expect(page.locator("#panel-plan")).toBeVisible();
  await page.locator("#panel-plan").screenshot({ path: testInfo.outputPath("plan-desktop.png") });
  expect(errors).toEqual([]);
});

test("手机端无横向溢出，四层框架保持可读", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("./");
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  expect(overflow).toBe(false);
  await expect(page.locator(".architecture-guardrail")).toBeVisible();
  await page.getByRole("tab", { name: /实验方案/ }).click();
  await expect(page.locator("#panel-plan")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("mobile-full.png"), fullPage: true });
});

test("不启用 JavaScript 时仍可阅读全部静态示意", async ({ browser }) => {
  const context = await browser.newContext({ javaScriptEnabled: false });
  const page = await context.newPage();
  await page.goto("http://127.0.0.1:4174/");
  await expect(page.locator("#panel-overview")).toBeVisible();
  await expect(page.locator("#panel-formulation")).toBeVisible();
  await expect(page.locator("#panel-plan")).toBeVisible();
  await context.close();
});

for (const width of [768, 1024]) {
  test(`放大字号后 ${width}px 布局无横向溢出`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("./");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.getByRole("tab", { name: /配方结果/ }).click();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.getByRole("tab", { name: /实验方案/ }).click();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
}

test("正文、框架图与界面示意使用提高后的字号", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto("./");
  const sizes = await page.evaluate(() => Object.fromEntries([
    ["sectionIntro", ".section-intro"],
    ["capabilityDetail", ".capability-detail ul"],
    ["mapLabel", ".layer-label span"],
    ["mapDetail", ".layer-box small"],
    ["screenConversation", ".assistant-reply p"],
    ["roleDescription", ".role-actions p"],
  ].map(([key, selector]) => [key, Number.parseFloat(getComputedStyle(document.querySelector(selector)).fontSize)])));
  expect(sizes).toEqual({ sectionIntro: 16, capabilityDetail: 15, mapLabel: 15, mapDetail: 12, screenConversation: 14, roleDescription: 14 });
});
