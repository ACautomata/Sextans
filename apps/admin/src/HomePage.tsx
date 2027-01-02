import type { AdminAccount } from "@sextans/admin-api-client";
import type { AdminApi } from "./api";
import { DocumentIngestionPanel } from "./DocumentIngestionPanel";

interface HomePageProps {
  admin: AdminAccount;
  api: AdminApi;
  onLogout: () => Promise<void>;
}

export function HomePage({ admin, api, onLogout }: HomePageProps) {
  return (
    <main className="admin-shell admin-shell--home">
      <div className="admin-header">
        <h1>管理端</h1>
        <button className="admin-button admin-button--ghost" type="button" onClick={() => void onLogout()}>
          退出登录
        </button>
      </div>
      <p>当前登录的管理员账号：{admin.display_name ?? admin.username}</p>
      <DocumentIngestionPanel api={api} />
    </main>
  );
}
