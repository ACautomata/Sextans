import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ConfirmCard } from "./ConfirmCard";

function makeInterrupt() {
  return {
    interruptId: "gate-1",
    runId: "run-1",
    actorKind: "main_assistant" as const,
    actorId: "main",
    version: 1,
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
    expect(onResolve).toHaveBeenCalledWith("confirm", { expectedVersion: 1 });
    fireEvent.click(screen.getByText("拒绝"));
    expect(onResolve).toHaveBeenCalledWith("reject", { expectedVersion: 1 });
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
    expect(onResolve).toHaveBeenCalledWith("edit", { args: { smiles: ["C"], properties: ["mw"] }, expectedVersion: 1 });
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

describe("parallel tool confirmations", () => {
  it("submits a distinct argument object for every tool call", () => {
    const onResolve = vi.fn();
    const interrupt = {
      ...makeInterrupt(),
      actorKind: "teammate" as const,
      actorId: "teammate:a",
      reviews: [
        { ...makeInterrupt().reviews[0], tool_call_id: "call-a", input: { smiles: ["C"] } },
        { ...makeInterrupt().reviews[0], tool_call_id: "call-b", input: { smiles: ["CC"] } },
      ],
    };
    render(<ConfirmCard interrupt={interrupt} onResolve={onResolve} />);
    fireEvent.click(screen.getByText("编辑参数"));
    fireEvent.change(screen.getByLabelText("call-a 查询参数"), {
      target: { value: '{"smiles": ["N"]}' },
    });
    fireEvent.change(screen.getByLabelText("call-b 查询参数"), {
      target: { value: '{"smiles": ["O"]}' },
    });
    fireEvent.click(screen.getByText("提交修改"));
    expect(onResolve).toHaveBeenCalledWith("edit", {
      edits: { "call-a": { smiles: ["N"] }, "call-b": { smiles: ["O"] } },
      expectedVersion: 1,
    });
  });
});
