import { expect, test, type Page } from "@playwright/test";

const FINAL_REPLY = "issue-124 离线部署、多协作者 board、协作记忆与原始档案验收数据已写入。";
const LEGACY_TITLE = "历史阶段会话：分子筛查（只读示例）";
const TRIGGER = "执行真实多服务团队研发流程";

function uniqueTitle(prefix: string): string {
  return `${prefix} ${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
}

async function login(page: Page, username: string, password: string): Promise<void> {
  await page.goto("/");
  await page.getByLabel("账号").fill(username);
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page.getByRole("complementary", { name: "会话脉络" })).toBeVisible();
  await expect(page.locator(".lineage-node").first()).toBeVisible();
}

async function logout(page: Page): Promise<void> {
  await page.getByRole("button", { name: "退出登录" }).click();
  await expect(page.getByLabel("账号")).toBeVisible();
}

async function createTask(page: Page, title: string): Promise<string> {
  const session = await page.evaluate(async (taskTitle) => {
    const csrf = decodeURIComponent(
      document.cookie.split("; ").find((item) => item.startsWith("csrftoken="))?.split("=")[1] ?? "",
    );
    const response = await fetch("/api/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify({ title: taskTitle }),
    });
    if (!response.ok) throw new Error(`create task failed: ${response.status}`);
    const data = (await response.json()) as { session: { id: string } };
    return data.session;
  }, title);
  return session.id;
}

async function selectTask(page: Page, title: string): Promise<void> {
  const lineage = page.getByRole("complementary", { name: "会话脉络" });
  await lineage.getByRole("button").filter({ hasText: title }).first().click();
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
}

async function openTitledTask(page: Page, title: string): Promise<string> {
  const id = await createTask(page, title);
  await page.reload();
  await expect(page.getByRole("complementary", { name: "会话脉络" })).toBeVisible();
  await selectTask(page, title);
  return id;
}

async function sendMessage(page: Page, text: string): Promise<void> {
  await page.getByLabel("研发目标").fill(text);
  const accepted = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      /\/api\/sessions\/[^/]+\/messages$/.test(new URL(response.url()).pathname) &&
      response.status() === 202,
  );
  await page.getByRole("button", { name: "发送" }).click();
  await accepted;
}

async function waitForWaiting(page: Page): Promise<void> {
  await expect(
    page.getByText("等待异步操作完成；您可以继续输入，结果到达后会自动恢复。"),
  ).toBeVisible({ timeout: 50_000 });
}

async function fetchSession(page: Page, sessionId: string): Promise<Record<string, unknown>> {
  return page.evaluate(async (id) => {
    const response = await fetch(`/api/sessions/${id}`);
    if (!response.ok) throw new Error(`get session failed: ${response.status}`);
    const data = (await response.json()) as { session: Record<string, unknown> };
    return data.session;
  }, sessionId);
}

async function waitForQuiescentSession(
  page: Page,
  sessionId: string,
  timeoutMs = 40_000,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  let idleSince: number | null = null;
  while (Date.now() < deadline) {
    const session = await fetchSession(page, sessionId);
    if (session.run_state === "idle" && !session.active_run_id) {
      idleSince ??= Date.now();
      if (Date.now() - idleSince >= 2_000) return;
    } else {
      idleSince = null;
    }
    await page.waitForTimeout(300);
  }
  throw new Error("session did not settle to a stable idle state");
}

async function fetchRawArchive(page: Page, sessionId: string): Promise<{
  records: Array<Record<string, unknown>>;
  status: Record<string, unknown>;
}> {
  return page.evaluate(async (id) => {
    const response = await fetch(`/api/sessions/${id}/raw-records`);
    if (!response.ok) throw new Error(`get raw archive failed: ${response.status}`);
    return (await response.json()) as {
      records: Array<Record<string, unknown>>;
      status: Record<string, unknown>;
    };
  }, sessionId);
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
    for (let index = 1; index < headingLevels.length; index += 1) {
      if (headingLevels[index] - headingLevels[index - 1] > 1) {
        issues.push(`heading level skipped: h${headingLevels[index - 1]} -> h${headingLevels[index]}`);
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
      const foreground = parse(style.color);
      const bg = background(element);
      if (!foreground || !bg) continue;
      const light = Math.max(luminance(foreground), luminance(bg));
      const dark = Math.min(luminance(foreground), luminance(bg));
      const ratio = (light + 0.05) / (dark + 0.05);
      if (ratio < 4.5) issues.push(`${selector} contrast ${ratio.toFixed(2)}`);
    }
    return issues;
  }, selectors);
}

test.describe.configure({ mode: "serial" });

test.describe("统一研发工作台 #125 真实多服务 API", () => {
  test("研发任务、异步团队、热点与 SQL 记忆、原始事实、调整与刷新恢复", async ({ page }) => {
    await login(page, "demo", "demo1234");
    const createdResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === "/api/sessions",
    );
    await page.getByRole("button", { name: "新建研发任务" }).click();
    const response = await createdResponse;
    expect(response.status()).toBe(201);
    const created = (await response.json()) as { session: { id: string } };
    const sessionId = created.session.id;
    await expect(page.getByRole("heading", { name: "新会话" })).toBeVisible();
    await expect(page.getByLabel("研发目标")).toBeEnabled();

    await sendMessage(page, TRIGGER);
    await expect(page.locator(".msg-assistant", { hasText: FINAL_REPLY })).toBeVisible({ timeout: 70_000 });
    await waitForQuiescentSession(page, sessionId);

    const timeline = page.getByRole("region", { name: "统一事件流" });
    await expect(timeline).toBeVisible();
    const teamActivity = timeline.locator(".activity-card", { hasText: "团队任务更新" }).first();
    await expect(teamActivity).toContainText("离线恢复 board 任务 1");
    const teammateReply = timeline
      .locator(".activity-card", { hasText: "协作者 board 任务已完成" })
      .first();
    await expect(teammateReply).toContainText("协作者 board 任务已完成，原始档案与消息引用保持不变。");
    await expect(teammateReply.locator(".activity-actor")).toContainText("协作者 teammate:");
    await expect(page.locator(".msg-assistant", { hasText: "协作者 board 任务已完成" })).toHaveCount(0);
    await expect(page.locator(".msg-user", { hasText: "协作者 board 任务已完成" })).toHaveCount(0);
    await expect(timeline.locator(".activity-card", { hasText: "热点笔记已更新" }).first())
      .toContainText("版本 1 · 主助手摘要");
    await expect(timeline.locator(".activity-card", { hasText: "语义记忆索引已创建" }).first())
      .toBeVisible();
    await expect(timeline.locator(".activity-card", { hasText: "等待后台操作" }).first()).toBeVisible();
    await expect(timeline.locator(".activity-card", { hasText: "后台操作完成" }).first()).toBeVisible();
    const rawDetails = timeline.locator(".activity-evidence").first();
    await expect(rawDetails).toBeVisible();
    await rawDetails.locator("summary").click();
    await expect(timeline.locator(".activity-evidence pre").first()).toBeVisible();

    const team = page.getByRole("region", { name: "协作者团队" });
    await expect(team.getByText("delivery-recovery-one").first()).toBeVisible();
    await expect(team.getByText("delivery-recovery-two").first()).toBeVisible();
    await expect(team.getByText("离线恢复 board 任务 1").first()).toBeVisible();
    await expect(team.getByText("离线恢复 board 任务 2").first()).toBeVisible();
    await expect(team.getByText("已完成").first()).toBeVisible();
    await expect(team.getByText("completed · v3").first()).toBeVisible();
    await expect(team.getByText("创建者：主助手").first()).toBeVisible();
    await expect(team.getByText(/负责：teammate:/).first()).toBeVisible();
    await expect(team.getByText(/请在恢复后继续处理 board 任务 1/).first()).toBeVisible();
    await expect(team.getByText(/看板由团队协作者维护，人类只读观察/)).toBeVisible();
    await expect(team.getByRole("button", { name: /领取|推进|认领/ })).toHaveCount(0);

    const hotNote = page.getByRole("region", { name: "热点笔记" });
    await expect(hotNote.getByText("版本 1")).toBeVisible();
    await expect(hotNote.getByText("主助手摘要，不是原始事实")).toBeVisible();
    await expect(hotNote.getByText(/当前目标：验证离线部署、协作记忆与完整原始档案恢复/)).toBeVisible();
    await expect(hotNote.getByText(/热点：raw SHA256；协作任务；语义索引/)).toBeVisible();
    await expect(hotNote.getByText(/主助手摘要 · 仅笔记 · 内容哈希/)).toBeVisible();
    await expect(hotNote.getByText("尚未引用原始事实")).toBeVisible();

    const memory = page.getByRole("region", { name: "语义记忆索引" });
    await expect(memory.getByText("SQL 索引 · 版本 1")).toBeVisible();
    await expect(memory.getByText("恢复后必须能从语义索引逐字读回完整用户原始事实")).toBeVisible();
    await expect(memory.getByText("离线部署、备份恢复和继续消费的公开验收请求")).toBeVisible();
    await expect(memory.getByText(/主助手摘要 · issue-124 \/ offline-recovery/)).toBeVisible();
    const rawLink = memory.getByRole("link", { name: /原始事实 #\d+/ }).first();
    const rawHref = await rawLink.getAttribute("href");
    expect(rawHref).toMatch(new RegExp(`^/api/sessions/${sessionId}/raw-records/[0-9a-f-]+$`));
    const rawDetail = await page.evaluate(async (href) => {
      const result = await fetch(href!);
      return { status: result.status, body: await result.text() };
    }, rawHref);
    expect(rawDetail.status).toBe(200);
    expect(rawDetail.body).toContain(TRIGGER);

    const board = await page.evaluate(async (id) => {
      const result = await fetch(`/api/sessions/${id}/team-board`);
      return (await result.json()) as { tasks: Array<{ id: string; version: number }> };
    }, sessionId);
    expect(board.tasks.length).toBeGreaterThanOrEqual(2);
    const firstTask = board.tasks[0];
    const stale = await page.evaluate(async ({ id, task }) => {
      const csrf = decodeURIComponent(
        document.cookie.split("; ").find((item) => item.startsWith("csrftoken="))?.split("=")[1] ?? "",
      );
      const result = await fetch(`/api/sessions/${id}/team-adjustments`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({
          content: "使用旧版本请求调整",
          task_id: task.id,
          expected_task_version: 1,
          idempotency_key: `stale-${Date.now()}`,
        }),
      });
      return { status: result.status, body: (await result.json()) as { code?: string } };
    }, { id: sessionId, task: firstTask });
    expect(firstTask.version).toBeGreaterThan(1);
    expect(stale.status).toBe(409);
    expect(stale.body.code).toBe("CONFLICT");

    await page.reload();
    await expect(page.getByRole("complementary", { name: "会话脉络" })).toBeVisible();
    if (!(await page.getByRole("heading", { name: "新会话" }).isVisible().catch(() => false))) {
      await selectTask(page, "新会话");
    }
    await expect(page.locator(".msg-assistant", { hasText: FINAL_REPLY })).toBeVisible();
    const order = await page.evaluate(({ trigger, finalText }) => {
      const user = Array.from(document.querySelectorAll(".msg-user")).find((node) =>
        node.textContent?.includes(trigger));
      const assistant = Array.from(document.querySelectorAll(".msg-assistant")).find((node) =>
        node.textContent?.includes(finalText));
      return user && assistant
        ? Boolean(user.compareDocumentPosition(assistant) & Node.DOCUMENT_POSITION_FOLLOWING)
        : null;
    }, { trigger: TRIGGER, finalText: FINAL_REPLY });
    expect(order).toBe(true);
    await expect(page.getByRole("region", { name: "热点笔记" }).getByText("版本 1")).toBeVisible();
    await expect(page.getByRole("region", { name: "语义记忆索引" }).getByText("SQL 索引 · 版本 1"))
      .toBeVisible();
    const restoredTeam = page.getByRole("region", { name: "协作者团队" });
    await expect(restoredTeam.getByText("离线恢复 board 任务 1").first()).toBeVisible();
    await expect(restoredTeam.getByText("completed · v3").first()).toBeVisible();
    await expect(page.getByRole("region", { name: "统一事件流" })
      .locator(".activity-card", { hasText: "团队任务更新" }).first()).toBeVisible();

    const archiveData = await fetchRawArchive(page, sessionId);
    expect(archiveData.status.archive).toBe("complete");
    expect(archiveData.status.pending_count).toBe(0);
    expect(archiveData.status.object_incomplete).toBe(false);
    expect(archiveData.status.historical_limited).toBe(false);
    const anomalies = await page.evaluate(async (id) => {
      const result = await fetch(`/api/sessions/${id}/raw-records/reconciliation`);
      return (await result.json()) as { anomalies: unknown[] };
    }, sessionId);
    expect(anomalies.anomalies).toEqual([]);
    const archive = page.getByRole("region", { name: "原始档案状态" });
    await expect(archive.getByText(new RegExp(`原始档案完整 · ${archiveData.records.length} 条`)))
      .toBeVisible();
    await expect(archive.getByText("Prompt 未裁剪")).toBeVisible();
    const recordsSummary = archive.getByText(`原始事实记录（${archiveData.records.length} 条）`);
    await recordsSummary.click();
    await expect(archive.getByText(/user\.input/).first()).toBeVisible();
    await expect(archive.getByText(/run\.completed/).first()).toBeVisible();

    await restoredTeam.getByLabel("调整目标").selectOption(firstTask.id);
    await restoredTeam.getByLabel("请求主助手调整任务").fill("请补充配方相容性约束");
    await restoredTeam.getByRole("button", { name: "请求调整" }).click();
    await expect(restoredTeam.getByLabel("请求主助手调整任务")).toHaveValue("");
  });

  test("真实后端人工确认可跨刷新与多标签页恢复，确认后完成全流程", async ({ context, page }) => {
    await login(page, "demo", "demo1234");
    const title = uniqueTitle("真实 E2E 人工确认");
    const sessionId = await openTitledTask(page, title);
    await page.getByRole("button", { name: "自动模式" }).click();
    await expect(page.getByRole("button", { name: "手动模式" })).toBeVisible();
    await sendMessage(page, "执行人工确认验收");

    const card = page.locator(".confirm-card");
    await expect(card).toBeVisible({ timeout: 30_000 });
    await expect(card.getByText("自动审核 · 需您确认")).toBeVisible();
    await expect(card.getByText("当前会话为手动模式，每次查询前需您确认")).toBeVisible();
    await expect(card.locator(".confirm-tool")).toHaveText("化合物库检索");
    await expect(page.getByPlaceholder("等待您确认后继续…")).toBeDisabled();

    await page.reload();
    await expect(page.getByRole("complementary", { name: "会话脉络" })).toBeVisible();
    if (!(await page.getByRole("heading", { name: title }).isVisible().catch(() => false))) {
      await selectTask(page, title);
    }
    const restoredCard = page.locator(".confirm-card");
    await expect(restoredCard).toBeVisible();
    await expect(restoredCard.getByText("当前会话为手动模式，每次查询前需您确认")).toBeVisible();

    const second = await context.newPage();
    await second.goto("/");
    await expect(second.getByRole("heading", { name: title })).toBeVisible();
    await expect(second.locator(".confirm-card")).toBeVisible();
    await expect(second.getByPlaceholder("等待您确认后继续…")).toBeDisabled();

    await restoredCard.getByRole("button", { name: "确认" }).click();
    await expect(page.locator(".confirm-card .confirm-tool").first()).not.toHaveText("化合物库检索");
    await expect(page.locator(".confirm-card")).toBeVisible();
    await expect(second.locator(".confirm-card").getByText("当前会话为手动模式，每次查询前需您确认"))
      .toBeVisible();
    await expect(second.locator(".confirm-card .confirm-tool").first())
      .toHaveText(await page.locator(".confirm-card .confirm-tool").first().innerText());

    const confirmed = await confirmRemaining(page, sessionId, FINAL_REPLY);
    expect(confirmed).toBe(13);
    await expect(page.locator(".msg-assistant", { hasText: FINAL_REPLY })).toBeVisible({ timeout: 40_000 });
    await expect(second.locator(".msg-assistant", { hasText: FINAL_REPLY })).toBeVisible({ timeout: 40_000 });
    await waitForQuiescentSession(page, sessionId);
    await expect(page.locator(".confirm-card")).toHaveCount(0);
    await expect(second.locator(".confirm-card")).toHaveCount(0);
    await expect(page.getByLabel("研发目标")).toBeEnabled();
    await expect(second.getByLabel("研发目标")).toBeEnabled();
    const pending = await page.evaluate(async (id) => {
      const result = await fetch(`/api/sessions/${id}/confirmations`);
      return (await result.json()) as { confirmations: unknown[] };
    }, sessionId);
    expect(pending.confirmations).toEqual([]);
    const session = await fetchSession(page, sessionId);
    expect(session.run_state).toBe("idle");
    await second.close();
  });

  test("真实后端取消等待不伪造完成，保留输入草稿", async ({ page }) => {
    await login(page, "demo", "demo1234");
    const title = uniqueTitle("真实 E2E 取消等待");
    const sessionId = await openTitledTask(page, title);
    await sendMessage(page, TRIGGER);
    await waitForWaiting(page);
    await expect(page.getByRole("button", { name: "取消等待", exact: true })).toBeVisible();
    await expect(page.getByText(/等待操作：#demo-/).first()).toBeVisible();

    const draft = "取消等待后仍保留的研发补充要求";
    await page.getByLabel("研发目标").fill(draft);
    await page.getByRole("button", { name: "取消等待", exact: true }).click();
    await expect(page.getByText("已取消等待", { exact: true })).toBeVisible();
    await expect(
      page.getByText("等待异步操作完成；您可以继续输入，结果到达后会自动恢复。"),
    ).toHaveCount(0);
    await expect(page.getByLabel("研发目标")).toHaveValue(draft);
    await expect(page.getByLabel("研发目标")).toBeEnabled();
    await expect(page.locator(".msg-assistant", { hasText: FINAL_REPLY })).toHaveCount(0);
    await page.waitForTimeout(9_000);
    await expect(page.locator(".msg-assistant", { hasText: FINAL_REPLY })).toHaveCount(0);
    const session = await fetchSession(page, sessionId);
    expect(session.run_state).toBe("cancelled");
  });

  test("真实后端断线后刷新恢复，多标签页重放不重复也不旧写新", async ({ context, page }) => {
    await login(page, "demo", "demo1234");
    const title = uniqueTitle("真实 E2E 断线恢复");
    const sessionId = await openTitledTask(page, title);
    await sendMessage(page, TRIGGER);
    await waitForWaiting(page);

    await context.setOffline(true);
    await expect(page.getByText(/连接已中断/).first()).toBeVisible({ timeout: 10_000 });
    await page.waitForTimeout(9_000);
    await context.setOffline(false);
    await page.reload();
    await expect(page.getByRole("complementary", { name: "会话脉络" })).toBeVisible();
    if (!(await page.getByRole("heading", { name: title }).isVisible().catch(() => false))) {
      await selectTask(page, title);
    }
    await expect(page.locator(".msg-assistant", { hasText: FINAL_REPLY })).toBeVisible({ timeout: 40_000 });
    await waitForQuiescentSession(page, sessionId);
    await expect(
      page.getByText("等待异步操作完成；您可以继续输入，结果到达后会自动恢复。"),
    ).toHaveCount(0);
    await expect(page.locator(".msg-user", { hasText: TRIGGER })).toHaveCount(1);
    await expect(page.locator(".msg-assistant", { hasText: FINAL_REPLY })).toHaveCount(1);
    await expect(page.getByRole("region", { name: "热点笔记" }).getByText("版本 1")).toBeVisible();
    await expect(page.getByRole("region", { name: "语义记忆索引" }).getByText("SQL 索引 · 版本 1"))
      .toBeVisible();
    await expect(page.getByRole("region", { name: "协作者团队" }).getByText("离线恢复 board 任务 1")
      .first()).toBeVisible();
    const archiveData = await fetchRawArchive(page, sessionId);
    expect(archiveData.status.archive).toBe("complete");
    expect(archiveData.status.object_incomplete).toBe(false);
    const order = await page.evaluate(({ trigger, finalText }) => {
      const user = Array.from(document.querySelectorAll(".msg-user")).find((node) =>
        node.textContent?.includes(trigger));
      const assistant = Array.from(document.querySelectorAll(".msg-assistant")).find((node) =>
        node.textContent?.includes(finalText));
      return user && assistant
        ? Boolean(user.compareDocumentPosition(assistant) & Node.DOCUMENT_POSITION_FOLLOWING)
        : null;
    }, { trigger: TRIGGER, finalText: FINAL_REPLY });
    expect(order).toBe(true);

    const second = await context.newPage();
    await second.goto("/");
    await expect(second.getByRole("heading", { name: title })).toBeVisible();
    await expect(second.locator(".msg-assistant", { hasText: FINAL_REPLY })).toHaveCount(1);
    await expect(second.locator(".msg-user", { hasText: TRIGGER })).toHaveCount(1);
    await expect(second.getByRole("region", { name: "热点笔记" }).getByText("版本 1")).toBeVisible();
    await expect(second.getByRole("region", { name: "统一事件流" })
      .locator(".activity-card", { hasText: "团队任务更新" }).first()).toBeVisible();
    await second.close();
  });

  test("角色权限在 UI 与 API 同时生效，历史阶段会话只读且工作台可访问", async ({ page }) => {
    await login(page, "demo", "demo1234");
    const createdResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === "/api/sessions",
    );
    await page.getByRole("button", { name: "新建研发任务" }).click();
    expect((await createdResponse).status()).toBe(201);
    await expect(page.getByRole("heading", { name: "新会话" })).toBeVisible();
    const lineage = page.getByRole("complementary", { name: "会话脉络" });
    const research = lineage.getByRole("region", { name: "研发任务与会话" });
    const historical = lineage.getByRole("region", { name: "历史阶段会话（只读）" });
    await expect(historical).toBeVisible();
    await expect(historical.getByText(LEGACY_TITLE)).toBeVisible();
    await expect(research.getByText("新会话").first()).toBeVisible();
    await historical.getByRole("button").filter({ hasText: LEGACY_TITLE }).click();
    await expect(page.getByRole("heading", { name: LEGACY_TITLE })).toBeVisible();
    await expect(page.getByText("筛查高镍三元电解液成膜添加剂候选分子。")).toBeVisible();
    await expect(page.getByText("历史阶段会话仅保留只读消息与证据，不能继续写入。")).toBeVisible();
    await expect(
      page.getByPlaceholder("历史阶段会话只读，可浏览消息、脉络、交接与产物"),
    ).toBeDisabled();
    await expect(page.getByRole("button", { name: /交接/ })).toHaveCount(0);
    await expect(page.getByText("只读", { exact: true })).toBeVisible();

    await research.getByRole("button").first().click();
    await expect(page.getByRole("heading", { name: "新会话" }).or(page.getByRole("heading", { name: /真实 E2E/ })).first())
      .toBeVisible();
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
    expect(await contrastIssues(page, [
      ".topbar-title",
      ".stage-badge",
      ".lineage-title",
      ".ctx-label",
      ".composer-hint",
    ])).toEqual([]);

    const sessions = await page.evaluate(async () => {
      const response = await fetch("/api/sessions");
      const data = (await response.json()) as {
        sessions: Array<{ id: string; kind: string; user_id: string }>;
      };
      return data.sessions;
    });
    const memberSession = sessions.find((item) => item.kind === "research_task");
    expect(memberSession).toBeTruthy();
    const memberTaskId = memberSession!.id;

    await logout(page);
    await login(page, "viewer", "viewer1234");
    await expect(page.getByRole("button", { name: "新建研发任务" })).toHaveCount(0);
    await expect(page.getByText("查看者", { exact: true })).toBeVisible();
    await expect(page.getByText("只读", { exact: true })).toBeVisible();
    await expect(page.getByText("查看者只读，可浏览任务与证据")).toBeVisible();
    const viewerDenied = await page.evaluate(async (taskId) => {
      const csrf = decodeURIComponent(
        document.cookie.split("; ").find((item) => item.startsWith("csrftoken="))?.split("=")[1] ?? "",
      );
      const message = await fetch(`/api/sessions/${taskId}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({ content: "查看者越权写入" }),
      });
      const adjustment = await fetch(`/api/sessions/${taskId}/team-adjustments`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({
          content: "查看者越权调整",
          task_id: null,
          expected_task_version: null,
          idempotency_key: `viewer-${Date.now()}`,
        }),
      });
      const created = await fetch("/api/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({}),
      });
      return { message: message.status, adjustment: adjustment.status, create: created.status };
    }, memberTaskId);
    expect(viewerDenied).toEqual({ message: 403, adjustment: 403, create: 403 });

    await logout(page);
    await login(page, "admin", "admin1234");
    await expect(page.getByText("管理员", { exact: true })).toBeVisible();
    await selectTask(page, "新会话");
    await expect(page.getByPlaceholder("仅任务所有者可操作，管理员只读查看")).toBeDisabled();
    await expect(page.getByRole("button", { name: "新建研发任务" })).toBeVisible();
    const adminDenied = await page.evaluate(async (taskId) => {
      const csrf = decodeURIComponent(
        document.cookie.split("; ").find((item) => item.startsWith("csrftoken="))?.split("=")[1] ?? "",
      );
      const message = await fetch(`/api/sessions/${taskId}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({ content: "管理员越权写入" }),
      });
      const adjustment = await fetch(`/api/sessions/${taskId}/team-adjustments`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({
          content: "管理员越权调整",
          task_id: null,
          expected_task_version: null,
          idempotency_key: `admin-${Date.now()}`,
        }),
      });
      return { message: message.status, adjustment: adjustment.status };
    }, memberTaskId);
    expect(adminDenied).toEqual({ message: 403, adjustment: 403 });
    const ownTask = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === "/api/sessions",
    );
    await page.getByRole("button", { name: "新建研发任务" }).click();
    expect((await ownTask).status()).toBe(201);
    await expect(page.getByRole("heading", { name: "新会话" })).toBeVisible();
    await expect(page.getByLabel("研发目标")).toBeEnabled();
  });
});

async function confirmRemaining(
  page: Page,
  sessionId: string,
  finalReply: string,
  timeoutMs = 70_000,
): Promise<number> {
  const deadline = Date.now() + timeoutMs;
  let confirmed = 0;
  while (Date.now() < deadline) {
    const result = await page.evaluate(async (id) => {
      const csrf = decodeURIComponent(
        document.cookie.split("; ").find((item) => item.startsWith("csrftoken="))?.split("=")[1] ?? "",
      );
      const response = await fetch(`/api/sessions/${id}/confirmations`);
      if (!response.ok) return { count: 0 };
      const data = (await response.json()) as {
        confirmations: Array<{ interrupt_id: string; version: number }>;
      };
      let count = 0;
      for (const item of data.confirmations) {
        const resumed = await fetch(
          `/api/sessions/${id}/interrupts/${item.interrupt_id}/resume`,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-CSRFToken": csrf,
              "Idempotency-Key": `real-e2e-${item.interrupt_id}`,
            },
            body: JSON.stringify({ action: "confirm", expected_version: item.version }),
          },
        );
        if (resumed.ok) count += 1;
      }
      return { count };
    }, sessionId);
    confirmed += result.count;
    if (await page.locator(".msg-assistant", { hasText: finalReply }).first().isVisible().catch(() => false)) {
      return confirmed;
    }
    await page.waitForTimeout(400);
  }
  return confirmed;
}
