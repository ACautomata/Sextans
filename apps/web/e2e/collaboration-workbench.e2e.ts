import { expect, test, type Page } from "@playwright/test";

const MOCK_API_PORT = process.env.MOCK_API_PORT ?? "8010";
const MOCK_BASE = `http://127.0.0.1:${MOCK_API_PORT}`;

async function reset(request: import("@playwright/test").APIRequestContext) {
  await request.post(`${MOCK_BASE}/__reset`);
}

async function login(page: Page, username = "lin") {
  await page.goto("/");
  await page.getByLabel("账号").fill(username);
  await page.getByLabel("密码").fill("secret");
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page.getByRole("complementary", { name: "会话脉络" })).toBeVisible();
}

async function send(page: Page, text: string) {
  await page.getByLabel("研发目标").fill(text);
  await page.getByRole("button", { name: "发送" }).click();
}

async function scanAccessibility(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const issues: string[] = [];
    const accessibleName = (element: Element): string => {
      const aria = element.getAttribute("aria-label")?.trim();
      if (aria) return aria;
      const labelledBy = element.getAttribute("aria-labelledby");
      if (labelledBy) {
        const text = labelledBy
          .split(/\s+/)
          .map((id) => document.getElementById(id)?.textContent?.trim() ?? "")
          .join(" ")
          .trim();
        if (text) return text;
      }
      if (element instanceof HTMLInputElement || element instanceof HTMLTextAreaElement ||
          element instanceof HTMLSelectElement) {
        if (element.id) {
          const label = document.querySelector(`label[for="${CSS.escape(element.id)}"]`);
          if (label?.textContent?.trim()) return label.textContent.trim();
        }
        const wrapping = element.closest("label");
        if (wrapping?.textContent?.trim()) return wrapping.textContent.trim();
        if (element instanceof HTMLInputElement && element.type === "submit") {
          return element.value.trim();
        }
        return element.getAttribute("placeholder")?.trim() ?? "";
      }
      return element.textContent?.replace(/\s+/g, " ").trim() ?? "";
    };
    for (const button of Array.from(document.querySelectorAll("button, [role='button']"))) {
      if (!accessibleName(button)) issues.push(`unnamed button: ${button.outerHTML.slice(0, 80)}`);
    }
    for (const control of Array.from(
      document.querySelectorAll("input, textarea, select"),
    )) {
      if (control instanceof HTMLInputElement && control.type === "hidden") continue;
      if (!accessibleName(control)) issues.push(`unlabeled control: ${control.outerHTML.slice(0, 80)}`);
    }
    const ids = Array.from(document.querySelectorAll("[id]")).map((item) => item.id);
    const duplicates = ids.filter((id, index) => ids.indexOf(id) !== index);
    for (const id of new Set(duplicates)) issues.push(`duplicate id: ${id}`);
    if (!document.querySelector("main")) issues.push("missing main landmark");
    if (!document.querySelector("header")) issues.push("missing header landmark");
    if (document.querySelectorAll("h1").length !== 1) issues.push("expected exactly one h1");
    const headingLevels = Array.from(document.querySelectorAll("h1,h2,h3,h4,h5,h6")).map(
      (item) => Number(item.tagName.slice(1)),
    );
    for (let i = 1; i < headingLevels.length; i += 1) {
      if (headingLevels[i] - headingLevels[i - 1] > 1) {
        issues.push(`heading level skipped: h${headingLevels[i - 1]} -> h${headingLevels[i]}`);
      }
    }
    for (const image of Array.from(document.querySelectorAll("img"))) {
      if (!image.hasAttribute("alt")) issues.push("image missing alt");
    }
    return issues;
  });
}

