import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type ApiClient } from "@sextans/api-client";
import { Login } from "./Login";

describe("Login", () => {
  it("counts down to the end of throttling and clears the expired notice", async () => {
    const api = {
      login: vi.fn().mockRejectedValue(new ApiError(429, "RATE_LIMITED", "too many requests", 3)),
    } as unknown as ApiClient;
    vi.useFakeTimers();
    try {
      render(<Login api={api} onLogin={vi.fn()} />);
      fireEvent.change(screen.getByLabelText("账号"), { target: { value: "lin" } });
      fireEvent.change(screen.getByLabelText("密码"), { target: { value: "secret" } });
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "登录" })); });
      expect(screen.getByText("操作过于频繁，请 3 秒后重试")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(2000));
      expect(screen.getByText("操作过于频繁，请 1 秒后重试")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.queryByText(/操作过于频繁/)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["RATE_LIMITED", "too many requests", 30, "操作过于频繁，请 30 秒后重试"],
    ["ACCOUNT_LOCKED", "account temporarily locked", 90, "登录失败次数过多，账号已暂时锁定，请 90 秒后重试"],
    ["ACCOUNT_LOCKED", "account temporarily locked", null, "登录失败次数过多，账号已暂时锁定，请稍后再试"],
  ] as const)("explains %s in Chinese with the available retry time", async (code, message, seconds, expected) => {
    const api = {
      login: vi
        .fn()
        .mockRejectedValue(new ApiError(429, code, message, seconds)),
    } as unknown as ApiClient;
    render(<Login api={api} onLogin={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("账号"), { target: { value: "lin" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "secret" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(await screen.findByText(expected)).toBeInTheDocument();
    expect(screen.queryByText(message)).not.toBeInTheDocument();
    if (code === "ACCOUNT_LOCKED") expect(screen.queryByText(/操作过于频繁/)).not.toBeInTheDocument();
  });
});
