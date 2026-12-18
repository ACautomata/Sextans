export interface User {
  id: string;
  tenant_id: string;
  username: string;
  display_name: string | null;
  role: "admin" | "member" | "viewer";
}

export interface Session {
  id: string;
  tenant_id: string;
  user_id: string;
  stage: "molecule" | "formulation" | "material";
  title: string | null;
  status: "initializing" | "initializing_failed" | "active" | "archived";
  depth: number;
  parent_session_id: string | null;
  created_at: string;
  updated_at: string;
  last_message_at: string | null;
}

export interface ContentBlock {
  type: "text";
  text: string;
}

export interface Message {
  id: string;
  session_id: string;
  seq: number;
  role: "user" | "assistant" | "tool" | "system";
  content: ContentBlock[];
  artifact_refs: string[];
  skill_activations: unknown[];
  created_at: string;
}

export type SSEEventType =
  | "message.delta"
  | "message.completed"
  | "tool_call.started"
  | "tool_call.completed"
  | "review.decided"
  | "artifact.created"
  | "skill.activated"
  | "skill.deactivated"
  | "interrupt.requested"
  | "interrupt.resolved"
  | "session.status"
  | "error"
  | "run.completed";

export interface SSEEvent {
  schema_version: string;
  id: string;
  type: SSEEventType;
  session_id: string;
  data: Record<string, unknown>;
  created_at: string;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message);
  }
}

function readCookie(name: string): string | null {
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

export class ApiClient {
  constructor(private baseUrl = "") {}

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const headers = new Headers(init.headers);
    if (init.body) headers.set("Content-Type", "application/json");
    const method = (init.method ?? "GET").toUpperCase();
    if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
      const csrf = readCookie("csrftoken");
      if (csrf) headers.set("X-CSRFToken", csrf);
    }
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      headers,
      credentials: "include",
    });
    if (response.status === 204) return undefined as T;
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new ApiError(
        response.status,
        payload.code ?? "INTERNAL",
        payload.message ?? response.statusText,
      );
    }
    return payload as T;
  }

  async me(): Promise<User | null> {
    const data = await this.request<{ user: User | null }>("/api/auth/me");
    return data.user;
  }

  async login(username: string, password: string): Promise<User> {
    const data = await this.request<{ user: User }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    return data.user;
  }

  async logout(): Promise<void> {
    await this.request<void>("/api/auth/logout", { method: "POST" });
  }

  async listSessions(): Promise<Session[]> {
    const data = await this.request<{ sessions: Session[] }>("/api/sessions");
    return data.sessions;
  }

  async createSession(input: { stage?: string; title?: string } = {}): Promise<Session> {
    const data = await this.request<{ session: Session }>("/api/sessions", {
      method: "POST",
      body: JSON.stringify(input),
    });
    return data.session;
  }

  async listMessages(sessionId: string): Promise<Message[]> {
    const data = await this.request<{ messages: Message[] }>(
      `/api/sessions/${sessionId}/messages`,
    );
    return data.messages;
  }

  async sendMessage(sessionId: string, content: string): Promise<{ message: Message; run_id: string }> {
    return this.request(`/api/sessions/${sessionId}/messages`, {
      method: "POST",
      body: JSON.stringify({ content }),
    });
  }

  openEventStream(sessionId: string, onEvent: (event: SSEEvent) => void): EventSource {
    const source = new EventSource(`${this.baseUrl}/api/sessions/${sessionId}/events`, {
      withCredentials: true,
    });
    source.onmessage = (raw) => {
      try {
        onEvent(JSON.parse(raw.data) as SSEEvent);
      } catch {
        // ignore malformed frames
      }
    };
    return source;
  }
}