async function contrastIssues(page: Page, selectors: string[]): Promise<string[]> {
  return page.evaluate((targets) => {
    const parse = (value: string): number[] | null => {
      const match = value.match(/rgba?\(([^)]+)\)/);
      if (!match) return null;
      const parts = match[1].split(",").map((part) => Number.parseFloat(part.trim()));
      if (parts.length >= 4 && parts[3] === 0) return null;
      return parts.slice(0, 3);
    };
    const luminance = (rgb: number[]): number => {
      const channel = (value: number) => {
        const normalized = value / 255;
        return normalized <= 0.03928
          ? normalized / 12.92
          : ((normalized + 0.055) / 1.055) ** 2.4;
      };
      return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
    };
    const background = (element: Element | null): number[] | null => {
      let current = element;
      while (current) {
        const bg = parse(getComputedStyle(current).backgroundColor);
        if (bg) return bg;
        current = current.parentElement;
      }
      return [255, 255, 255];
    };
    const issues: string[] = [];
    for (const selector of targets) {
      const element = document.querySelector(selector);
      if (!element) continue;
      const style = getComputedStyle(element);
      const fg = parse(style.color);
      const bg = background(element);
      if (!fg || !bg) continue;
      const light = Math.max(luminance(fg), luminance(bg));
      const dark = Math.min(luminance(fg), luminance(bg));
      const ratio = (light + 0.05) / (dark + 0.05);
      if (ratio < 4.5) issues.push(`${selector} contrast ${ratio.toFixed(2)}`);
    }
    return issues;
  }, selectors);
}

