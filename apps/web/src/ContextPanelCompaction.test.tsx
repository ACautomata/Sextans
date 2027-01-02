import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError, type CompactionSettings, type Session } from "@sextans/api-client";
import { ContextPanel } from "./components/ContextPanel";
import type { ContextUsage } from "./stream";

const session: Session = {
  id: "s1", tenant_id: "t1", user_id: "u1", kind: "research_task",
  title: "低温配方", status: "active", depth: 0, parent_session_id: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_message_at: null,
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

const usage: ContextUsage = {
  tokens: 12000,
  inputBudgetTokens: 24000,
  triggerFraction: 0.7,
  tailFraction: 0.2,
};

function block() {
  return screen.getByRole("region", { name: "上下文用量与压缩" });
}

describe("ContextPanel 上下文用量与压缩 block", () => {
  it("sits at the top of the context panel with usage bar, trigger line and tail marker", () => {
    render(
      <ContextPanel
        session={session}
        messages={[]}
        contextUsage={usage}
        compactionSettings={settings}
      />,
    );

    const panel = screen.getByRole("complementary", { name: "上下文面板" });
    const firstSection = panel.querySelector("section");
    expect(firstSection?.getAttribute("aria-label")).toBe("上下文用量与压缩");

    const region = block();
    const meter = within(region).getByRole("progressbar", { name: "上下文用量" });
    expect(meter).toHaveAttribute("aria-valuenow", "12000");
    expect(meter).toHaveAttribute("aria-valuemax", "24000");
    expect((meter.querySelector(".ctx-usage-fill") as HTMLElement).style.width).toBe("50%");
    expect(within(region).getByRole("img", { name: "压缩阈值 70%" }).style.left).toBe("70%");
    expect(within(region).getByRole("img", { name: "保留比例 20%" }).style.left).toBe("20%");
    expect(
      within(region).getByText("上下文用量 12,000（占输入预算 50%）"),
    ).toBeInTheDocument();
    expect(within(region).getByText("输入预算 24,000")).toBeInTheDocument();
    expect(within(region).getByText("上下文窗口 32,000")).toBeInTheDocument();
    expect(within(region).getByText("上下文用量与压缩")).toBeInTheDocument();
  });

  it("edits 压缩阈值 and 保留比例, saves both fractions and echoes the result immediately", async () => {
    const onSave = vi.fn(async (input: { trigger_fraction: number; tail_fraction: number }) => ({
      ...settings,
      trigger_fraction: input.trigger_fraction,
      tail_fraction: input.tail_fraction,
      updated_at: "2026-01-02T00:00:00Z",
    }));
    render(
      <ContextPanel
        session={session}
        messages={[]}
        contextUsage={usage}
        compactionSettings={settings}
        onSaveCompactionSettings={onSave}
      />,
    );
    const region = block();
    fireEvent.change(within(region).getByRole("spinbutton", { name: "压缩阈值" }), {
      target: { value: "55" },
    });
    fireEvent.change(within(region).getByRole("spinbutton", { name: "保留比例" }), {
      target: { value: "15" },
    });
    fireEvent.click(within(region).getByRole("button", { name: "保存" }));

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith({ trigger_fraction: 0.55, tail_fraction: 0.15 }),
    );
    await waitFor(() =>
      expect(within(region).getByRole("img", { name: "压缩阈值 55%" }).style.left).toBe("55%"),
    );
    expect(within(region).getByRole("img", { name: "保留比例 15%" }).style.left).toBe("15%");
    expect(await within(region).findByText("已保存")).toBeInTheDocument();
  });

  it("starts the edit form from the user's saved fractions", () => {
    render(
      <ContextPanel
        session={session}
        messages={[]}
        contextUsage={usage}
        compactionSettings={{ ...settings, trigger_fraction: 0.55, tail_fraction: 0.15 }}
        onSaveCompactionSettings={vi.fn()}
      />,
    );
    const region = block();
    expect(within(region).getByRole("spinbutton", { name: "压缩阈值" })).toHaveValue(55);
    expect(within(region).getByRole("spinbutton", { name: "保留比例" })).toHaveValue(15);
    expect(within(region).getByRole("img", { name: "压缩阈值 55%" })).toBeInTheDocument();
    expect(within(region).getByRole("img", { name: "保留比例 15%" })).toBeInTheDocument();
  });

  it.each([
    ["", "20", "压缩阈值必须是数值"],
    ["70", "", "保留比例必须是数值"],
    ["0", "0.2", "压缩阈值必须大于 0"],
    ["150", "20", "压缩阈值必须不超过 100%"],
    ["70", "0", "保留比例必须大于 0"],
    ["70", "101", "保留比例必须不超过 100%"],
    ["70", "70", "保留比例必须小于压缩阈值"],
    ["70", "90", "保留比例必须小于压缩阈值"],
  ])(
    "rejects invalid values inline with a Chinese reason (压缩阈值=%s, 保留比例=%s)",
    async (trigger, tail, reason) => {
      const onSave = vi.fn();
      render(
        <ContextPanel
          session={session}
          messages={[]}
          contextUsage={usage}
          compactionSettings={settings}
          onSaveCompactionSettings={onSave}
        />,
      );
      const region = block();
      fireEvent.change(within(region).getByRole("spinbutton", { name: "压缩阈值" }), {
        target: { value: trigger },
      });
      fireEvent.change(within(region).getByRole("spinbutton", { name: "保留比例" }), {
        target: { value: tail },
      });
      fireEvent.click(within(region).getByRole("button", { name: "保存" }));

      expect(await within(region).findByRole("alert")).toHaveTextContent(reason);
      expect(onSave).not.toHaveBeenCalled();
      expect(within(region).getByRole("img", { name: "压缩阈值 70%" })).toBeInTheDocument();
      expect(within(region).getByRole("img", { name: "保留比例 20%" })).toBeInTheDocument();
    },
  );

  it("shows the Chinese rejection reason returned by the control plane", async () => {
    const onSave = vi.fn().mockRejectedValue(
      new ApiError(400, "INVALID_INPUT", "保留比例必须小于压缩阈值"),
    );
    render(
      <ContextPanel
        session={session}
        messages={[]}
        contextUsage={usage}
        compactionSettings={settings}
        onSaveCompactionSettings={onSave}
      />,
    );
    const region = block();
    fireEvent.change(within(region).getByRole("spinbutton", { name: "压缩阈值" }), {
      target: { value: "60" },
    });
    fireEvent.click(within(region).getByRole("button", { name: "保存" }));

    expect(await within(region).findByRole("alert")).toHaveTextContent(
      "保留比例必须小于压缩阈值",
    );
    expect(within(region).getByRole("img", { name: "压缩阈值 70%" })).toBeInTheDocument();
    expect(screen.queryByText("已保存")).not.toBeInTheDocument();
  });

  it("shows an empty usage state before any model call reports usage", () => {
    render(
      <ContextPanel
        session={session}
        messages={[]}
        contextUsage={null}
        compactionSettings={settings}
      />,
    );
    const region = block();
    expect(within(region).getByRole("progressbar", { name: "上下文用量" })).toHaveAttribute(
      "aria-valuenow",
      "0",
    );
    expect(within(region).getByText("暂无上下文用量")).toBeInTheDocument();
    expect(within(region).getByText("输入预算 24,000")).toBeInTheDocument();
    expect(within(region).queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
  });

  it("shows the settings read failure and a loading state", () => {
    const { rerender } = render(
      <ContextPanel
        session={session}
        messages={[]}
        compactionSettingsError="压缩设置暂不可用，请刷新重试"
      />,
    );
    expect(block()).toHaveTextContent("压缩设置暂不可用，请刷新重试");

    rerender(<ContextPanel session={session} messages={[]} />);
    expect(block()).toHaveTextContent("正在读取压缩设置…");
  });

  it("uses only glossary terms and no internal or framework terms", () => {
    render(
      <ContextPanel
        session={session}
        messages={[]}
        contextUsage={usage}
        compactionSettings={settings}
        onSaveCompactionSettings={vi.fn()}
      />,
    );
    const text = block().textContent ?? "";
    for (const term of ["上下文用量", "输入预算", "上下文压缩", "压缩阈值", "保留比例"]) {
      expect(text).toContain(term);
    }
    expect(text).not.toMatch(/A2UI|Open Generative UI|CopilotKit|HtmlView|Agent|Skill|LLM|MCP|Loop|HITL|Copilot|prompt/i);
    expect(text).not.toMatch(/trigger_fraction|tail_fraction|input_budget_tokens|context_window_tokens/);
  });
});
