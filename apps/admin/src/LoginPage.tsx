import { type FormEvent, useState } from "react";
import { adminErrorMessage } from "./errorMessage";

interface LoginPageProps {
  onLogin: (username: string, password: string) => Promise<void>;
}

const LOGIN_ERROR_MESSAGES: Record<number, string> = {
  401: "管理员账号或口令不正确",
  429: "尝试次数过多，请稍后再试",
};

export function LoginPage({ onLogin }: LoginPageProps) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setPending(true);
    try {
      await onLogin(username, password);
    } catch (loginError) {
      setError(
        adminErrorMessage(loginError, "登录失败，请检查管理员账号与口令", {
          statusMessages: LOGIN_ERROR_MESSAGES,
        }),
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="admin-shell">
      <h1>登录管理端</h1>
      <p>使用管理员账号登录。</p>
      <form className="admin-form" onSubmit={handleSubmit}>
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
          口令
          <input
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            autoComplete="current-password"
            required
          />
        </label>
        {error ? (
          <p className="admin-error" role="alert">
            {error}
          </p>
        ) : null}
        <button className="admin-button" type="submit" disabled={pending}>
          {pending ? "正在登录…" : "登录"}
        </button>
      </form>
    </main>
  );
}
