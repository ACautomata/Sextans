import { useEffect, useState } from "react";
import type {
  AdminAccount,
  AdminApiClient,
  AdminBootstrapInput,
} from "@sextans/admin-api-client";
import { AuditLogsPage } from "./AuditLogsPage";
import { BootstrapPage } from "./BootstrapPage";
import { HomePage } from "./HomePage";
import { LoginPage } from "./LoginPage";
import { ADMIN_ROUTES } from "./routes";

export { ADMIN_ROUTES } from "./routes";

export type AdminApi = Pick<
  AdminApiClient,
  "me" | "login" | "logout" | "bootstrapStatus" | "bootstrap" | "listAuditLogs"
>;

type AdminView = "loading" | "bootstrap" | "login" | "home" | "auditLogs";

interface AppProps {
  api: AdminApi;
}

export function App({ api }: AppProps) {
  const [view, setView] = useState<AdminView>("loading");
  const [admin, setAdmin] = useState<AdminAccount | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function load(api: AdminApi) {
      try {
        const [account, initialized] = await Promise.all([api.me(), api.bootstrapStatus()]);
        if (cancelled) return;
        setAdmin(account);
        if (account) {
          setView(window.location.pathname === ADMIN_ROUTES.auditLogs ? "auditLogs" : "home");
        } else {
          setView(initialized ? "login" : "bootstrap");
        }
      } catch {
        if (!cancelled) setView("login");
      }
    }
    void load(api);
    return () => {
      cancelled = true;
    };
  }, [api]);

  useEffect(() => {
    if (view === "loading") return;
    const path = ADMIN_ROUTES[view];
    if (window.location.pathname !== path) {
      window.history.replaceState(null, "", path);
    }
  }, [view]);

  useEffect(() => {
    function handlePopState() {
      if (admin === null) return;
      setView(window.location.pathname === ADMIN_ROUTES.auditLogs ? "auditLogs" : "home");
    }
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, [admin]);

  function navigate(next: "home" | "auditLogs") {
    const path = ADMIN_ROUTES[next];
    if (window.location.pathname !== path) {
      window.history.pushState(null, "", path);
    }
    setView(next);
  }

  async function handleBootstrap(input: AdminBootstrapInput) {
    const account = await api.bootstrap(input);
    setAdmin(account);
    setView("home");
  }

  async function handleLogin(username: string, password: string) {
    const account = await api.login(username, password);
    setAdmin(account);
    setView("home");
  }

  async function handleLogout() {
    await api.logout();
    setAdmin(null);
    setView("login");
  }

  if (view === "loading") {
    return (
      <main className="admin-shell">
        <p>正在加载管理端…</p>
      </main>
    );
  }
  if (view === "bootstrap") {
    return <BootstrapPage onSubmit={handleBootstrap} />;
  }
  if (view === "login" || admin === null) {
    return <LoginPage onLogin={handleLogin} />;
  }
  if (view === "auditLogs") {
    return (
      <AuditLogsPage
        api={api}
        onBack={() => navigate("home")}
        onLogout={handleLogout}
      />
    );
  }
  return (
    <HomePage
      admin={admin}
      onLogout={handleLogout}
      onOpenAuditLogs={() => navigate("auditLogs")}
    />
  );
}
