import type { components } from "./generated";

export * from "./generated";

export type AdminApiSchemas = components["schemas"];
export type AdminAccount = AdminApiSchemas["Admin"];
export type AuditEntry = AdminApiSchemas["AuditEntry"];
export type AdminErrorResponse = AdminApiSchemas["ErrorResponse"];
export type AdminTenant = AdminApiSchemas["AdminTenant"];
export type AdminCorpus = AdminApiSchemas["AdminCorpus"];
export type AdminDocument = AdminApiSchemas["AdminDocument"];
export type AdminIngestedDocument = AdminApiSchemas["AdminIngestedDocument"];
export type AdminArchiveSkip = AdminApiSchemas["AdminArchiveSkip"];
export type AdminArchiveSummary = AdminApiSchemas["AdminArchiveSummary"];
export type AdminIngestionReceipt = AdminApiSchemas["AdminIngestionEnvelope"];
export type AdminDocumentEnvelope = AdminApiSchemas["AdminDocumentEnvelope"];

export class AdminApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public retryAfter: number | null = null,
  ) {
    super(message);
  }
}

export interface AdminBootstrapInput {
  setupToken: string;
  username: string;
  password: string;
  email?: string;
  displayName?: string;
}

export interface AdminDocumentUploadInput {
  tenantId: string;
  corpusId?: string;
  corpusName?: string;
  visibility?: "tenant" | "restricted";
  allowedRoles?: Array<"member" | "viewer">;
  title?: string;
  /** Archive member relative path to document title; ignored for single-document uploads. */
  titleOverrides?: Record<string, string>;
  file: File;
}

export interface AdminAuditLogQuery {
  action?: string;
  resourceType?: string;
  resourceId?: string;
  outcome?: "success" | "denied" | "error";
  /** ISO 8601 timestamp; includes entries created at or after it. */
  from?: string;
  /** ISO 8601 timestamp; includes entries created at or before it. */
  to?: string;
  limit?: number;
  offset?: number;
}

function parseRetryAfter(value: string | null): number | null {
  if (!value) return null;
  const seconds = /^\d+$/.test(value)
    ? Number(value)
    : value.endsWith(" GMT")
      ? Math.ceil((Date.parse(value) - Date.now()) / 1000)
      : NaN;
  return Number.isSafeInteger(seconds) && seconds > 0 ? seconds : null;
}

function readCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

async function responseError(response: Response): Promise<AdminApiError> {
  const payload: Partial<AdminErrorResponse> | null = await response
    .json()
    .catch(() => null);
  return new AdminApiError(
    response.status,
    typeof payload?.code === "string" ? payload.code : "INTERNAL",
    typeof payload?.message === "string" ? payload.message : response.statusText,
    parseRetryAfter(response.headers.get("Retry-After")),
  );
}

/**
 * Client for the control-plane management API. It authenticates with the
 * independent `admin_sessionid` cookie, which the browser attaches to
 * same-origin requests automatically.
 */
