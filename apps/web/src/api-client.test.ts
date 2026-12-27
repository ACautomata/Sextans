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

  it("leaves retryAfter null when the response has no valid Retry-After", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        response(429, { code: "RATE_LIMITED", message: "too many requests" }),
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
