import type { AdminApiClient } from "@sextans/admin-api-client";

export type AdminApi = Pick<
  AdminApiClient,
  | "me"
  | "login"
  | "logout"
  | "bootstrapStatus"
  | "bootstrap"
  | "listAuditLogs"
  | "listTenants"
  | "listCorpora"
  | "listDocuments"
  | "uploadDocument"
  | "retryDocument"
  | "unpublishDocument"
>;
