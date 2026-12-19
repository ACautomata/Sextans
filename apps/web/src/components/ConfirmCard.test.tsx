import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ConfirmCard } from "./ConfirmCard";

function makeInterrupt() {
  return {
    interruptId: "gate-1",
    runId: "run-1",
    reviews: [
      {
        tool_call_id: "call-1",
        tool_name: "compute_properties",
        mcp_server: "properties",
        input: { smiles: ["C", "CC"], properties: ["mw"] },
        reason: "批量计算大量分子的物性，超出常规查询范围，需您确认",
      },
    ],
  };
}

describe("ConfirmCard", () => {
  it("renders the review gate in domain language", () => {
    render(<ConfirmCard interrupt={makeInterrupt()} onResolve={vi.fn()} />);
    expect(screen.getByText("自动审核 · 需您确认")).toBeTruthy();
    expect(screen.getByText("物性数据库计算")).toBeTruthy();
    expect(
      screen.getByText("批量计算大量分子的物性，超出常规查询范围，需您确认"),
    ).toBeTruthy();
  });

  it("calls onResolve with confirm and reject", () => {
    const onResolve = vi.fn();
    render(<ConfirmCard interrupt={makeInterrupt()} onResolve={onResolve} />);
    fireEvent.click(screen.getByText("确认"));
    expect(onResolve).toHaveBeenCalledWith("confirm");
    fireEvent.click(screen.getByText("拒绝"));
    expect(onResolve).toHaveBeenCalledWith("reject");
  });

  it("edits parameters and submits parsed args", () => {
    const onResolve = vi.fn();
    render(<ConfirmCard interrupt={makeInterrupt()} onResolve={onResolve} />);
    fireEvent.click(screen.getByText("编辑参数"));
    const textarea = screen.getByLabelText("查询参数") as HTMLTextAreaElement;
    fireEvent.change(textarea, {
      target: { value: '{"smiles": ["C"], "properties": ["mw"]}' },
    });
    fireEvent.click(screen.getByText("提交修改"));
    expect(onResolve).toHaveBeenCalledWith("edit", { smiles: ["C"], properties: ["mw"] });
  });

  it("rejects invalid edited parameters", () => {
    const onResolve = vi.fn();
    render(<ConfirmCard interrupt={makeInterrupt()} onResolve={onResolve} />);
    fireEvent.click(screen.getByText("编辑参数"));
    fireEvent.change(screen.getByLabelText("查询参数"), { target: { value: "{bad json" } });
    fireEvent.click(screen.getByText("提交修改"));
    expect(screen.getByText("参数格式有误，请检查后重试")).toBeTruthy();
    expect(onResolve).not.toHaveBeenCalled();
  });
});
