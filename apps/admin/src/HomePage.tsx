import type { MouseEvent } from "react";
import type { AdminAccount } from "@sextans/admin-api-client";
import type { AdminApi } from "./api";
import { DocumentIngestionPanel } from "./DocumentIngestionPanel";
import { ADMIN_ROUTES } from "./routes";

interface HomePageProps {
  admin: AdminAccount;
  api: AdminApi;
  onLogout: () => Promise<void>;
  onOpenAuditLogs: () => void;
}

export function HomePage({ admin, api, onLogout, onOpenAuditLogs }: HomePageProps) {
  function handleAuditLogs(event: MouseEvent<HTMLAnchorElement>) {
    event.preventDefault();
    onOpenAuditLogs();
  }

  return (
    <main className="admin-shell admin-shell--home">
      <div className="admin-header">
        <h1>管理端</h1>
        <button className="admin-button admin-button--ghost" type="button" onClick={() => void onLogout()}>
          退出登录
        </button>
      </div>
      <p>当前登录的管理员账号：{admin.display_name ?? admin.username}</p>
      <nav className="admin-nav" aria-label="管理端导航">
        <a href={ADMIN_ROUTES.auditLogs} onClick={handleAuditLogs}>
          审计日志
        </a>
      </nav>
      <DocumentIngestionPanel api={api} />
    </main>
  );
}
