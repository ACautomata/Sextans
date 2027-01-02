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

describe("AdminApiClient archive uploads", () => {
  it("sends archive title overrides as a JSON form field", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      response(200, {
        corpus: {
          corpus_id: "01900000-0000-7000-8000-000000000030",
          name: "内部报告库",
          source_type: "internal_report",
          visibility: "tenant",
          allowed_roles: [],
          document_count: 0,
        },
        documents: [],
        skipped: [],
        archive: { filename: "bundle.zip", kind: "zip" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    try {
      const file = new File(["zip-bytes"], "bundle.zip", { type: "application/zip" });
      await new AdminApiClient().uploadDocument({
        tenantId: "01900000-0000-7000-8000-000000000020",
        corpusName: "内部报告库",
        titleOverrides: { "docs/report.md": "一季度报告" },
        file,
      });
      const [url, request] = fetchMock.mock.calls[0];
      expect(url).toBe("/api/admin/documents");
      expect(request.method).toBe("POST");
      const body = request.body as FormData;
      expect(body.get("title_overrides")).toBe(
        JSON.stringify({ "docs/report.md": "一季度报告" }),
      );
      expect(body.get("corpus_name")).toBe("内部报告库");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
