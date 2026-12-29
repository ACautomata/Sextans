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

test.describe("受控生成式界面", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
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

test.describe("旧归档自由视图只读回放与只读交互闸门", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("自由视图：沙箱属性与严格 CSP、原生确认发送继续提问、刷新可重新渲染", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "自由视图");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    const ready = page.locator('[data-generated-interface="openui"]');
    const iframe = ready.locator('[data-free-view="frame"]');
    await expect(iframe).toHaveCount(1);
    await expect(iframe).toHaveAttribute("sandbox", "allow-scripts");
    await expect(iframe).toHaveAttribute("referrerpolicy", "no-referrer");
    await expect(iframe).toHaveAttribute("title", "分子视图");
    expect(await iframe.getAttribute("sandbox")).not.toContain("allow-same-origin");
    await expect(ready.locator('[data-free-view="root"]')).toHaveCSS("height", "260px");
    const srcDoc = (await iframe.getAttribute("srcdoc")) ?? "";
    expect(srcDoc).toContain('"ref":"query_record:q1"');
    expect(srcDoc).toContain('"name":"候选 A"');
    expect(srcDoc).not.toContain("sk-should-not-leak");
    expect(srcDoc.indexOf("window.__SEXTANS_DATA__=")).toBeLessThan(
      srcDoc.indexOf('<div id="status">'),
    );

    const frame = page.frameLocator('[data-free-view="frame"]');
    await expect(frame.getByText("自由视图已加载:候选 A")).toBeVisible();
    await expect(frame.getByText("内嵌说明")).toBeVisible();
    const csp = await frame
      .locator('meta[http-equiv="Content-Security-Policy"]')
      .getAttribute("content");
    expect(csp).toContain("default-src 'none'");
    expect(csp).toContain("connect-src 'none'");
    expect(csp).toContain("frame-src 'none'");
    expect(csp).toContain("form-action 'none'");
    expect(csp).toContain("base-uri 'none'");
    expect(csp).toContain("trusted-types sextans-free-view");
    expect(csp).toContain("https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js");
    expect(
      await frame.locator("body").evaluate(() => {
        const viewWindow = window as unknown as {
          __SEXTANS_TRUST__: { createScriptURL: (url: string) => unknown };
        };
        return typeof viewWindow.__SEXTANS_TRUST__.createScriptURL;
      }),
    ).toBe("function");

    const policyChecks = await frame.locator("body").evaluate(() => {
      const viewWindow = window as unknown as {
        __SEXTANS_TRUST__: { createScriptURL: (url: string) => unknown };
        trustedTypes: {
          createPolicy: (name: string, rules: { createHTML: (value: string) => string }) => unknown;
        };
      };
      let blockedQuery = false;
      let allowedPinned = false;
      let blockedOtherPolicy = false;
      try {
        viewWindow.__SEXTANS_TRUST__.createScriptURL(
          "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js?x=1",
        );
      } catch {
        blockedQuery = true;
      }
      try {
        viewWindow.__SEXTANS_TRUST__.createScriptURL(
          "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js",
        );
        allowedPinned = true;
      } catch {
        allowedPinned = false;
      }
      try {
        viewWindow.trustedTypes.createPolicy("attacker", { createHTML: (value) => value });
      } catch {
        blockedOtherPolicy = true;
      }
      return { blockedQuery, allowedPinned, blockedOtherPolicy };
    });
    expect(policyChecks).toEqual({ blockedQuery: true, allowedPinned: true, blockedOtherPolicy: true });

    const writes: string[] = [];
    page.on("request", (request) => {
      if (request.method() !== "GET" && request.url().includes("/api/")) {
        writes.push(`${request.method()} ${request.url()}`);
      }
    });
    await frame.getByPlaceholder("备注").fill("只改本地临时状态");
    await expect(frame.getByPlaceholder("备注")).toHaveValue("只改本地临时状态");
    await expect(page.locator(".user-instruction-text")).toHaveCount(1);
    expect(writes).toEqual([]);

    await frame.getByRole("button", { name: "继续提问" }).click();
    const prompt = page.locator('[data-continue-asking="prompt"]');
    await expect(prompt).toBeVisible();
    const field = prompt.getByLabel("继续提问内容");
    await expect(field).toHaveValue("请解释这个结果的差异（修订）");
    await field.fill("请解释这个结果的差异（修订）并给出下一步");
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toHaveCount(0);
    await prompt.getByRole("button", { name: "发送" }).click();
    await expect(
      page.locator(".user-instruction-text", { hasText: "请解释这个结果的差异（修订）并给出下一步" }),
    ).toBeVisible();
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toBeVisible();
    await expect(prompt).toHaveCount(0);

    await page.reload();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(1);
    await expect(page.frameLocator('[data-free-view="frame"]').getByText("自由视图已加载:候选 A")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("自由视图加载与重放的自动发送被忽略，仅用户点击后才能继续提问", async ({ page }) => {
    await login(page);
    await send(page, "自由视图自动发送");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    const frame = page.frameLocator('[data-free-view="frame"]');
    await expect(frame.getByText("自动发送已尝试:无令牌")).toBeVisible();
    await page.waitForTimeout(400);
    await expect(page.locator('[data-continue-asking="prompt"]')).toHaveCount(0);
    await expect(page.locator(".user-instruction-text")).toHaveText(["自由视图自动发送"]);
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toHaveCount(0);

    await page.reload();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(1);
    const replayed = page.frameLocator('[data-free-view="frame"]');
    await expect(replayed.getByText("自动发送已尝试:无令牌")).toBeVisible();
    await page.waitForTimeout(400);
    await expect(page.locator('[data-continue-asking="prompt"]')).toHaveCount(0);
    await expect(page.locator(".user-instruction-text")).toHaveText(["自由视图自动发送"]);

    await replayed.getByRole("button", { name: "继续提问" }).click();
    const prompt = page.locator('[data-continue-asking="prompt"]');
    await expect(prompt).toBeVisible();
    await expect(prompt.getByLabel("继续提问内容")).toHaveValue("请解释这个结果的差异（修订）");
    await prompt.getByRole("button", { name: "发送" }).click();
    await expect(
      page.locator(".user-instruction-text", { hasText: "请解释这个结果的差异（修订）" }),
    ).toBeVisible();
  });

  test("自由视图运行时护栏拒绝白名单外与追加 query/fragment 的 URL，且不产生外联请求", async ({ page }) => {
    const externalRequests: string[] = [];
    await page.route("**/*", (route) => {
      const url = route.request().url();
      if (!url.startsWith("http://127.0.0.1")) {
        externalRequests.push(url);
        return route.abort();
      }
      return route.continue();
    });
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "自由视图外联");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    const frame = page.frameLocator('[data-free-view="frame"]');
    await expect(frame.locator("#out")).toContainText("script-query=blocked");
    const text = (await frame.locator("#out").textContent()) ?? "";
    for (const name of [
      "xhr",
      "script-nonpinned",
      "script-wrong-path",
      "script-query",
      "style-query",
      "innerhtml-script",
      "img",
      "frame",
      "form",
      "eval",
    ]) {
      expect(text, name).toContain(`${name}=blocked`);
    }
    await page.waitForTimeout(400);
    expect(externalRequests).toEqual([]);
    expect(pageErrors).toEqual([]);
  });

  test("自由视图字面量非法地址与缺失 dataRef 降级为纯文本，不产生空白或报错", async ({ page }) => {
    const externalRequests: string[] = [];
    await page.route("**/*", (route) => {
      const url = route.request().url();
      if (!url.startsWith("http://127.0.0.1")) {
        externalRequests.push(url);
        return route.abort();
      }
      return route.continue();
    });
    await login(page);
    await send(page, "自由视图非法");
    const fallback = page.locator('section[data-generated-interface="fallback"]');
    await expect(fallback).toHaveCount(1);
    await expect(fallback.first()).toBeVisible();
    await expect(fallback.first().getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);

    await send(page, "自由视图查询参数");
    await expect(fallback).toHaveCount(2);
    await send(page, "自由视图片段");
    await expect(fallback).toHaveCount(3);

    await send(page, "自由视图缺引用");
    await expect(fallback).toHaveCount(4);
    await page.reload();
    await expect(page.locator('section[data-generated-interface="fallback"]')).toHaveCount(4);
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect(externalRequests).toEqual([]);
  });

  test("自由视图多引用注入全部权威记录且刷新后从档案恢复，不泄露凭据", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "自由视图多引用");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    const iframe = page.locator('[data-free-view="frame"]');
    await expect(iframe).toHaveCount(1);
    const srcDoc = (await iframe.getAttribute("srcdoc")) ?? "";
    expect(srcDoc).toContain('"refs":["query_record:q1","query_record:q2"]');
    expect(srcDoc).toContain('"id":"q1"');
    expect(srcDoc).toContain('"id":"q2"');
    expect(srcDoc).not.toContain("sk-should-not-leak");
    const frame = page.frameLocator('[data-free-view="frame"]');
    await expect(frame.getByText("自由视图已加载:2:候选 A,候选 B")).toBeVisible();

    await page.reload();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(1);
    await expect(
      page.frameLocator('[data-free-view="frame"]').getByText("自由视图已加载:2:候选 A,候选 B"),
    ).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("自由视图引用不存在的权威记录时显示占位且不渲染 iframe", async ({ page }) => {
    await login(page);
    await send(page, "自由视图缺记录");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    await expect(page.getByText("数据引用暂不可用，无法显示自由视图。")).toBeVisible();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(page.locator("iframe")).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });

  test("自由视图内联任务数据降级为纯文本，不渲染 iframe", async ({ page }) => {
    await login(page);
    await send(page, "自由视图内联数据");
    await expect(page.getByText("已生成界面，但内容不符合受控要求，已降级为文字说明。")).toBeVisible();
    await page.reload();
    const fallback = page.locator('section[data-generated-interface="fallback"]');
    await expect(fallback).toHaveCount(1);
    await expect(fallback.first().getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });
});

test.describe("产物展示迁移", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("产物展示：受控组件呈现数据关键内容，不挂自由视图，原生控件与核验状态保持，刷新恢复", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "产物展示");
    await expect(page.getByText("已按权威产物数据展示候选分子界面。")).toBeVisible();

    const card = page.locator(".artifact-card").filter({ hasText: "候选分子（展示）" });
    await expect(card).toHaveCount(1);
    const generated = card.locator('[data-generated-interface="openui"]');
    await expect(generated).toHaveCount(1);
    await expect(card.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(generated.getByText("受控候选分子")).toBeVisible();
    await expect(generated.getByText("1,3-丙烷磺酸内酯")).toBeVisible();
    await expect(generated.getByText("O=S1(=O)CCCO1")).toBeVisible();
    await expect(generated.getByText("-6.8")).toBeVisible();

    // 原有固定表格不重复渲染；原生状态、核验报告与操作按钮保持不变。
    await expect(card.locator(".molecule-table")).toHaveCount(0);
    await expect(card.locator(".artifact-status")).toHaveText("待确认");
    await expect(card.getByText("领域核验")).toBeVisible();
    await expect(card.getByText("核验通过")).toBeVisible();
    await expect(card.getByRole("button", { name: "确认产物" })).toBeVisible();
    await expect(card.getByRole("button", { name: "编辑产物" })).toBeVisible();
    await expect(card.getByRole("button", { name: "拒绝产物" })).toBeVisible();

    await card.getByRole("button", { name: "确认产物" }).click();
    await expect(card.locator(".artifact-status")).toHaveText("已确认");

    await page.reload();
    await expect(page.getByText("已按权威产物数据展示候选分子界面。")).toBeVisible();
    const restored = page.locator(".artifact-card").filter({ hasText: "候选分子（展示）" });
    await expect(restored.locator('[data-generated-interface="openui"]')).toHaveCount(1);
    await expect(restored.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(
      restored.locator('[data-generated-interface="openui"]').getByText("1,3-丙烷磺酸内酯"),
    ).toBeVisible();
    await expect(restored.locator(".artifact-status")).toHaveText("已确认");
    await expect(restored.getByRole("button", { name: "编辑产物" })).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });

  test("产物展示降级：拒绝或降级时回退到既有固定卡片，不空白且刷新保持", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "产物展示降级");
    await expect(page.getByText("已按原有固定卡片展示候选分子。")).toBeVisible();

    const card = page.locator(".artifact-card").filter({ hasText: "候选分子（降级展示）" });
    await expect(card).toHaveCount(1);
    await expect(card.locator(".molecule-table")).toBeVisible();
    await expect(card.getByText("1,3-丙烷磺酸内酯")).toBeVisible();
    await expect(card.getByText("M-001")).toBeVisible();
    await expect(card.locator('[data-generated-interface="openui"]')).toHaveCount(0);
    await expect(card.getByText("本轮数据不适合完整渲染，已降级为文字说明")).toBeVisible();
    await expect(page.locator("[data-generated-interface]")).toHaveCount(0);
    await expect(card.locator(".artifact-status")).toHaveText("待确认");
    await expect(card.getByText("核验通过")).toBeVisible();
    await expect(card.getByRole("button", { name: "确认产物" })).toBeVisible();
    await expect(card.getByRole("button", { name: "编辑产物" })).toBeVisible();

    await page.reload();
    await expect(page.getByText("已按原有固定卡片展示候选分子。")).toBeVisible();
    const restored = page.locator(".artifact-card").filter({ hasText: "候选分子（降级展示）" });
    await expect(restored.locator(".molecule-table")).toBeVisible();
    await expect(restored.locator("[data-generated-interface]")).toHaveCount(0);
    await expect(restored.getByText("本轮数据不适合完整渲染，已降级为文字说明")).toBeVisible();
    await expect(restored.getByText("1,3-丙烷磺酸内酯")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("产物展示多产物：各自绑定对应产物，不混淆记录，原生导出与操作控件保持", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "产物展示多产物");
    await expect(page.getByText("已分别按权威产物数据展示两个产物界面。")).toBeVisible();

    const moleculeCard = page.locator(".artifact-card").filter({ hasText: "候选分子（展示）" });
    const planCard = page.locator(".artifact-card").filter({ hasText: "实验方案（展示）" });
    await expect(moleculeCard.locator('[data-generated-interface="openui"]')).toHaveCount(1);
    await expect(planCard.locator('[data-generated-interface="openui"]')).toHaveCount(1);
    await expect(moleculeCard.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(planCard.locator('[data-free-view="frame"]')).toHaveCount(0);

    const moleculeGenerated = moleculeCard.locator('[data-generated-interface="openui"]');
    const planGenerated = planCard.locator('[data-generated-interface="openui"]');
    await expect(moleculeGenerated.getByText("1,3-丙烷磺酸内酯")).toBeVisible();
    await expect(moleculeGenerated.getByText("配制电解液")).toHaveCount(0);
    await expect(planGenerated.getByText("配制电解液")).toBeVisible();
    await expect(planGenerated.getByText("LiPF6")).toBeVisible();
    await expect(planGenerated.getByText("1,3-丙烷磺酸内酯")).toHaveCount(0);

    await expect(moleculeCard.locator(".molecule-table")).toHaveCount(0);
    await expect(planCard.locator(".plan-steps")).toHaveCount(0);
    await expect(planCard.getByRole("button", { name: "导出 Word" })).toBeVisible();
    await expect(planCard.getByRole("button", { name: "导出 PDF" })).toBeVisible();
    await expect(planCard.getByRole("button", { name: "确认产物" })).toBeVisible();
    await expect(moleculeCard.locator(".artifact-status")).toHaveText("待确认");
    await expect(planCard.locator(".artifact-status")).toHaveText("待确认");
    expect(pageErrors).toEqual([]);
  });
});
test.describe("旧归档 3D 分子自由视图只读回放", () => {
  const PINNED_3DMOL = "https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js";
  const SUMMARY_TEXT = "C2H6O：9 个原子，8 个键（权威构象，种子 98859589）";

  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("读取权威构象渲染 3D 视图：固定库 URL 与 SRI、无内联坐标、刷新后仍可读", async ({ page }) => {
    const externalRequests: string[] = [];
    await page.route("**/*", (route) => {
      const url = route.request().url();
      if (!url.startsWith("http://127.0.0.1")) {
        externalRequests.push(url);
        return route.abort();
      }
      return route.continue();
    });
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "自由视图 3D 分子");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    const ready = page.locator('[data-generated-interface="openui"]');
    const iframe = ready.locator('[data-free-view="frame"]');
    await expect(iframe).toHaveCount(1);
    await expect(iframe).toHaveAttribute("sandbox", "allow-scripts");
    expect(await iframe.getAttribute("sandbox")).not.toContain("allow-same-origin");
    await expect(iframe).toHaveAttribute("title", "3D 分子视图");
    await expect(ready.locator('[data-free-view="root"]')).toHaveCSS("height", "420px");
    const srcDoc = (await iframe.getAttribute("srcdoc")) ?? "";
    expect(srcDoc).toContain("default-src 'none'");
    expect(srcDoc).toContain("connect-src 'none'");
    expect(srcDoc).toContain("trusted-types sextans-free-view");
    expect(srcDoc).toContain("window.__SEXTANS_DATA__=");
    expect(srcDoc).toContain('"tool_name":"compute_properties"');
    expect(srcDoc).toContain('"method":"rdkit-etkdg-v3-mmff94"');
    expect(srcDoc).toContain('"seed":98859589');
    expect(srcDoc).toContain('"units":"angstrom"');
    expect(srcDoc).toContain('"molecular_formula":"C2H6O"');
    expect(srcDoc).toContain('"molecular_formula":"C9H8O4"');
    expect(srcDoc).toContain('"x":-0.8595');
    expect(srcDoc).toContain('"x":2.8027');
    expect(srcDoc).toContain(
      `<script src='${PINNED_3DMOL}' integrity="sha384-zxWwO8usW1MzUHquSL3foT+Cw2ndelPQ5bNzHVYdKGiJ0vqvqQ8Y9XeKLmotffmQ" crossorigin="anonymous"></script>`,
    );
    const modelStart = srcDoc.lastIndexOf("<div id='viewer'");
    expect(modelStart).toBeGreaterThan(srcDoc.indexOf("window.__SEXTANS_DATA__="));
    const modelHtml = srcDoc.slice(modelStart);
    expect(modelHtml).toContain("conformer.atoms");
    expect(modelHtml).toContain("window.__SEXTANS_DATA__");
    for (const value of ["-0.8595", "0.0479", "-0.277", "2.8027", "1.7115", "-1.0538"]) {
      expect(modelHtml).not.toContain(value);
    }
    expect(modelHtml).not.toContain("CCO");
    expect(modelHtml).not.toContain("C9H8O4");

    const frame = page.frameLocator('[data-free-view="frame"]');
    await expect(frame.getByText(SUMMARY_TEXT)).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect(externalRequests.length).toBeGreaterThan(0);
    expect(externalRequests.every((url) => url === PINNED_3DMOL)).toBe(true);

    await page.reload();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(1);
    const replayed = page.frameLocator('[data-free-view="frame"]');
    await expect(replayed.getByText(SUMMARY_TEXT)).toBeVisible();
    const replayedSrc =
      (await page.locator('[data-free-view="frame"]').getAttribute("srcdoc")) ?? "";
    expect(replayedSrc).toContain('"method":"rdkit-etkdg-v3-mmff94"');
    expect(replayedSrc).toContain('"molecular_formula":"C9H8O4"');
    expect(replayedSrc).toContain('"seed":98859589');
    expect(pageErrors).toEqual([]);
  });

  test("缺少权威构象时显示中文文字说明，不空白不报错", async ({ page }) => {
    await login(page);
    await send(page, "自由视图 3D 缺构象");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    const frame = page.frameLocator('[data-free-view="frame"]');
    await expect(frame.getByText("无法生成分子构象")).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
    const srcDoc = (await page.locator('[data-free-view="frame"]').getAttribute("srcdoc")) ?? "";
    expect(srcDoc).toContain('"conformer_error"');
    expect(srcDoc).toContain('"code":"embedding_failed"');
  });

  test("3D 视图引用缺失时显示不可用占位且不渲染 iframe", async ({ page }) => {
    await login(page);
    await send(page, "自由视图 3D 缺记录");
    await expect(page.getByText("已生成自由视图界面。")).toBeVisible();
    await page.reload();
    await expect(page.getByText("数据引用暂不可用，无法显示自由视图。")).toBeVisible();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(page.locator("iframe")).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });

  test("自造坐标与由结构文本生成几何被拒绝，降级为纯文本且不外联", async ({ page }) => {
    const externalRequests: string[] = [];
    await page.route("**/*", (route) => {
      const url = route.request().url();
      if (!url.startsWith("http://127.0.0.1")) {
        externalRequests.push(url);
        return route.abort();
      }
      return route.continue();
    });
    await login(page);
    await send(page, "自由视图 3D 自造坐标");
    await expect(page.getByText("已生成界面，但内容不符合受控要求，已降级为文字说明。")).toBeVisible();
    const fallback = page.locator('section[data-generated-interface="fallback"]');
    await expect(fallback).toHaveCount(1);
    await expect(fallback.first().getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);

    await send(page, "自由视图 3D 结构文本几何");
    await expect(fallback).toHaveCount(2);
    await page.reload();
    await expect(page.locator('section[data-generated-interface="fallback"]')).toHaveCount(2);
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect(externalRequests).toEqual([]);
  });
});
test.describe("受控 3D 分子视图", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  async function watchExternal(page: Page) {
    const external: string[] = [];
    await page.route("**/*", (route) => {
      const url = route.request().url();
      if (!url.startsWith("http://127.0.0.1")) {
        external.push(url);
        return route.abort();
      }
      return route.continue();
    });
    return external;
  }

  test("受控三维视图渲染构象与本地旋转缩放、无宿主注入与外联，刷新后一致恢复", async ({ page }) => {
    const external = await watchExternal(page);
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "受控三维分子视图");
    await expect(page.getByText("已生成受控三维分子视图。")).toBeVisible();

    const root = page.locator('[data-molecule3d="root"]');
    await expect(root).toHaveCount(1);
    await expect(root).toHaveAttribute("data-atom-count", "9");
    await expect(root).toHaveAttribute("data-bond-count", "8");
    await expect(page.locator("[data-molecule3d-atom]")).toHaveCount(9);
    await expect(page.locator("[data-molecule3d-bond]")).toHaveCount(8);
    await expect(page.locator("iframe")).toHaveCount(0);
    expect(
      await page.evaluate(
        () => (window as unknown as Record<string, unknown>).__SEXTANS_DATA__ === undefined,
      ),
    ).toBe(true);

    const firstCx = async () =>
      page.locator('[data-molecule3d-atom="0"] circle').getAttribute("cx");
    const initialCx = await firstCx();
    const initialXs = await page
      .locator("[data-molecule3d-atom]")
      .evaluateAll((nodes) =>
        nodes.map((node) => `${node.getAttribute("data-element")}:${node.getAttribute("data-x")}`).sort(),
      );

    await page.getByRole("button", { name: "向右旋转" }).click();
    await expect(root).not.toHaveAttribute("data-yaw", "0");
    expect(await firstCx()).not.toBe(initialCx);
    await page.getByRole("button", { name: "放大" }).click();
    expect(Number(await root.getAttribute("data-zoom"))).toBeGreaterThan(1);
    await page.getByRole("button", { name: "重置视角" }).click();
    await expect(root).toHaveAttribute("data-yaw", "0");
    expect(await firstCx()).toBe(initialCx);
    expect(external).toEqual([]);
    expect(pageErrors).toEqual([]);

    await page.reload();
    const replayRoot = page.locator('[data-molecule3d="root"]');
    await expect(replayRoot).toHaveCount(1);
    await expect(replayRoot).toHaveAttribute("data-atom-count", "9");
    await expect(page.locator("[data-molecule3d-atom]")).toHaveCount(9);
    const replayXs = await page
      .locator("[data-molecule3d-atom]")
      .evaluateAll((nodes) =>
        nodes.map((node) => `${node.getAttribute("data-element")}:${node.getAttribute("data-x")}`).sort(),
      );
    expect(replayXs).toEqual(initialXs);
    expect(await firstCx()).toBe(initialCx);
    await expect(page.locator("iframe")).toHaveCount(0);
    expect(
      await page.evaluate(
        () => (window as unknown as Record<string, unknown>).__SEXTANS_DATA__ === undefined,
      ),
    ).toBe(true);
    expect(external).toEqual([]);
    expect(pageErrors).toEqual([]);
  });

  test("缺少权威构象时显示中文说明且不绘制示意几何", async ({ page }) => {
    const external = await watchExternal(page);
    await login(page);
    await send(page, "受控三维缺构象");
    await expect(page.getByText("该分子暂无可用的权威构象数据，已显示中文说明。")).toBeVisible();
    const empty = page.locator('[data-molecule3d="empty"]');
    await expect(empty).toHaveCount(1);
    await expect(empty.getByText("该分子暂无可用的权威构象数据。")).toBeVisible();
    await expect(page.locator("[data-molecule3d-atom]")).toHaveCount(0);
    await expect(empty.locator("circle, polygon, path")).toHaveCount(0);
    await expect(page.locator("iframe")).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect(external).toEqual([]);
  });

  test("构象带结构化错误时显示来源中文原因且不报错，刷新后仍一致显示", async ({ page }) => {
    const external = await watchExternal(page);
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "受控三维构象错误");
    await expect(page.getByText("构象生成未成功，已在三维视图中显示原因。")).toBeVisible();
    const message = "构象生成失败：结构无法嵌入三维空间";
    await expect(page.locator('[data-molecule3d="empty"]').getByText(message)).toBeVisible();
    await expect(page.locator("[data-molecule3d-atom]")).toHaveCount(0);
    await expect(page.locator('[data-molecule3d="empty"] circle')).toHaveCount(0);
    expect(external).toEqual([]);
    expect(pageErrors).toEqual([]);

    await page.reload();
    await expect(page.locator('[data-molecule3d="empty"]').getByText(message)).toBeVisible();
    await expect(page.locator("[data-molecule3d-atom]")).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });

  test("呈现审核发现坐标不一致时硬性拒绝且不渲染三维几何，保留中文理由与来源查询记录", async ({ page }) => {
    const external = await watchExternal(page);
    const reason = "三维分子视图的构象坐标与来源查询记录中的权威构象不一致，请逐字转写来源结果中的原子与化学键";
    await login(page);
    await send(page, "受控三维坐标不一致");
    await expect(page.getByText("三维视图坐标未通过来源一致性核对，已保留原始查询记录。")).toBeVisible();
    await expect(page.getByText(reason)).toBeVisible();
    await expect(page.getByText("已拒绝").first()).toBeVisible();
    await expect(page.locator('[data-molecule3d="root"]')).toHaveCount(0);
    await expect(page.locator("[data-molecule3d-atom]")).toHaveCount(0);
    await expect(page.locator("iframe")).toHaveCount(0);
    await expect(page.locator('[data-query-record^="call-props-3d-"]').first()).toBeVisible();

    await page.reload();
    await expect(page.getByText("三维视图坐标未通过来源一致性核对，已保留原始查询记录。")).toBeVisible();
    await expect(page.locator("[data-molecule3d-atom]")).toHaveCount(0);
    expect(
      await page.evaluate(
        () => (window as unknown as Record<string, unknown>).__SEXTANS_DATA__ === undefined,
      ),
    ).toBe(true);
    expect(external).toEqual([]);
  });
});

