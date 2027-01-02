import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AuditEntry } from "@sextans/admin-api-client";
import { AuditLogsPage, type AuditLogsApi } from "./AuditLogsPage";

const ACTOR_ID = "01900000-0000-7000-8000-0000000000a1";
const RESOURCE_ID = "01900000-0000-7000-8000-0000000000b2";

function makeEntry(overrides: Partial<AuditEntry> = {}): AuditEntry {
  return {
    id: "01900000-0000-7000-8000-000000000001",
    tenant_id: "00000000-0000-0000-0000-000000000000",
    actor_id: ACTOR_ID,
    action: "auth.login",
    resource_type: "admin_account",
    resource_id: RESOURCE_ID,
    outcome: "success",
    request_id: null,
    ip: null,
    user_agent: null,
    detail: {},
    created_at: new Date(2027, 0, 2, 11, 4, 5).toISOString(),
    ...overrides,
  };
}

function createApi(entries: AuditEntry[] = [makeEntry()]): AuditLogsApi {
  return { listAuditLogs: vi.fn().mockResolvedValue(entries) };
}

function renderPage(api: AuditLogsApi) {
  return render(
    <AuditLogsPage api={api} onBack={vi.fn()} onLogout={vi.fn().mockResolvedValue(undefined)} />,
  );
}

