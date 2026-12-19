import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "@sextans/api-client";
import { Login } from "./Login";

describe("Login", () => {
  it("localizes rate limit errors to Chinese", async () => {
    const api = {
      login: vi
        .fn()
        .mockRejectedValue(new ApiError(429, "RATE_LIMITED", "too many requests", 30)),
    } as unknown as ApiClient;
    render(<Login api={api} onLogin={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("账号"), { target: { value: "lin" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "secret" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(await screen.findByText("操作过于频繁，请 30 秒后重试")).toBeInTheDocument();
    expect(screen.queryByText(/too many requests/i)).not.toBeInTheDocument();
  });
});
