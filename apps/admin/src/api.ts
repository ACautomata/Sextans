import type { AdminApiClient } from "@sextans/admin-api-client";

export type AdminApi = Pick<
  AdminApiClient,
  | "me"
  | "login"
  | "logout"
  | "bootstrapStatus"
  | "bootstrap"
  | "listTenants"
  | "listCorpora"
  | "listDocuments"
  | "uploadDocument"
>;