describe("audit log page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows time, actor, action, target and outcome of each entry", async () => {
    const api = createApi([
      makeEntry(),
      makeEntry({
        id: "01900000-0000-7000-8000-000000000002",
        actor_id: null,
        action: "session.created",
        resource_type: "session",
        resource_id: RESOURCE_ID,
        outcome: "denied",
        created_at: new Date(2027, 0, 2, 12, 30, 0).toISOString(),
      }),
    ]);
    renderPage(api);

    expect(await screen.findByRole("cell", { name: "2027-01-02 11:04:05" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: ACTOR_ID })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "登录" })).toBeInTheDocument();
    expect(
      screen.getByRole("cell", { name: `管理员账号 · ${RESOURCE_ID}` }),
    ).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "成功" })).toBeInTheDocument();

    expect(screen.getByRole("cell", { name: "2027-01-02 12:30:00" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "创建研发任务" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: `研发任务 · ${RESOURCE_ID}` })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "拒绝" })).toBeInTheDocument();
    expect(api.listAuditLogs).toHaveBeenCalledWith({ limit: 20, offset: 0 });
  });

  it("paginates forwards and backwards through the audit log entries", async () => {
    const firstPage = Array.from({ length: 20 }, (_, index) =>
      makeEntry({ id: `first-page-${index}`, action: "message.sent" }),
    );
    const listAuditLogs = vi
      .fn()
      .mockResolvedValueOnce(firstPage)
      .mockResolvedValueOnce([makeEntry({ id: "last-entry", action: "session.created" })])
      .mockResolvedValueOnce(firstPage);
    renderPage({ listAuditLogs });

    await screen.findByText("第 1 页");
    const previous = screen.getByRole("button", { name: "上一页" });
    const next = screen.getByRole("button", { name: "下一页" });
    expect(previous).toBeDisabled();
    await waitFor(() => expect(next).toBeEnabled());

    fireEvent.click(next);
    await waitFor(() => expect(screen.getByText("第 2 页")).toBeInTheDocument());
    expect(listAuditLogs).toHaveBeenLastCalledWith({ limit: 20, offset: 20 });
    expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "上一页" })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "上一页" }));
    await waitFor(() => expect(screen.getByText("第 1 页")).toBeInTheDocument());
    expect(listAuditLogs).toHaveBeenLastCalledWith({ limit: 20, offset: 0 });
  });

  it("filters by action type and time range and resets back to the first page", async () => {
    const api = createApi();
    renderPage(api);
    await screen.findByRole("cell", { name: "2027-01-02 11:04:05" });

    fireEvent.change(screen.getByLabelText("动作类型"), { target: { value: "auth.login" } });
    fireEvent.change(screen.getByLabelText("开始时间"), { target: { value: "2027-01-02T08:00" } });
    fireEvent.change(screen.getByLabelText("结束时间"), { target: { value: "2027-01-03T09:30" } });
    fireEvent.click(screen.getByRole("button", { name: "筛选" }));

    await waitFor(() =>
      expect(api.listAuditLogs).toHaveBeenLastCalledWith({
        action: "auth.login",
        from: new Date(2027, 0, 2, 8, 0).toISOString(),
        to: new Date(2027, 0, 3, 9, 30).toISOString(),
        limit: 20,
        offset: 0,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "重置" }));
    await waitFor(() =>
      expect(api.listAuditLogs).toHaveBeenLastCalledWith({ limit: 20, offset: 0 }),
    );
    expect(screen.getByLabelText("动作类型")).toHaveValue("");
    expect(screen.getByLabelText("开始时间")).toHaveValue("");
    expect(screen.getByLabelText("结束时间")).toHaveValue("");
  });

  it("labels the enterprise-document actions and resources in Chinese", async () => {
    const api = createApi([
      makeEntry({
        action: "admin.document_ingested",
        resource_type: "corpus",
        resource_id: RESOURCE_ID,
      }),
      makeEntry({
        id: "01900000-0000-7000-8000-000000000003",
        action: "admin.document_unpublished",
        resource_type: "document",
        resource_id: RESOURCE_ID,
        outcome: "error",
      }),
    ]);
    renderPage(api);

    expect(await screen.findByRole("cell", { name: "录入企业文档" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: `语料库 · ${RESOURCE_ID}` })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "下架企业文档" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: `文档 · ${RESOURCE_ID}` })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "失败" })).toBeInTheDocument();
  });

  it("filters by resource type, resource id and outcome", async () => {
    const api = createApi();
    renderPage(api);
    await screen.findByRole("cell", { name: "2027-01-02 11:04:05" });

    fireEvent.change(screen.getByLabelText("资源类型"), { target: { value: "document" } });
    fireEvent.change(screen.getByLabelText("资源编号"), { target: { value: RESOURCE_ID } });
    fireEvent.change(screen.getByLabelText("结果"), { target: { value: "denied" } });
    fireEvent.click(screen.getByRole("button", { name: "筛选" }));

    await waitFor(() =>
      expect(api.listAuditLogs).toHaveBeenLastCalledWith({
        resourceType: "document",
        resourceId: RESOURCE_ID,
        outcome: "denied",
        limit: 20,
        offset: 0,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "重置" }));
    await waitFor(() =>
      expect(api.listAuditLogs).toHaveBeenLastCalledWith({ limit: 20, offset: 0 }),
    );
    expect(screen.getByLabelText("资源类型")).toHaveValue("");
    expect(screen.getByLabelText("资源编号")).toHaveValue("");
    expect(screen.getByLabelText("结果")).toHaveValue("");
  });

  it("rejects a time range whose start is after its end before calling the API", async () => {
    const api = createApi();
    renderPage(api);
    await screen.findByRole("cell", { name: "2027-01-02 11:04:05" });

    fireEvent.change(screen.getByLabelText("开始时间"), { target: { value: "2027-01-03T08:00" } });
    fireEvent.change(screen.getByLabelText("结束时间"), { target: { value: "2027-01-02T08:00" } });
    fireEvent.click(screen.getByRole("button", { name: "筛选" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("开始时间不能晚于结束时间");
    expect(api.listAuditLogs).toHaveBeenCalledTimes(1);
  });

  it("shows the API error when the audit log cannot be loaded", async () => {
    const api: AuditLogsApi = {
      listAuditLogs: vi.fn().mockRejectedValue(new Error("管理端登录已失效")),
    };
    renderPage(api);

    expect(await screen.findByRole("alert")).toHaveTextContent("管理端登录已失效");
  });
});