export class AdminApiClient {
  constructor(private baseUrl = "") {}

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const headers = new Headers(init.headers);
    const isFormData = typeof FormData !== "undefined" && init.body instanceof FormData;
    if (init.body && !isFormData) headers.set("Content-Type", "application/json");
    const method = (init.method ?? "GET").toUpperCase();
    if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
      const csrf = readCookie("csrftoken");
      if (csrf) headers.set("X-CSRFToken", csrf);
    }
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      headers,
      credentials: "include",
    });
    if (response.status === 204) return undefined as T;
    if (!response.ok) throw await responseError(response);
    return response.json().catch(() => ({})) as Promise<T>;
  }

  async me(): Promise<AdminAccount | null> {
    const data = await this.request<{ admin: AdminAccount | null }>("/api/admin/me");
    return data.admin;
  }

  async login(username: string, password: string): Promise<AdminAccount> {
    const data = await this.request<{ admin: AdminAccount }>("/api/admin/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    return data.admin;
  }

  async logout(): Promise<void> {
    await this.request<void>("/api/admin/logout", { method: "POST" });
  }

  async bootstrapStatus(): Promise<boolean> {
    const data = await this.request<{ initialized: boolean }>("/api/admin/bootstrap");
    return data.initialized;
  }

  async bootstrap(input: AdminBootstrapInput): Promise<AdminAccount> {
    const data = await this.request<{ admin: AdminAccount }>("/api/admin/bootstrap", {
      method: "POST",
      body: JSON.stringify({
        setup_token: input.setupToken,
        username: input.username,
        password: input.password,
        email: input.email ?? null,
        display_name: input.displayName ?? null,
      }),
    });
    return data.admin;
  }

  async listTenants(): Promise<AdminTenant[]> {
    const data = await this.request<{ tenants: AdminTenant[] }>("/api/admin/tenants");
    return data.tenants;
  }

  async listCorpora(tenantId: string): Promise<AdminCorpus[]> {
    const params = new URLSearchParams({ tenant_id: tenantId });
    const data = await this.request<{ corpora: AdminCorpus[] }>(
      `/api/admin/corpora?${params.toString()}`,
    );
    return data.corpora;
  }

  async listDocuments(tenantId: string, corpusId: string): Promise<AdminDocument[]> {
    const params = new URLSearchParams({ tenant_id: tenantId, corpus_id: corpusId });
    const data = await this.request<{ documents: AdminDocument[] }>(
      `/api/admin/documents?${params.toString()}`,
    );
    return data.documents;
  }

  async uploadDocument(input: AdminDocumentUploadInput): Promise<AdminIngestionReceipt> {
    const body = new FormData();
    body.set("tenant_id", input.tenantId);
    if (input.corpusId) body.set("corpus_id", input.corpusId);
    if (input.corpusName) body.set("corpus_name", input.corpusName);
    if (input.visibility) body.set("visibility", input.visibility);
    for (const role of input.allowedRoles ?? []) {
      body.append("allowed_roles", role);
    }
    if (input.title) body.set("title", input.title);
    if (input.titleOverrides && Object.keys(input.titleOverrides).length > 0) {
      body.set("title_overrides", JSON.stringify(input.titleOverrides));
    }
    body.set("file", input.file);
    return this.request<AdminIngestionReceipt>("/api/admin/documents", {
      method: "POST",
      body,
    });
  }

  async retryDocument(tenantId: string, documentId: string): Promise<AdminDocument> {
    return this.changeDocument(tenantId, documentId, "retry");
  }

  async unpublishDocument(tenantId: string, documentId: string): Promise<AdminDocument> {
    return this.changeDocument(tenantId, documentId, "unpublish");
  }

  private async changeDocument(
    tenantId: string,
    documentId: string,
    action: "retry" | "unpublish",
  ): Promise<AdminDocument> {
    const data = await this.request<AdminDocumentEnvelope>(
      `/api/admin/documents/${documentId}/${action}`,
      { method: "POST", body: JSON.stringify({ tenant_id: tenantId }) },
    );
    return data.document;
  }

  async listAuditLogs(query: AdminAuditLogQuery = {}): Promise<AuditEntry[]> {
    const params = new URLSearchParams();
    if (query.action) params.set("action", query.action);
    if (query.resourceType) params.set("resource_type", query.resourceType);
    if (query.resourceId) params.set("resource_id", query.resourceId);
    if (query.outcome) params.set("outcome", query.outcome);
    if (query.from) params.set("from", query.from);
    if (query.to) params.set("to", query.to);
    if (query.limit !== undefined) params.set("limit", String(query.limit));
    if (query.offset !== undefined) params.set("offset", String(query.offset));
    const suffix = params.toString() ? `?${params.toString()}` : "";
    const data = await this.request<{ entries: AuditEntry[] }>(
      `/api/admin/audit-logs${suffix}`,
    );
    return data.entries;
  }
}
