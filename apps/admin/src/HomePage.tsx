import type { AdminAccount } from "@sextans/admin-api-client";

interface HomePageProps {
  admin: AdminAccount;
  onLogout: () => Promise<void>;
}

export function HomePage({ admin, onLogout }: HomePageProps) {
  return (
    <main className="admin-shell admin-shell--home">
      <div className="admin-header">
        <h1>管理端</h1>
        <button className="admin-button admin-button--ghost" type="button" onClick={() => void onLogout()}>
          退出登录
        </button>
      </div>
      <p>当前登录的管理员账号：{admin.display_name ?? admin.username}</p>
      <p>文档录入、文档管理与审计日志将在此处提供，敬请期待。</p>
    </main>
  );
}