test.describe("查询记录展示迁移", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("新路径实时自由视图查询记录事件回退启发式只读表格并保留原生审核与核验", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "查询记录展示");
    await expect(page.getByText("已根据权威查询记录生成文献依据视图。")).toBeVisible();

    const record = page.locator('[data-query-record="call-query-view"]');
    await expect(record).toHaveCount(1);
    await expect(record).toHaveAttribute("data-query-record-display", "heuristic");
    await expect(record.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(record.locator('[data-generated-interface="openui"]')).toHaveCount(0);
    await expect(page.locator("iframe")).toHaveCount(0);
    await expect(page.getByText("自动审核").first()).toBeVisible();
    await expect(page.getByText("已放行").first()).toBeVisible();
    await expect(record.getByText("领域服务返回成功，带警告通过")).toBeVisible();
    await expect(record.getByText(/第 2 条文献缺少页码/)).toBeVisible();
    const hostHasGlobal = await page.evaluate(() => "__SEXTANS_DATA__" in window);
    expect(hostHasGlobal).toBe(false);
    await expect(page.getByRole("alert")).toHaveCount(0);

    await page.reload();
    await expect(page.locator("iframe")).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });

  test("旧归档查询记录自由视图只读回放按权威载荷渲染文献依据且不污染宿主全局", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "查询记录展示");
    await expect(page.getByText("已根据权威查询记录生成文献依据视图。")).toBeVisible();

    await page.reload();
    const iframe = page.locator('[data-free-view="frame"]');
    await expect(iframe).toHaveCount(1);
    await expect(iframe).toHaveAttribute("sandbox", "allow-scripts");
    const srcDoc = (await iframe.getAttribute("srcdoc")) ?? "";
    expect(srcDoc).toContain('"ref":"query_record:call-query-view"');
    expect(srcDoc).toContain('"title":"高镍三元正极电解液成膜添加剂研究进展"');
    expect(srcDoc).toContain('"identifier":"10.1000/sextans.2023.001"');
    expect(srcDoc).toContain('"identifier":"CN114123456A"');
    expect(srcDoc.indexOf("window.__SEXTANS_DATA__=")).toBeLessThan(
      srcDoc.indexOf('id="evidence"'),
    );
    const modelHtml = srcDoc.slice(srcDoc.indexOf('<div id="evidence">'));
    expect(modelHtml).not.toContain("高镍三元正极电解液成膜添加剂研究进展");
    expect(modelHtml).not.toContain("CN114123456A");
    expect(modelHtml).not.toContain("碳酸亚乙烯酯（VC）在正极表面优先氧化");

    const frame = page.frameLocator('[data-free-view="frame"]');
    await expect(frame.getByText(/高镍三元正极电解液成膜添加剂研究进展/)).toBeVisible();
    await expect(frame.getByText(/10\.1000\/sextans\.2023\.001/)).toBeVisible();
    await expect(frame.getByText(/CN114123456A/)).toBeVisible();
    await expect(frame.getByText(/第 3 页/)).toBeVisible();
    await expect(frame.getByText(/实施例 1/)).toBeVisible();

    expect(await page.evaluate(() => "__SEXTANS_DATA__" in window)).toBe(false);
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });

  test("查询记录展示降级：回退到启发式结果表并保留原生核验，刷新后不空白", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "查询记录展示降级");
    await expect(page.getByText("查询记录展示已降级为原有表格。")).toBeVisible();

    const record = page.locator('[data-query-record="call-query-degrade"]');
    await expect(record).toHaveCount(1);
    await expect(record).toHaveAttribute("data-query-record-display", "heuristic");
    await expect(page.getByText("本轮展示不适合完整渲染，已降级为原有表格").first()).toBeVisible();
    await expect(page.locator('[data-generated-interface="openui"]')).toHaveCount(0);
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);

    await record.getByRole("button", { name: /化合物检索/ }).click();
    await expect(record.getByRole("heading", { name: "结果" })).toBeVisible();
    await expect(record.getByRole("cell", { name: "碳酸乙烯酯" })).toBeVisible();
    await expect(record.getByRole("cell", { name: "C1COC(=O)O1" })).toBeVisible();
    await expect(record.getByText("领域服务返回成功，领域核验未通过")).toBeVisible();
    await expect(record.getByText(/结构式与名称不一致/).first()).toBeVisible();
    await expect(page.getByText("已放行").first()).toBeVisible();

    await page.reload();
    await expect(page.getByText("本轮展示不适合完整渲染，已降级为原有表格").first()).toBeVisible();
    await expect(page.locator('[data-free-view="frame"]')).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });
});

