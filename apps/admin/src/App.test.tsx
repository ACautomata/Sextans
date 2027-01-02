import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminApiError, type AdminAccount, type AdminBootstrapInput } from "@sextans/admin-api-client";
import { ADMIN_ROUTES, App, type AdminApi } from "./App";

const ACCOUNT: AdminAccount = {
  id: "01900000-0000-7000-8000-000000000001",
  username: "root-admin",
  email: null,
  display_name: "Root Admin",
};

function createApi(overrides: Partial<AdminApi> = {}): AdminApi {
  return {
    me: vi.fn().mockResolvedValue(null),
    login: vi.fn().mockResolvedValue(ACCOUNT),
    logout: vi.fn().mockResolvedValue(undefined),
    bootstrapStatus: vi.fn().mockResolvedValue(true),
    bootstrap: vi.fn().mockResolvedValue(ACCOUNT),
    listAuditLogs: vi.fn().mockResolvedValue([]),
    listTenants: vi.fn().mockResolvedValue([]),
    listCorpora: vi.fn().mockResolvedValue([]),
    listDocuments: vi.fn().mockResolvedValue([]),
    uploadDocument: vi.fn().mockResolvedValue({
      corpus: {
        corpus_id: "01900000-0000-7000-8000-000000000010",
        name: "测试语料库",
        source_type: "internal_report",
        visibility: "tenant",
        allowed_roles: [],
        document_count: 0,
      },
      documents: [],
      skipped: [],
      archive: null,
    }),
    retryDocument: vi.fn(),
    unpublishDocument: vi.fn(),
    ...overrides,
  };
}

describe("admin app", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", "/");
  });

  it("guides the first administrator through bootstrap and lands on the home shell", async () => {
    const api = createApi({
      me: vi.fn().mockResolvedValue(null),
      bootstrapStatus: vi.fn().mockResolvedValue(false),
    });
    render(<App api={api} />);

    expect(await screen.findByRole("heading", { name: "创建首个管理员账号" })).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.bootstrap));

    fireEvent.change(screen.getByLabelText("一次性口令"), { target: { value: "setup-token-1234567890" } });
    fireEvent.change(screen.getByLabelText("管理员账号"), { target: { value: "root-admin" } });
    fireEvent.change(screen.getByLabelText("显示名称"), { target: { value: "Root Admin" } });
    fireEvent.change(screen.getByLabelText("口令"), { target: { value: "a-long-admin-password" } });
    fireEvent.click(screen.getByRole("button", { name: "创建管理员账号" }));

    expect(await screen.findByRole("heading", { name: "管理端" })).toBeInTheDocument();
    const input: AdminBootstrapInput = vi.mocked(api.bootstrap).mock.calls[0][0];
    expect(input).toEqual({
      setupToken: "setup-token-1234567890",
      username: "root-admin",
      password: "a-long-admin-password",
      displayName: "Root Admin",
    });
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.home));
    expect(screen.getByRole("link", { name: "审计日志" })).toHaveAttribute(
      "href",
      ADMIN_ROUTES.auditLogs,
    );
    expect(screen.queryByText(/工作台/)).not.toBeInTheDocument();
  });

  it("shows bootstrap errors and stays on the bootstrap page", async () => {
    const api = createApi({
      bootstrapStatus: vi.fn().mockResolvedValue(false),
      bootstrap: vi
        .fn()
        .mockRejectedValue(new AdminApiError(403, "FORBIDDEN", "invalid setup token")),
    });
    render(<App api={api} />);

    await screen.findByRole("heading", { name: "创建首个管理员账号" });
    fireEvent.change(screen.getByLabelText("一次性口令"), { target: { value: "wrong-token-1234567890" } });
    fireEvent.change(screen.getByLabelText("管理员账号"), { target: { value: "root-admin" } });
    fireEvent.change(screen.getByLabelText("口令"), { target: { value: "a-long-admin-password" } });
    fireEvent.click(screen.getByRole("button", { name: "创建管理员账号" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("一次性口令无效");
    expect(screen.getByRole("heading", { name: "创建首个管理员账号" })).toBeInTheDocument();
  });

  it("logs in an existing administrator and shows errors for rejected credentials", async () => {
    const login = vi
      .fn()
      .mockRejectedValueOnce(
        new AdminApiError(401, "UNAUTHENTICATED", "invalid username or password"),
      )
      .mockResolvedValueOnce(ACCOUNT);
    const api = createApi({ login });
    render(<App api={api} />);

    expect(await screen.findByRole("heading", { name: "登录管理端" })).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.login));

    fireEvent.change(screen.getByLabelText("管理员账号"), { target: { value: "root-admin" } });
    fireEvent.change(screen.getByLabelText("口令"), { target: { value: "wrong-password" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("管理员账号或口令不正确");
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.login));

    fireEvent.change(screen.getByLabelText("口令"), { target: { value: "a-long-admin-password" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));

    expect(await screen.findByRole("heading", { name: "管理端" })).toBeInTheDocument();
    expect(login).toHaveBeenLastCalledWith("root-admin", "a-long-admin-password");
    expect(screen.getByText("当前登录的管理员账号：Root Admin")).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.home));
  });

  it("opens the audit log page from the home shell and returns to the home shell", async () => {
    const listAuditLogs = vi.fn().mockResolvedValue([]);
    const api = createApi({ me: vi.fn().mockResolvedValue(ACCOUNT), listAuditLogs });
    render(<App api={api} />);

    await screen.findByRole("heading", { name: "管理端" });
    fireEvent.click(screen.getByRole("link", { name: "审计日志" }));

    expect(await screen.findByRole("heading", { name: "审计日志" })).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.auditLogs));
    expect(listAuditLogs).toHaveBeenCalledWith({ limit: 20, offset: 0 });
    expect(await screen.findByText("暂无审计日志")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "返回管理端" }));
    expect(await screen.findByRole("heading", { name: "管理端" })).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.home));
  });

  it("opens the audit log page directly when the admin session and path point to it", async () => {
    window.history.replaceState(null, "", ADMIN_ROUTES.auditLogs);
    const api = createApi({
      me: vi.fn().mockResolvedValue(ACCOUNT),
      listAuditLogs: vi.fn().mockResolvedValue([]),
    });
    render(<App api={api} />);

    expect(await screen.findByRole("heading", { name: "审计日志" })).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.auditLogs));
  });

  it("opens the home shell directly when an admin session exists and logs out to the login page", async () => {
    const logout = vi.fn().mockResolvedValue(undefined);
    const api = createApi({ me: vi.fn().mockResolvedValue(ACCOUNT), logout });
    render(<App api={api} />);

    expect(await screen.findByRole("heading", { name: "管理端" })).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.home));
    expect(screen.queryByText(/工作台/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "退出登录" }));
    await waitFor(() => expect(logout).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole("heading", { name: "登录管理端" })).toBeInTheDocument();
    await waitFor(() => expect(window.location.pathname).toBe(ADMIN_ROUTES.login));
  });
});
