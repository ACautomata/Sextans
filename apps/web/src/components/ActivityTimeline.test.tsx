import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { ActivityEntry } from "../stream";
import { ActivityTimeline } from "./ActivityTimeline";

function activity(overrides: Partial<ActivityEntry>): ActivityEntry {
  return {
    id: "event:1:team",
    kind: "team",
    actorKind: "main_assistant",
    actorId: "main",
    title: "团队任务更新",
    detail: "调查添加剂 · ready · v2 · 负责 teammate:tm1",
    raw: { task: { id: "task-1", title: "调查添加剂" } },
    createdAt: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

describe("ActivityTimeline", () => {
  it("renders team dynamics with collaborator ownership and collapses raw evidence", () => {
    render(
      <ActivityTimeline
        activities={[
          activity({}),
          activity({
            id: "event:2:teammate", kind: "teammate", actorKind: "teammate",
            actorId: "teammate:tm1", title: "协作者回复", detail: "发现候选 A 更稳定",
            raw: { content: [{ type: "text", text: "发现候选 A 更稳定" }] },
          }),
          activity({
            id: "event:3:failure", kind: "failure", actorKind: "main_assistant",
            actorId: "main", title: "后台操作失败", detail: "领域服务超时",
            raw: { operation_id: "op-1", status: "failed" },
          }),
        ]}
        teammateStreaming={{ "teammate:tm2": "正在整理" }}
      />,
    );
    const timeline = screen.getByRole("region", { name: "统一事件流" });
    expect(within(timeline).getByText("团队任务更新")).toBeInTheDocument();
    expect(within(timeline).getByText("调查添加剂 · ready · v2 · 负责 teammate:tm1")).toBeInTheDocument();
    expect(within(timeline).getByText("协作者回复")).toBeInTheDocument();
    expect(within(timeline).getAllByText(/发现候选 A 更稳定/).length).toBeGreaterThan(0);
    expect(within(timeline).getByText(/协作者 teammate:tm1/)).toBeInTheDocument();
    expect(within(timeline).getByText("后台操作失败")).toBeInTheDocument();
    expect(within(timeline).getByText("领域服务超时")).toBeInTheDocument();
    expect(within(timeline).getByText(/协作者 teammate:tm2 正在回复/)).toBeInTheDocument();
    expect(within(timeline).getByText("正在整理")).toBeInTheDocument();
    const summaries = within(timeline).getAllByText("查看原始依据");
    expect(summaries.length).toBeGreaterThanOrEqual(3);
    expect(within(timeline).getByText(/"operation_id": "op-1"/)).toBeInTheDocument();
    expect(timeline.querySelector(".msg-assistant")).toBeNull();
    expect(timeline.querySelector(".msg-user")).toBeNull();
  });

  it("collapses long details and keeps full text and raw evidence expandable", () => {
    const longText = "很长的过程记录".repeat(60);
    render(
      <ActivityTimeline
        activities={[activity({ id: "event:9:tool", kind: "tool", title: "后台操作完成", detail: longText })]}
        teammateStreaming={{}}
      />,
    );
    const timeline = screen.getByRole("region", { name: "统一事件流" });
    const summary = within(timeline).getByText("展开完整记录与原始依据");
    expect(summary).toBeInTheDocument();
    expect(within(timeline).getByText(longText)).toBeInTheDocument();
    expect(timeline.textContent?.length ?? 0).toBeGreaterThan(300);
  });
});
