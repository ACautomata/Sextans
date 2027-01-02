import { type FormEvent, useState } from "react";
import type { AdminBootstrapInput } from "@sextans/admin-api-client";

interface BootstrapPageProps {
  onSubmit: (input: AdminBootstrapInput) => Promise<void>;
}

function errorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return "创建失败，请稍后重试";
}

export function BootstrapPage({ onSubmit }: BootstrapPageProps) {
  const [setupToken, setSetupToken] = useState("");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setPending(true);
    try {
      await onSubmit({
        setupToken,
        username,
        password,
        displayName: displayName.trim() ? displayName : undefined,
      });
    } catch (submitError) {
      setError(errorMessage(submitError));
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="admin-shell">
      <h1>创建首个管理员账号</h1>
      <p>请输入控制面启动日志或部署配置中提供的一次性 setup 口令。</p>
      <form className="admin-form" onSubmit={handleSubmit}>
        <label className="admin-field">
          一次性 setup 口令
          <input
            type="password"
            value={setupToken}
            onChange={(event) => setSetupToken(event.target.value)}
            autoComplete="off"
            required
          />
        </label>
        <label className="admin-field">
          管理员账号
          <input
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            autoComplete="username"
            required
          />
        </label>
        <label className="admin-field">
          显示名称
          <input
            value={displayName}
            onChange={(event) => setDisplayName(event.target.value)}
            autoComplete="name"
          />
        </label>
        <label className="admin-field">
          口令
          <input
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            autoComplete="new-password"
            required
          />
        </label>
        {error ? (
          <p className="admin-error" role="alert">
            {error}
          </p>
        ) : null}
        <button className="admin-button" type="submit" disabled={pending}>
          {pending ? "正在创建…" : "创建管理员账号"}
        </button>
      </form>
    </main>
  );
}
