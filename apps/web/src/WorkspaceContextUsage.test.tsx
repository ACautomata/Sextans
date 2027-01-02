import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  CompactionSettings,
  SSEEvent,
  Session,
  User,
} from "@sextans/api-client";
import { Workspace } from "./components/Workspace";

const user: User = {
  id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
};

const task: Session = {
  id: "s1", tenant_id: "t1", user_id: user.id, kind: "research_task",
  title: "当前任务", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  last_message_at: null, run_state: "idle", active_run_id: null,
};

const settings: CompactionSettings = {
  trigger_fraction: 0.7,
  tail_fraction: 0.2,
  default_trigger_fraction: 0.7,
  default_tail_fraction: 0.2,
  output_reserve_tokens: 8000,
  input_budget_tokens: 24000,
  context_window_tokens: 32000,
  updated_at: null,
};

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
    getCompactionSettings: vi.fn().mockResolvedValue(settings),
    saveCompactionSettings: vi.fn().mockImplementation(
      (input: { trigger_fraction: number; tail_fraction: number }) =>
        Promise.resolve({
          ...settings,
          trigger_fraction: input.trigger_fraction,
          tail_fraction: input.tail_fraction,
          updated_at: "2026-01-02T00:00:00Z",
        }),
    ),
    ...overrides,
  } as unknown as ApiClient;
  render(<Workspace api={api} user={user} onLogout={vi.fn()} />);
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
  return { emit, openEventStream, api };
}

function compactionRegion() {
  return screen.getByRole("region", { name: "上下文用量与压缩" });
}

describe("Workspace 上下文用量与压缩", () => {
  it("loads the user's compaction settings and updates the panel from SSE usage events", async () => {
    const { api, emit } = await openWorkspace();
    const region = await screen.findByRole("region", { name: "上下文用量与压缩" });
    await waitFor(() => expect(within(region).getByText("输入预算 24,000")).toBeInTheDocument());
    expect(within(region).getByText("上下文窗口 32,000")).toBeInTheDocument();
    expect(api.getCompactionSettings).toHaveBeenCalledTimes(1);

    act(() => {
      emit(
        "context.usage.updated",
        {
          tokens: 12000,
          input_budget_tokens: 24000,
          trigger_fraction: 0.7,
          tail_fraction: 0.2,
          actor_kind: "main_assistant",
          actor_id: "main",
        },
        "1-0",
      );
    });

    expect(within(compactionRegion()).getByRole("progressbar", { name: "上下文用量" }))
      .toHaveAttribute("aria-valuenow", "12000");
    expect(
      within(compactionRegion()).getByText("上下文用量 12,000（占输入预算 50%）"),
    ).toBeInTheDocument();
    expect(within(compactionRegion()).getByRole("img", { name: "压缩阈值 70%" }).style.left)
      .toBe("70%");
  });

  it("saves edited fractions through the API and echoes the returned settings", async () => {
    const { api } = await openWorkspace();
    const region = await screen.findByRole("region", { name: "上下文用量与压缩" });
    await waitFor(() =>
      expect(within(region).getByRole("spinbutton", { name: "压缩阈值" })).toHaveValue(70),
    );
    fireEvent.change(within(region).getByRole("spinbutton", { name: "压缩阈值" }), {
      target: { value: "55" },
    });
    fireEvent.change(within(region).getByRole("spinbutton", { name: "保留比例" }), {
      target: { value: "15" },
    });
    fireEvent.click(within(region).getByRole("button", { name: "保存" }));

    await waitFor(() =>
      expect(api.saveCompactionSettings).toHaveBeenCalledWith({
        trigger_fraction: 0.55,
        tail_fraction: 0.15,
      }),
    );
    await waitFor(() =>
      expect(within(compactionRegion()).getByRole("img", { name: "压缩阈值 55%" }).style.left)
        .toBe("55%"),
    );
    expect(within(compactionRegion()).getByRole("img", { name: "保留比例 15%" }).style.left)
      .toBe("15%");
    expect(await within(compactionRegion()).findByText("已保存")).toBeInTheDocument();
  });

  it("shows a settings read failure without breaking the workbench", async () => {
    await openWorkspace({
      getCompactionSettings: vi.fn().mockRejectedValue(new Error("boom")),
    });

    await waitFor(() =>
      expect(compactionRegion()).toHaveTextContent("压缩设置暂不可用，请刷新重试"),
    );
  });
});
