import { act, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  MemoryCard,
  RawArchiveRecord,
  RawArchiveStatus,
  Session,
  SSEEvent,
  TeamBoard,
  User,
} from "@sextans/api-client";

const { rendererMock } = vi.hoisted(() => ({
  rendererMock: vi.fn(() => {
    throw new Error("renderer exploded");
  }),
}));

vi.mock("@openuidev/react-lang", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@openuidev/react-lang")>();
  return { ...actual, Renderer: rendererMock };
});

import { Workspace } from "./components/Workspace";
import { GENERATED_INTERFACE_FALLBACK_TEXT } from "./generative-ui/GeneratedInterface";

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task",
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "idle", active_run_id: null,
};

function legacySurfaceDescriptor(surface: string, ref: string, title: string) {
  const html = "<div id='out'>历史内容</div>";
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    surface,
    program: `root = Col([title, view])\ntitle = Title(${JSON.stringify(title)})\nview = HtmlView(${JSON.stringify(html)}, ${JSON.stringify(ref)}, 240, "历史明细")`,
  };
}

function liveSurfaceEvent(surface: string, ref: string, title: string) {
  return {
    tenant_id: "t1",
    interface_id: `iface-live-${surface}`,
    tool_call_id: `call-live-${surface}`,
    descriptor: {
      ...legacySurfaceDescriptor(surface, ref, title),
      source_tool_call_ids: ["call-a", "call-b"],
    },
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
  };
}

