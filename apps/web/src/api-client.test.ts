import { describe, expect, it, vi } from "vitest";
import { ApiClient, ApiError } from "@sextans/api-client";

function response(status: number, body: unknown, headers: Record<string, string> = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "",
    headers: new Headers(headers),
    json: async () => body,
  } as unknown as Response;
}

describe("ApiClient confirmation requests", () => {
  it("sends the displayed version and the original key with the edited decision", async () => {
    const fetchMock = vi.fn().mockResolvedValue(response(202, { run_id: "r2" }));
    vi.stubGlobal("fetch", fetchMock);
    try {
      const edits = { "call-1": { query: "新配方" } };
      await new ApiClient().resumeInterrupt("s1", "gate-1", {
        action: "edit", expectedVersion: 3, edits,
      }, "key-1");
      const [url, request] = fetchMock.mock.calls[0];
      expect(url).toBe("/api/sessions/s1/interrupts/gate-1/resume");
      expect(request.headers.get("Idempotency-Key")).toBe("key-1");
      expect(JSON.parse(request.body)).toEqual({ action: "edit", expected_version: 3, edits });
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("ApiClient rate limit errors", () => {
  it("reads Retry-After into ApiError so the UI can show a retry hint", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response(
        429,
        { code: "RATE_LIMITED", message: "too many requests" },
        { "Retry-After": "15" },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    try {
      const failure = await new ApiClient()
        .sendMessage("s1", "你好")
        .catch((error: unknown) => error);
      expect(failure).toBeInstanceOf(ApiError);
      expect((failure as ApiError).status).toBe(429);
      expect((failure as ApiError).code).toBe("RATE_LIMITED");
      expect((failure as ApiError).retryAfter).toBe(15);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it.each([
    ["ACCOUNT_LOCKED", "account temporarily locked"],
    ["RUNTIME_CAPACITY_EXCEEDED", "too many concurrent runs"],
  ])("preserves %s and a Retry-After date", async (code, message) => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00.400Z"));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      response(429, { code, message }, { "Retry-After": "Thu, 01 Jan 2026 00:00:10 GMT" }),
    ));
    try {
      await expect(new ApiClient().getSession("s1")).rejects.toMatchObject({
        status: 429, code, message, retryAfter: 10,
      });
    } finally {
      vi.useRealTimers();
      vi.unstubAllGlobals();
    }
  });

  it("retains status and retry seconds on a legacy 429 without an error envelope", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(429, null, { "Retry-After": "8" })));
    try {
      await expect(new ApiClient().getSession("s1")).rejects.toMatchObject({
        status: 429, code: "INTERNAL", retryAfter: 8,
      });
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it.each(["", "12oops", "-1", "0", "3.5"])("ignores invalid Retry-After %s", async (value) => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(429, { code: "RATE_LIMITED", message: "too many requests" }, { "Retry-After": value }),
      ),
    );
    try {
      const failure = await new ApiClient()
        .sendMessage("s1", "你好")
        .catch((error: unknown) => error);
      expect((failure as ApiError).retryAfter).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("ApiClient error details", () => {
  it("keeps structured field violations from the error envelope", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      response(400, {
        code: "INVALID_INPUT",
        message: "ratio must be <= 1",
        details: {
          artifact_type: "experiment_plan",
          violations: [
            {
              artifact_type: "experiment_plan",
              path: "bill_of_materials[0].ratio",
              rule: "maximum",
              message: "ratio must be <= 1",
            },
          ],
        },
      }),
    ));
    try {
      await expect(new ApiClient().decideArtifact("s1", "a1", "confirm")).rejects.toMatchObject({
        status: 400,
        code: "INVALID_INPUT",
        details: {
          artifact_type: "experiment_plan",
          violations: [{ path: "bill_of_materials[0].ratio", message: "ratio must be <= 1" }],
        },
      });
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("ApiClient compaction settings", () => {
  const settings = {
    trigger_fraction: 0.70,
    tail_fraction: 0.20,
    default_trigger_fraction: 0.70,
    default_tail_fraction: 0.20,
    output_reserve_tokens: 8000,
    input_budget_tokens: 24000,
    context_window_tokens: 32000,
    updated_at: null,
  };

  it("reads the signed-in user's compaction settings", async () => {
    const fetchMock = vi.fn().mockResolvedValue(response(200, { compaction_settings: settings }));
    vi.stubGlobal("fetch", fetchMock);
    try {
      await expect(new ApiClient().getCompactionSettings()).resolves.toEqual(settings);
      const [url, request] = fetchMock.mock.calls[0];
      expect(url).toBe("/api/compaction-settings");
      expect(request.method ?? "GET").toBe("GET");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("saves both fractions and returns the echoed settings", async () => {
    const saved = { ...settings, trigger_fraction: 0.55, tail_fraction: 0.15, updated_at: "2026-01-01T00:00:00Z" };
    const fetchMock = vi.fn().mockResolvedValue(response(200, { compaction_settings: saved }));
    vi.stubGlobal("fetch", fetchMock);
    try {
      await expect(
        new ApiClient().saveCompactionSettings({ trigger_fraction: 0.55, tail_fraction: 0.15 }),
      ).resolves.toEqual(saved);
      const [url, request] = fetchMock.mock.calls[0];
      expect(url).toBe("/api/compaction-settings");
      expect(request.method).toBe("PUT");
      expect(JSON.parse(request.body)).toEqual({ trigger_fraction: 0.55, tail_fraction: 0.15 });
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("surfaces the Chinese rejection reason of an invalid compaction setting", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(400, { code: "INVALID_INPUT", message: "保留比例必须小于压缩阈值" }),
      ),
    );
    try {
      await expect(
        new ApiClient().saveCompactionSettings({ trigger_fraction: 0.4, tail_fraction: 0.4 }),
      ).rejects.toMatchObject({ status: 400, code: "INVALID_INPUT", message: "保留比例必须小于压缩阈值" });
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
