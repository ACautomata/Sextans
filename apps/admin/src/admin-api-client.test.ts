import { describe, expect, it, vi } from "vitest";
import { AdminApiClient } from "@sextans/admin-api-client";

function response(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "",
    headers: new Headers(),
    json: async () => body,
  } as unknown as Response;
}

describe("AdminApiClient audit log queries", () => {
  it("sends action, time range and pagination filters as query parameters", async () => {
    const fetchMock = vi.fn().mockResolvedValue(response(200, { entries: [] }));
    vi.stubGlobal("fetch", fetchMock);
    try {
      await new AdminApiClient().listAuditLogs({
        action: "auth.login",
        from: "2027-01-02T00:00:00.000Z",
        to: "2027-01-03T00:00:00.000Z",
        limit: 20,
        offset: 40,
      });
      const [url, request] = fetchMock.mock.calls[0];
      expect(url).toBe(
        "/api/admin/audit-logs" +
          "?action=auth.login" +
          "&from=2027-01-02T00%3A00%3A00.000Z" +
          "&to=2027-01-03T00%3A00%3A00.000Z" +
          "&limit=20&offset=40",
      );
      expect(request.credentials).toBe("include");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
