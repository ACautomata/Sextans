import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MessageStream } from "./MessageStream";

const activity = {
  id: "event:1:teammate",
  kind: "teammate" as const,
  actorKind: "teammate" as const,
  actorId: "teammate:tm1",
  title: "协作者回复",
  detail: "协作者独立结论",
  raw: { content: [{ type: "text", text: "协作者独立结论" }] },
  createdAt: "2026-01-01T00:00:00Z",
};

describe("MessageStream unified activity", () => {
  it("renders collaborator activity and streaming without faking main or user messages", () => {
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        activities={[activity]}
        teammateStreaming={{ "teammate:tm2": "仍在检索" }}
      />,
    );
    const stream = screen.getByRole("region", { name: "消息流" });
    expect(within(stream).getByRole("region", { name: "统一事件流" })).toBeInTheDocument();
    expect(within(stream).getByText("协作者回复")).toBeInTheDocument();
    expect(within(stream).getAllByText(/协作者独立结论/).length).toBeGreaterThan(0);
    expect(within(stream).getByText(/协作者 teammate:tm2 正在回复/)).toBeInTheDocument();
    expect(within(stream).queryByText("用户指令")).not.toBeInTheDocument();
    expect(stream.querySelector(".msg-assistant")).toBeNull();
    expect(stream.querySelector(".msg-user")).toBeNull();
  });

  it("keeps the stream populated when only activities exist", () => {
    render(<MessageStream messages={[]} streamingText={null} error={null} activities={[activity]} />);
    expect(screen.queryByText("描述你的研发目标，助手将自动推进并产出结果。")).not.toBeInTheDocument();
  });
});

describe("MessageStream pending confirmations", () => {
  it("hides confirmation actions for read-only users", () => {
    const onResolve = vi.fn();
    render(
      <MessageStream
        messages={[]}
        streamingText={null}
        error={null}
        readOnly
        pendingInterrupt={{
          interruptId: "gate-1", runId: "r1", actorKind: "teammate", actorId: "teammate:tm1",
          version: 2,
          reviews: [{
            tool_call_id: "call-1", tool_name: "search_compounds", mcp_server: "compound",
            input: { query: "additive" }, reason: "批量检索需您确认",
          }],
        }}
        onResolveInterrupt={onResolve}
      />,
    );
    expect(screen.getByText("等待您确认后继续。")).toBeInTheDocument();
    expect(screen.getByText(/协作者 teammate:tm1/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "编辑参数" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "拒绝" })).not.toBeInTheDocument();
  });
});
