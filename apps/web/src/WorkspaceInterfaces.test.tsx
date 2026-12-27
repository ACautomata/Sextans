import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  User,
} from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task", stage: null,
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "idle", active_run_id: null,
};

const DESCRIPTOR = {
  schema_version: "sextans.interface.v1",
  kind: "openui_lang",
  library: "@openuidev/intelligent-ui-library",
  library_version: "0.0.7",
  program:
    'root = Col([title, table])\ntitle = Title("候选分子")\ntable = Table(["名称", "SMILES"], [["候选 A", "CCO"], ["候选 B", "CCN"]])',
};

const REVIEW_ALLOW = {
  tenant_id: "t1",
  tool_call_id: "call-iface",
  tool_name: "generate_interface",
  mcp_server: "runtime",
  input: { descriptor: DESCRIPTOR },
  decision: "allow",
  reason: "界面描述符合受控组件与确定性要求",
  rule: "presentation_rules",
  review_mode: "auto",
};

const ARCHIVE_STATUS: RawArchiveStatus = {
  record_count: 1,
  archive: "complete",
  prompt_trimmed: false,
  raw_missing: false,
  last_sequence: 1,
  anomaly_count: 0,
};

function archiveRecord(): RawArchiveRecord {
  return {
    id: "r1",
    tenant_id: "t1",
    session_id: task.id,
    user_id: user.id,
    run_id: "run-1",
    sequence: 1,
    actor_kind: "main_assistant",
    actor_id: "main",
    role: "assistant",
    kind: "tool.result",
    payload: {
      tool_call_id: "call-iface",
      tool_name: "generate_interface",
      status: "success",
      output: {
        ok: true,
        interface_id: "call-iface",
        schema_version: "1",
        descriptor: DESCRIPTOR,
        presentation: {
          decision: "allow",
          reason: "界面描述符合受控组件与确定性要求",
          rule: "presentation_rules",
          code: null,
        },
      },
    },
    payload_text: "{}",
    sha256: "a".repeat(64),
    source: "raw_runtime",
    integrity: "complete",
    integrity_verified: true,
    history_completeness: "complete",
    correlation_id: "call-iface",
    causation_id: null,
    references: [],
    created_at: "2026-01-01T00:00:00Z",
  };
}

async function openWorkspace(overrides: Partial<ApiClient> = {}) {
  const listSessions = vi.fn().mockResolvedValue([task]);
  const getSession = vi.fn().mockResolvedValue(task);
  const openEventStream = vi.fn<ApiClient["openEventStream"]>().mockImplementation(() =>
    ({ close: vi.fn(), readyState: 0 } as unknown as EventSource),
  );
  const api = {
    listSessions,
    getSession,
    openEventStream,
    listMessages: vi.fn().mockResolvedValue([]),
    listPendingConfirmations: vi.fn().mockResolvedValue([]),
    ...overrides,
  } as unknown as ApiClient;
  const view = render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
  await waitFor(() => expect(openEventStream).toHaveBeenCalled());
  const emit = (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) =>
    openEventStream.mock.calls[0][1]({
      type,
      data,
      cursor,
      id: `event-${cursor}`,
      session_id: task.id,
      created_at: task.created_at,
      schema_version: "1",
    });
  return { ...view, emit, openEventStream };
}

function interfaceEventData(overrides: Record<string, unknown> = {}) {
  return {
    tenant_id: "t1",
    interface_id: "call-iface",
    tool_call_id: "call-iface",
    descriptor: DESCRIPTOR,
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
    ...overrides,
  };
}

beforeEach(() => window.localStorage.clear());