test.describe("统一研发工作台 #125", () => {
  test.beforeEach(async ({ request }) => {
    await reset(request);
  });

  test("创建研发任务、异步团队、热点笔记、SQL 索引、调整冲突与刷新恢复", async ({ page }) => {
    await login(page);
    await page.getByRole("button", { name: "新建研发任务" }).click();
    await expect(page.getByRole("heading", { name: "新会话" })).toBeVisible();
    await expect(page.getByLabel("研发目标")).toBeEnabled();
    await send(page, "修订当前研发目标");
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toBeVisible();

    // Return to the seeded task for the collaborative long flow.
    const lineage = page.getByRole("complementary", { name: "会话脉络" });
    await lineage.getByRole("button", { name: /高镍三元电解液添加剂筛查/ }).first().click();
    await expect(page.getByRole("heading", { name: "高镍三元电解液添加剂筛查" })).toBeVisible();
    await send(page, "执行团队异步调查");

    await expect(page.getByText("已分派独立调查并同步团队看板。")).toBeVisible();
    await expect(page.getByText("协作者正在核对独立依据…")).toBeVisible();
    await expect(page.getByText("团队已返回独立结论，已更新热点笔记与语义索引。")).toBeVisible();
    await expect(page.locator(".activity-card", { hasText: "协作者回复" })).toContainText(
      "协作者结论：含硫添加剂 A 的成膜稳定性更高。",
    );
    await expect(page.locator(".msg-assistant", { hasText: "协作者结论" })).toHaveCount(0);
    await expect(page.locator(".msg-user", { hasText: "协作者结论" })).toHaveCount(0);
    await expect(page.getByText("查看原始依据").first()).toBeVisible();

    const team = page.getByRole("region", { name: "协作者团队" });
    await expect(team.getByText("调查员甲").first()).toBeVisible();
    await expect(team.getByText("核对成膜添加剂独立证据").first()).toBeVisible();
    await expect(team.getByText("已完成").first()).toBeVisible();
    await expect(team.getByText("创建者：主助手").first()).toBeVisible();
    await expect(team.getByText("负责：teammate:tm1").first()).toBeVisible();
    await expect(team.getByText(/teammate:tm1 发给 主助手：独立结论已写入共享任务/)).toBeVisible();

    await expect(page.getByRole("region", { name: "热点笔记" }).getByText("版本 2")).toBeVisible();
    await expect(
      page.getByRole("region", { name: "热点笔记" }).getByRole("link", { name: "原始事实 #1" }),
    ).toHaveAttribute("href", "/api/sessions/s1/raw-records/r1");
    const memory = page.getByRole("region", { name: "语义记忆索引" });
    await expect(memory.getByText("版本 1")).toBeVisible();
    await expect(memory.getByRole("link", { name: "原始事实 #1" })).toHaveAttribute(
      "href",
      "/api/sessions/s1/raw-records/r1",
    );

    // Human can request an adjustment with the observed version, but a conflict keeps the draft.
    await team.getByLabel("调整目标").selectOption("team-task-1");
    await team.getByLabel("请求主助手调整任务").fill("请补充配方相容性约束");
    await team.getByRole("button", { name: "请求调整" }).click();
    await expect(team.getByLabel("请求主助手调整任务")).toHaveValue("");
    await team.getByLabel("调整目标").selectOption("team-task-1");
    await team.getByLabel("请求主助手调整任务").fill("触发版本冲突：重新分配任务");
    await team.getByRole("button", { name: "请求调整" }).click();
    await expect(team.getByText(/任务版本已变化/)).toBeVisible();
    await expect(team.getByLabel("请求主助手调整任务")).toHaveValue(
      "触发版本冲突：重新分配任务",
    );
    await expect(team.getByRole("button", { name: /领取|推进|认领/ })).toHaveCount(0);

    await page.reload();
    await expect(page.getByText("团队已返回独立结论，已更新热点笔记与语义索引。")).toBeVisible();
    await expect(page.getByRole("region", { name: "热点笔记" }).getByText("版本 2")).toBeVisible();
    await expect(page.getByRole("region", { name: "语义记忆索引" }).getByText("版本 1")).toBeVisible();
    const archive = page.getByRole("region", { name: "原始档案状态" });
    await expect(archive.getByText("原始档案完整（3 条）")).toBeVisible();
    await archive.getByText("原始事实记录（3 条）").click();
    await expect(archive.getByText(/domain\.validation\.completed/)).toBeVisible();
    await expect(page.locator(".activity-card", { hasText: "团队任务更新" }).first()).toBeVisible();
  });

  test("事件流与会话探测均返回 503 后自动恢复断线期间的消息，保留草稿", async ({ page, request }) => {
    let streamFailed = false;
    let probeFailed = false;
    await page.route("**/api/sessions/s1/events*", async (route) => {
      if (streamFailed) return route.continue();
      streamFailed = true;
      await route.fulfill({ status: 503, body: "unavailable" });
    });
    await page.route("**/api/sessions/s1", async (route) => {
      if (!streamFailed || probeFailed) return route.continue();
      probeFailed = true;
      const sent = await request.post(`${MOCK_BASE}/api/sessions/s1/messages`, {
        data: { content: "断线时修订研发目标" },
      });
      expect(sent.status()).toBe(202);
      await route.fulfill({ status: 503, json: { message: "unavailable" } });
    });
    await login(page);
    const draft = page.getByLabel("研发目标");
    await draft.fill("尚未发送的补充说明");
    await expect(page.getByText("断线时修订研发目标", { exact: true })).toHaveCount(1);
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toHaveCount(1);
    await expect(draft).toHaveValue("尚未发送的补充说明");
    await expect(draft).toBeEnabled();
  });

  test("恢复确认卡时携带服务端版本，冲突后保留仍需处理的确认", async ({ page }) => {
    await login(page);
    await send(page, "团队确认批量检索");
    const card = page.locator(".confirm-card");
    await expect(card).toBeVisible();
    await page.reload();
    await expect(card).toBeVisible();
    const resume = "**/api/sessions/*/interrupts/*/resume";
    await page.route(resume, (route) => route.fulfill({
      status: 409,
      json: { code: "CONFLICT", message: "stale version" },
    }), { times: 1 });
    const first = page.waitForRequest(resume);
    const recovery = page.waitForResponse("**/api/sessions/*/confirmations");
    await card.getByRole("button", { name: "确认" }).click();
    await recovery;
    expect((await first).postDataJSON()).toMatchObject({ action: "confirm", expected_version: 2 });
    await expect(page.getByLabel("研发目标")).toBeDisabled();
    await card.getByRole("button", { name: "拒绝" }).click();
    await expect(page.getByText("已按您的拒绝停止协作者检索，未执行批量查询。")).toBeVisible();
    await expect(card).toHaveCount(0);
    await expect(page.getByLabel("研发目标")).toBeEnabled();
  });

  test("容量不足只提示一次，保留待发内容", async ({ page }) => {
    await login(page);
    await page.route("**/api/sessions/*/messages", (route) => {
      if (route.request().method() !== "POST") return route.continue();
      return route.fulfill({
        status: 429,
        headers: { "Retry-After": "18" },
        json: { code: "RUNTIME_CAPACITY_EXCEEDED", message: "too many concurrent runs" },
      });
    });
    await send(page, "等待空闲容量");
    await expect(page.getByText(/系统繁忙.*18 秒/)).toHaveCount(1);
    await expect(page.getByText(/操作过于频繁/)).toHaveCount(0);
    await expect(page.getByLabel("研发目标")).toHaveValue("等待空闲容量");
  });

  test("团队人工确认可跨刷新恢复，并在多标签页间同步解除", async ({ context, page }) => {
    await login(page);
    await send(page, "团队确认批量检索");
    await expect(page.locator(".confirm-card").getByText("需要您确认")).toBeVisible();
    await expect(page.locator(".confirm-card").getByText(/来自协作者 teammate:tm1/)).toBeVisible();
    await expect(page.getByPlaceholder("等待您确认后继续…")).toBeDisabled();

    await page.reload();
    const restoredCard = page.locator(".confirm-card");
    await expect(restoredCard).toBeVisible();
    await expect(restoredCard.getByText(/来自协作者 teammate:tm1/)).toBeVisible();
    await expect(page.getByPlaceholder("等待您确认后继续…")).toBeDisabled();

    const second = await context.newPage();
    await second.goto("/");
    await expect(second.locator(".confirm-card")).toBeVisible();
    await expect(second.getByPlaceholder("等待您确认后继续…")).toBeDisabled();

    await restoredCard.getByRole("button", { name: "确认" }).click();
    await expect(page.getByText("协作者批量检索已按您的确认完成，结论已汇总。")).toBeVisible();
    await expect(second.getByText("协作者批量检索已按您的确认完成，结论已汇总。")).toBeVisible();
    await expect(second.locator(".confirm-card")).toHaveCount(0);
    await expect(second.getByLabel("研发目标")).toBeEnabled();
    await second.close();
  });

  test("取消等待中的异步操作与取消协作者均不伪造完成", async ({ page }) => {
    await login(page);
    await send(page, "执行异步物性核验");
    await expect(page.getByText("等待异步操作完成；您可以输入，结果到达后会自动恢复。")).toHaveCount(0);
    await expect(page.getByText("等待异步操作完成，可继续输入。")).toBeVisible();
    await expect(page.getByText(/等待操作：#operation-/).first()).toBeVisible();
    await page.getByRole("button", { name: "取消等待" }).click();
    await expect(page.getByText("已取消等待", { exact: true })).toBeVisible();
    await expect(page.getByText("等待异步操作完成，可继续输入。")).toHaveCount(0);
    await expect(page.getByLabel("研发目标")).toBeEnabled();
    await page.waitForTimeout(1100);
    await expect(page.getByText("确定性异步核验已完成，计算结果为 42。")).toHaveCount(0);

    await send(page, "团队取消调查");
    const team = page.getByRole("region", { name: "协作者团队" });
    await expect(team.getByText("耗时调查（可取消）").first()).toBeVisible();
    await expect(team.getByText("可取消的团队调查").first()).toBeVisible();
    await team.getByRole("button", { name: "取消协作者" }).click();
    await expect(team.getByText("已取消").first()).toBeVisible();
    await expect(page.locator(".activity-card", { hasText: "协作者运行已取消" })).toBeVisible();
    await expect(page.getByText("已取消协作者，团队任务已停止。")).toBeVisible({ timeout: 6000 });
    await expect(page.getByText("协作者长任务已完成。")).toHaveCount(0);
  });

  test("角色权限在 UI 与 API 层同时生效，管理员可创建自己的任务", async ({ page }) => {
    await login(page, "viewer");
    await expect(
      page.getByPlaceholder("查看者只读，可浏览任务、证据与团队动态"),
    ).toBeDisabled();
    await expect(page.getByRole("button", { name: "新建研发任务" })).toHaveCount(0);
    await expect(page.getByText("查看者", { exact: true })).toBeVisible();
    await expect(page.getByRole("banner").getByText("只读", { exact: true })).toBeVisible();
    const viewerForbidden = await page.evaluate(async () => {
      const result = await fetch("/api/sessions/s1/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: "越权写入" }),
      });
      const created = await fetch("/api/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      return { message: result.status, create: created.status };
    });
    expect(viewerForbidden).toEqual({ message: 403, create: 403 });

    await page.getByRole("button", { name: "退出登录" }).click();
    await page.getByLabel("账号").fill("admin");
    await page.getByLabel("密码").fill("secret");
    await page.getByRole("button", { name: "登录" }).click();
    await expect(page.getByPlaceholder("仅任务所有者可操作，管理员只读查看")).toBeDisabled();
    await expect(page.getByText("管理员", { exact: true })).toBeVisible();
    const adminForbidden = await page.evaluate(async () => {
      const result = await fetch("/api/sessions/s1/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: "管理员越权" }),
      });
      return result.status;
    });
    expect(adminForbidden).toBe(403);

    await page.getByRole("button", { name: "新建研发任务" }).click();
    await expect(page.getByRole("heading", { name: "新会话" })).toBeVisible();
    await expect(page.getByLabel("研发目标")).toBeEnabled();
    await send(page, "修订当前研发计划");
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toBeVisible();
  });

  test("左侧区分研发任务与历史阶段会话，历史会话只读浏览", async ({ page }) => {
    await login(page);
    const lineage = page.getByRole("complementary", { name: "会话脉络" });
    const research = lineage.getByRole("region", { name: "研发任务与会话" });
    const historical = lineage.getByRole("region", { name: "历史阶段会话（只读）" });
    await expect(research.getByText("高镍三元电解液添加剂筛查")).toBeVisible();
    await expect(historical.getByText("历史高镍三元电解液添加剂筛查：配方筛查")).toBeVisible();
    await historical
      .getByRole("button", { name: /历史高镍三元电解液添加剂筛查：配方筛查/ })
      .click();
    await expect(
      page.getByRole("heading", { name: "历史高镍三元电解液添加剂筛查：配方筛查" }),
    ).toBeVisible();
    await expect(page.getByText("来自「历史高镍三元电解液添加剂筛查」的交接文档")).toBeVisible();
    await expect(page.getByText("已根据交接文档开始配方筛查。")).toBeVisible();
    await expect(page.getByText("来自上级会话，只读").first()).toBeVisible();
    await expect(
      page.getByPlaceholder("历史阶段会话只读，可浏览消息、脉络、交接与产物"),
    ).toBeDisabled();
    await expect(page.getByRole("button", { name: /交接/ })).toHaveCount(0);
    await expect(page.getByRole("banner").getByText("只读", { exact: true })).toBeVisible();
  });

  test("工作台无障碍语义、键盘操作、对比度与三栏视觉布局", async ({ page }) => {
    await login(page);
    await expect(page.getByRole("heading", { name: "高镍三元电解液添加剂筛查" })).toBeVisible();
    expect(await scanAccessibility(page)).toEqual([]);

    const landmarks = await page.evaluate(() => ({
      main: document.querySelectorAll("main").length,
      lineage: document.querySelectorAll("aside[aria-label='会话脉络']").length,
      context: document.querySelectorAll("aside[aria-label='上下文面板']").length,
      columns: getComputedStyle(document.querySelector(".workbench-body")!).gridTemplateColumns,
      overflow: document.documentElement.scrollWidth - window.innerWidth,
    }));
    expect(landmarks.main).toBe(1);
    expect(landmarks.lineage).toBe(1);
    expect(landmarks.context).toBe(1);
    expect(landmarks.columns.split(" ")).toHaveLength(3);
    expect(landmarks.overflow).toBeLessThanOrEqual(1);

    expect(
      await contrastIssues(page, [
        ".topbar-title",
        ".stage-badge",
        ".lineage-title",
        ".ctx-label",
        ".composer-hint",
      ]),
    ).toEqual([]);

    // Keyboard-only submission works and keeps status announcements available.
    await page.getByLabel("研发目标").focus();
    await page.keyboard.type("键盘提交修订计划");
    await page.keyboard.press("Enter");
    await expect(page.getByText("键盘提交修订计划")).toBeVisible();
    await expect(page.getByText("已根据新增约束修订同一研发任务的计划。")).toBeVisible();

    await send(page, "执行团队异步调查");
    await expect(page.getByText("团队已返回独立结论，已更新热点笔记与语义索引。")).toBeVisible();
    expect(await scanAccessibility(page)).toEqual([]);
    await expect(page.locator("[role='status']").first()).toBeAttached();
    const rawDetails = page.locator(".activity-evidence").first();
    await expect(rawDetails).toBeVisible();
    await rawDetails.locator("summary").click();
    await expect(page.locator(".activity-evidence pre").first()).toBeVisible();
  });
});
