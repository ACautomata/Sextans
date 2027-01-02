import { AdminApiError } from "@sextans/admin-api-client";

const CHINESE_TEXT = /[\u4e00-\u9fff]/;

const STATUS_MESSAGES: Record<number, string> = {
  400: "请求内容不符合要求，请检查后重试",
  401: "管理端登录已失效，请重新登录",
  403: "没有权限执行该操作",
  404: "未找到请求的资源",
  409: "当前状态无法执行该操作",
  429: "尝试次数过多，请稍后再试",
  500: "管理端暂时不可用，请稍后重试",
  503: "管理端暂时不可用，请稍后重试",
};

export interface AdminErrorOptions {
  statusMessages?: Record<number, string>;
}

/**
 * Turns a failure raised by the admin API client or the page itself into a
 * Chinese reason the portal can show. Server messages are already Chinese for
 * the management API; anything else (fetch errors, framework messages) falls
 * back to a Chinese status-based reason instead of leaking internal English.
 */
export function adminErrorMessage(
  error: unknown,
  fallback: string,
  options: AdminErrorOptions = {},
): string {
  if (error instanceof AdminApiError) {
    if (CHINESE_TEXT.test(error.message)) return error.message;
    return options.statusMessages?.[error.status] ?? STATUS_MESSAGES[error.status] ?? fallback;
  }
  if (error instanceof Error && CHINESE_TEXT.test(error.message)) return error.message;
  return fallback;
}
