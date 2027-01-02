import { type FormEvent, useState } from "react";
import type { AdminBootstrapInput } from "@sextans/admin-api-client";
import { adminErrorMessage } from "./errorMessage";

interface BootstrapPageProps {
  onSubmit: (input: AdminBootstrapInput) => Promise<void>;
}

const BOOTSTRAP_ERROR_MESSAGES: Record<number, string> = {
  400: "请检查填写内容后重试，口令至少 15 个字符",
  403: "一次性口令无效",
  409: "管理员账号已创建，请直接登录",
  429: "尝试次数过多，请稍后再试",
};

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
      setError(
        adminErrorMessage(submitError, "创建失败，请检查填写内容后重试", {
          statusMessages: BOOTSTRAP_ERROR_MESSAGES,
        }),
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="admin-shell">
      <h1>创建首个管理员账号</h1>
      <p>请输入部署时提供的一次性口令，用于创建首个管理员账号。</p>
      <form className="admin-form" onSubmit={handleSubmit}>
        <label className="admin-field">
          一次性口令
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