describe("Workspace generated interfaces", () => {
  it("renders the interface only after the tool call completed and keeps native review state", async () => {
    const { emit } = await openWorkspace();
    await act(async () => {
      emit("review.decided", REVIEW_ALLOW, "10-0");
      emit(
        "tool_call.started",
        {
          tenant_id: "t1",
          tool_call_id: "call-iface",
          tool_name: "generate_interface",
          mcp_server: "runtime",
          input: { descriptor: DESCRIPTOR },
          review_result: "allow",
        },
        "10-1",
      );
    });
    await waitFor(() => expect(screen.getByText("生成界面")).toBeVisible());
    expect(screen.getByText("自动审核")).toBeVisible();
    expect(screen.getByText("已放行")).toBeVisible();
    expect(screen.queryByText("候选分子")).not.toBeInTheDocument();

    await act(async () => {
      emit(
        "tool_call.completed",
        {
          tenant_id: "t1",
          tool_call_id: "call-iface",
          tool_name: "generate_interface",
          status: "success",
          output: { ok: true, interface_id: "call-iface", descriptor: DESCRIPTOR },
          error: null,
          duration_ms: 5,
          review_result: "allow",
        },
        "10-2",
      );
      emit("interface.generated", interfaceEventData(), "10-3");
    });

    expect(await screen.findByText("候选分子")).toBeVisible();
    expect(screen.getByText("候选 A")).toBeVisible();
    expect(screen.getByText("CCO")).toBeVisible();
    // Native audit state is still rendered alongside the generated interface.
    expect(screen.getByText("自动审核")).toBeVisible();
    expect(screen.getByText("已放行")).toBeVisible();
    expect(document.body.textContent ?? "").not.toMatch(
      /\b(Agent|Skill|LLM|MCP|Loop|HITL|Copilot|A2UI)\b/,
    );
  });

  it("degrades a downgraded interface to plain text with its business reason", async () => {
    const { emit } = await openWorkspace();
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData({
          decision: "downgrade",
          reason: "本轮数据不适合完整渲染，已降级为文字说明",
          rule: "presentation_classifier",
        }),
        "11-0",
      );
    });

    expect(await screen.findByText("本轮数据不适合完整渲染，已降级为文字说明")).toBeVisible();
    expect(screen.queryByText("候选分子")).not.toBeInTheDocument();
    expect(document.querySelector('[data-generated-interface="openui"]')).toBeNull();
  });

  it("restores generated interfaces from the raw archive after a refresh", async () => {
    const getRawArchive = vi.fn().mockResolvedValue({
      status: ARCHIVE_STATUS,
      records: [archiveRecord()],
    });
    const { openEventStream } = await openWorkspace({ getRawArchive });

    expect(await screen.findByText("候选分子")).toBeVisible();
    expect(screen.getByText("候选 A")).toBeVisible();
    expect(getRawArchive).toHaveBeenCalledWith(task.id);
    // The archive is read on load; no SSE replay frame is required.
    expect(openEventStream).toHaveBeenCalledTimes(1);
  });

  it("sends continue-asking only after the user edits and confirms the native prompt", async () => {
    const sentMessage = {
      id: "m-continue",
      session_id: task.id,
      seq: 2,
      role: "user" as const,
      content: [{ type: "text" as const, text: "展开第二项并对比" }],
      artifact_refs: [],
      skill_activations: [],
      created_at: "2026-01-01T00:00:00Z",
    };
    const sendMessage = vi.fn().mockResolvedValue({ message: sentMessage });
    const { emit } = await openWorkspace({ sendMessage });
    const descriptor = {
      ...DESCRIPTOR,
      program:
        'root = Col([button])\nbutton = Button("继续提问", @ToAssistant("展开第二项"))',
    };
    await act(async () => {
      emit(
        "interface.generated",
        interfaceEventData({ descriptor }),
        "12-0",
      );
    });
    fireEvent.click(await screen.findByRole("button", { name: "继续提问" }));
    const field = await screen.findByLabelText("继续提问内容");
    expect(field).toHaveValue("展开第二项");
    expect(sendMessage).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: "展开第二项并对比" } });
    const prompt = field.closest('[data-continue-asking="prompt"]') as HTMLElement;
    fireEvent.click(within(prompt).getByRole("button", { name: "发送" }));
    await waitFor(() =>
      expect(sendMessage).toHaveBeenCalledWith(
        task.id,
        "展开第二项并对比",
        expect.any(String),
      ),
    );
    expect(await screen.findByText("展开第二项并对比")).toBeVisible();
    await waitFor(() => expect(screen.queryByLabelText("继续提问内容")).not.toBeInTheDocument());
  });

  it("keeps old sessions without generated interface events unchanged", async () => {
    const getRawArchive = vi.fn().mockResolvedValue({ status: ARCHIVE_STATUS, records: [] });
    const listMessages = vi.fn().mockResolvedValue([
      {
        id: "m1", session_id: task.id, seq: 1, role: "assistant",
        content: [{ type: "text", text: "旧会话的回复保持原样" }],
        artifact_refs: [], skill_activations: [],
      },
    ]);
    await openWorkspace({ getRawArchive, listMessages });

    expect(await screen.findByText("旧会话的回复保持原样")).toBeVisible();
    expect(screen.queryByText(GENERATED_FALLBACK)).not.toBeInTheDocument();
    expect(document.querySelector("[data-generated-interface]")).toBeNull();
  });
});

const GENERATED_FALLBACK = "此界面暂不可用，已降级为文字说明。";