test.describe("新界面自由视图与 dataRef 退役", () => {
  test.beforeEach(async ({ request }) => {
    await request.post(`http://127.0.0.1:${MOCK_API_PORT}/__reset`);
  });

  test("实时自由视图与 dataRef 事件不挂载 iframe、不创建宿主数据全局并回退原生只读与中文理由", async ({ page }) => {
    const externalRequests: string[] = [];
    await page.route("**/*", (route) => {
      const url = route.request().url();
      if (!url.startsWith("http://127.0.0.1")) {
        externalRequests.push(url);
        return route.abort();
      }
      return route.continue();
    });
    const pageErrors: string[] = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await login(page);
    await send(page, "新路径禁用自由视图测试");
    await expect(page.getByText("已处理实时界面请求。")).toBeVisible();

    await expect(page.locator("iframe")).toHaveCount(0);
    await expect(page.locator("[data-free-view]")).toHaveCount(0);
    await expect(page.locator('[data-generated-interface="openui"]')).toHaveCount(0);
    await expect(page.getByText("此界面暂不可用，已降级为文字说明。").first()).toBeVisible();
    await expect(page.getByText("不应渲染的实时自由视图")).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);

    const hostHasGlobal = await page.evaluate(
      () => "__SEXTANS_DATA__" in window || "__SEXTANS_TRUST__" in window,
    );
    expect(hostHasGlobal).toBe(false);

    const record = page.locator('[data-query-record="call-live-fv-q"]');
    await expect(record).toHaveCount(1);
    await expect(record).toHaveAttribute("data-query-record-display", "heuristic");
    await record.getByRole("button", { expanded: false }).first().click();
    await expect(record.getByText("候选 A")).toBeVisible();
    expect(externalRequests).toEqual([]);

    await page.reload();
    await expect(page.locator("iframe")).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });
});
