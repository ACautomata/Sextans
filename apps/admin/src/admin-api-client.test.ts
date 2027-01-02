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

describe("AdminApiClient document management", () => {
  it("posts retry and unpublish actions with the tenant id", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        response(200, { document: { document_id: "doc-1", status: "pending" } }),
      )
      .mockResolvedValueOnce(
        response(200, { document: { document_id: "doc-1", status: "archived" } }),
      );
    vi.stubGlobal("fetch", fetchMock);
    try {
      const client = new AdminApiClient();
      const retried = await client.retryDocument("tenant-1", "doc-1");
      const unpublished = await client.unpublishDocument("tenant-1", "doc-1");
      expect(retried.status).toBe("pending");
      expect(unpublished.status).toBe("archived");

      const [retryUrl, retryInit] = fetchMock.mock.calls[0];
      expect(retryUrl).toBe("/api/admin/documents/doc-1/retry");
      expect(retryInit.method).toBe("POST");
      expect(retryInit.body).toBe(JSON.stringify({ tenant_id: "tenant-1" }));
      const [unpublishUrl, unpublishInit] = fetchMock.mock.calls[1];
      expect(unpublishUrl).toBe("/api/admin/documents/doc-1/unpublish");
      expect(unpublishInit.method).toBe("POST");
      expect(unpublishInit.body).toBe(JSON.stringify({ tenant_id: "tenant-1" }));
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
