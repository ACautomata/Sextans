import { useEffect, useMemo, useState } from "react";
import { ApiClient, type User } from "@sextans/api-client";
import { Login } from "./components/Login";
import { Workspace } from "./components/Workspace";

export function App() {
  const api = useMemo(() => new ApiClient(), []);
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    api
      .me()
      .then(setUser)
      .catch(() => setUser(null))
      .finally(() => setLoading(false));
  }, [api]);

  if (loading) return <p className="empty">加载中…</p>;
  if (!user) return <Login api={api} onLogin={setUser} />;
  return <Workspace api={api} user={user} onLogout={() => setUser(null)} />;
}