async function openWorkspace(overrides: Partial<ApiClient> = {}) {
  const openEventStream = vi.fn<ApiClient["openEventStream"]>().mockImplementation(() =>
    ({ close: vi.fn(), readyState: 0 } as unknown as EventSource),
  );
  const api = {
    listSessions: vi.fn().mockResolvedValue([task]),
    getSession: vi.fn().mockResolvedValue(task),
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
  return { ...view, emit };
}

const memoryCards: MemoryCard[] = [
  {
    card_id: "c1",
    tenant_id: "t1",
    session_id: "s1",
    key: "goal/main",
    version: 3,
    kind: "goal",
    value: "固定记忆卡片摘要",
    refs: ["raw-1"],
    tags: ["固定标签"],
    pinned: true,
    state: "active",
    superseded_by: null,
    valid_to: null,
    idempotency_key: null,
    author_user_id: "u1",
    actor_kind: "main_assistant",
    actor_id: "main",
    actor_role: "member",
    content_sha256: "a".repeat(64),
    created_at: "2026-01-01T00:00:00Z",
    provenance: "agent_summary",
  },
];

const board: TeamBoard = {
  tasks: [
    {
      id: "task-1",
      research_task_id: "s1",
      parent_task_id: null,
      title: "核对证据",
      detail: "核对成膜添加剂独立证据",
      creator_actor_id: "main",
      assignee_actor_id: "teammate:tm1",
      status: "completed",
      dependencies: [],
      result: "含硫添加剂更稳定",
      blocked_reason: null,
      error: null,
      record_refs: [],
      version: 2,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
  ],
  messages: [
    {
      id: "msg-1",
      research_task_id: "s1",
      task_id: "task-1",
      sender_actor_id: "teammate:tm1",
      recipient_actor_id: "main",
      content: "独立结论已写入共享任务",
      causal_id: null,
      correlation_id: "task-1",
      record_refs: [],
      created_at: "2026-01-01T00:00:00Z",
    },
  ],
};

function archivedInterfaceRecord(
  id: string,
  sequence: number,
  interfaceId: string,
  descriptor: Record<string, unknown>,
): RawArchiveRecord {
  return {
    id,
    tenant_id: "t1",
    session_id: "s1",
    user_id: "u1",
    run_id: "run-1",
    sequence,
    actor_kind: "main_assistant",
    actor_id: "main",
    role: "assistant",
    kind: "tool.result",
    payload: {
      tool_call_id: interfaceId,
      tool_name: "generate_interface",
      status: "success",
      output: {
        ok: true,
        interface_id: interfaceId,
        schema_version: "1",
        descriptor,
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
    correlation_id: interfaceId,
    causation_id: null,
    references: [],
    created_at: "2026-01-01T00:00:00Z",
  };
}

const ARCHIVE_STATUS: RawArchiveStatus = {
  record_count: 2,
  archive: "complete",
  prompt_trimmed: false,
  raw_missing: false,
  last_sequence: 2,
  anomaly_count: 0,
};

beforeEach(() => {
  rendererMock.mockClear();
  window.localStorage.clear();
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("Native regions are independent of generated interface rendering (#177)", () => {
  it("never mounts live non-message interfaces so native regions never depend on their renderer", async () => {
    const { emit } = await openWorkspace({
      listMemoryCards: vi.fn().mockResolvedValue(memoryCards),
      getTeamBoard: vi.fn().mockResolvedValue(board),
    });
    expect(await screen.findByText("固定记忆卡片摘要")).toBeVisible();
    rendererMock.mockClear();

    await act(async () => {
      emit("interface.generated", liveSurfaceEvent("hot_note", "hot_note:s1", "实时热点界面"), "40-0");
      emit("interface.generated", liveSurfaceEvent("team_board", "team_board:s1", "实时看板界面"), "40-1");
      emit("interface.generated", liveSurfaceEvent("review_detail", "review_record:s1", "实时审核界面"), "40-2");
    });

    expect(rendererMock).not.toHaveBeenCalled();
    expect(screen.queryByText("实时热点界面")).not.toBeInTheDocument();
    expect(screen.queryByText("实时看板界面")).not.toBeInTheDocument();
    expect(screen.queryByText("实时审核界面")).not.toBeInTheDocument();
    expect(screen.getByText("固定记忆卡片摘要")).toBeVisible();
    const team = screen.getByRole("region", { name: "协作者团队" });
    expect(within(team).getByText("核对成膜添加剂独立证据")).toBeVisible();
    expect(within(team).getByText("含硫添加剂更稳定")).toBeVisible();
    expect(screen.queryByText(GENERATED_INTERFACE_FALLBACK_TEXT)).not.toBeInTheDocument();
  });

  it("confines legacy replay render failures to the replay block while native detail stays intact", async () => {
    const records = [
      archivedInterfaceRecord(
        "r-hot",
        1,
        "iface-hot",
        legacySurfaceDescriptor("hot_note", "hot_note:s1", "归档热点界面"),
      ),
      archivedInterfaceRecord(
        "r-board",
        2,
        "iface-board",
        legacySurfaceDescriptor("team_board", "team_board:s1", "归档看板界面"),
      ),
    ];
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue({ status: ARCHIVE_STATUS, records }),
      listMemoryCards: vi.fn().mockResolvedValue(memoryCards),
      getTeamBoard: vi.fn().mockResolvedValue(board),
    });
    expect(await screen.findByText("固定记忆卡片摘要")).toBeVisible();

    const hotReplay = await waitFor(() => {
      const block = container.querySelector('[data-legacy-surface-replay="hot_note"]');
      expect(block).not.toBeNull();
      return block as HTMLElement;
    });
    await waitFor(() =>
      expect(within(hotReplay).getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible(),
    );
    const boardReplay = container.querySelector(
      '[data-legacy-surface-replay="team_board"]',
    ) as HTMLElement;
    expect(boardReplay).not.toBeNull();
    await waitFor(() =>
      expect(within(boardReplay).getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible(),
    );

    const memorySection = screen.getByRole("region", { name: "记忆卡片" });
    expect(within(memorySection).getByText("固定记忆卡片摘要")).toBeVisible();
    expect(within(memorySection).getByText("标签：固定标签")).toBeVisible();
    expect(within(memorySection).getByText("版本 3")).toBeVisible();

    const team = screen.getByRole("region", { name: "协作者团队" });
    expect(within(team).getByText("核对成膜添加剂独立证据")).toBeVisible();
    expect(within(team).getByText("含硫添加剂更稳定")).toBeVisible();
    expect(within(team).getByText(/独立结论已写入共享任务/)).toBeVisible();
  });
});
