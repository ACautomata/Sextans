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
