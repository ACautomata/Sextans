import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { GeneratedInterfaceRecord } from "./types";
import {
  GENERATED_INTERFACE_FALLBACK_TEXT,
  GeneratedInterface,
} from "./GeneratedInterface";
import { continueAskingFromAction } from "./continue-asking";
import { FREE_VIEW_UNAVAILABLE_TEXT } from "./legacy/HtmlView";

const VALID_PROGRAM =
  'root = Col([title, table])\ntitle = Title("候选分子")\ntable = Table(["名称", "SMILES"], [["候选 A", "CCO"], ["候选 B", "CCN"]])';

function record(
  overrides: Partial<GeneratedInterfaceRecord> = {},
): GeneratedInterfaceRecord {
  return {
    interfaceId: "iface-1",
    toolCallId: "call-1",
    descriptor: {
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      program: VALID_PROGRAM,
    },
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    ...overrides,
  };
}

function descriptorWith(program: string) {
  return { ...record().descriptor, program };
}

describe("GeneratedInterface", () => {
  it("renders a controlled OpenUI table from the interface descriptor", async () => {
    render(<GeneratedInterface record={record()} />);

    expect(await screen.findByText("候选分子")).toBeVisible();
    expect(screen.getByText("候选 A")).toBeVisible();
    expect(screen.getByText("CCO")).toBeVisible();
    expect(screen.getByText("候选 B")).toBeVisible();
    expect(document.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.queryByText(GENERATED_INTERFACE_FALLBACK_TEXT)).not.toBeInTheDocument();
  });

  it("overrides visible English defaults with Chinese copy", async () => {
    const program = 'root = Col([card])\ncard = Flashcard("正面", "背面")';
    render(<GeneratedInterface record={record({ descriptor: descriptorWith(program) })} />);

    expect(await screen.findByText("正面")).toBeVisible();
    expect(screen.getByText("点击翻转")).toBeVisible();
  });

  it.each([
    ["unknown component", 'root = Col([UnknownWidget("x")])'],
    ["missing required argument", "root = Col([Table([])])"],
    ["invalid argument type", 'root = Col([Table("not-columns", [])])'],
    ["query statement", 'got = Query("search", {})\nroot = Col([Text("x")])'],
    ["non deterministic function", "root = Col([Text(@Random(1, 2))])"],
    ["banned term", 'root = Col([Text("本 Agent 的说明")])'],
    ["oversized program", `root = Col([Text("${"甲".repeat(12000)}")])`],
  ])("degrades %s to plain text instead of a blank or broken interface", (_label, program) => {
    const { container } = render(
      <GeneratedInterface record={record({ descriptor: descriptorWith(program) })} />,
    );

    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    expect(
      container.querySelector('[data-generated-interface="fallback"]'),
    ).not.toBeNull();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("rejects an unsupported envelope version", () => {
    render(
      <GeneratedInterface
        record={record({
          descriptor: { ...record().descriptor, library_version: "9.9.9" },
        })}
      />,
    );
    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
  });

  it("shows a downgrade decision as plain text with its business reason", async () => {
    render(
      <GeneratedInterface
        record={record({ decision: "downgrade", reason: "本轮数据不适合完整渲染，已降级为文字说明" })}
      />,
    );

    expect(screen.getByText("本轮数据不适合完整渲染，已降级为文字说明")).toBeVisible();
    expect(screen.queryByText("候选 A")).not.toBeInTheDocument();
    expect(document.querySelector('[data-generated-interface="openui"]')).toBeNull();
  });

  it.each([
    "LLM 认为这次展示需要降级",
    "分类器返回了降级建议",
    "presentation_classifier downgraded this",
    "openui 渲染失败",
  ])("never shows internal or banned wording from a downgrade reason: %s", (reason) => {
    render(
      <GeneratedInterface record={record({ decision: "downgrade", reason })} />,
    );

    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    const text = document.body.textContent ?? "";
    expect(text).not.toContain(reason);
    expect(text.toLowerCase()).not.toMatch(
      /\b(agent|skill|llm|mcp|loop|hitl|copilot|a2ui|copilotkit|htmlview)\b/,
    );
    expect(text).not.toContain("presentation_classifier");
  });

  it("never renders internal rule or code fields as visible copy", () => {
    render(
      <GeneratedInterface
        record={record({
          decision: "downgrade",
          reason: "展示内容已降级为文字说明",
          rule: "presentation_classifier",
          code: "PRESENTATION_DOWNGRADE",
        })}
      />,
    );

    expect(screen.getByText("展示内容已降级为文字说明")).toBeVisible();
    const text = document.body.textContent ?? "";
    expect(text).not.toContain("presentation_classifier");
    expect(text).not.toContain("PRESENTATION_DOWNGRADE");
  });

  it("shows denied interfaces as native fallback with Chinese business reason, never blank or role=alert", () => {
    const { container } = render(
      <GeneratedInterface record={record({ decision: "deny", reason: "自由视图已停用，请使用受控组件" })} />,
    );
    expect(screen.getByText("自由视图已停用，请使用受控组件")).toBeVisible();
    expect(container.querySelector('[data-generated-interface="fallback"]')).not.toBeNull();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("sanitizes technical wording from denied business reasons", () => {
    render(<GeneratedInterface record={record({ decision: "deny", reason: "openui HtmlView forbidden" })} />);
    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    expect(document.body.textContent).not.toContain("HtmlView");
  });

  it("renders native fallback body alongside Chinese reason when fallback is provided", () => {
    render(
      <GeneratedInterface
        record={record({ decision: "deny", reason: "数值与来源查询结果不一致" })}
        fallback={<div>原生只读候选分子表格</div>}
      />,
    );
    expect(screen.getByText("原生只读候选分子表格")).toBeVisible();
    expect(screen.getByText("数值与来源查询结果不一致")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("never mounts iframe or calls resolver for live free-view records even when decision is allow", () => {
    const resolver = vi.fn(() => ({ ok: true as const, data: { secret: "LIVE_SECRET" } }));
    const program = freeViewProgram("<p>实时自由视图内容</p>");
    const { container } = render(
      <GeneratedInterface
        record={record({ descriptor: descriptorWith(program), reason: "放行" })}
        resolveFreeViewData={resolver}
      />,
    );
    expect(resolver).not.toHaveBeenCalled();
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.queryByText("实时自由视图内容")).not.toBeInTheDocument();
    expect(container.textContent).not.toContain("LIVE_SECRET");
    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("renders a free view iframe with sandbox, strict CSP, injected data and resolver dataRef", async () => {
    const resolver = vi.fn().mockReturnValue({ ok: true, data: { value: 7 } });
    const program = freeViewProgram("<div id='root'></div><p>模型内容</p>");
    const { container } = render(
      <GeneratedInterface
        record={record({ archived: true, descriptor: descriptorWith(program) })}
        resolveFreeViewData={resolver}
      />,
    );
    const frame = await waitFor(() => {
      const node = container.querySelector('[data-free-view="frame"]');
      expect(node).not.toBeNull();
      return node as HTMLIFrameElement;
    });
    expect(resolver).toHaveBeenCalledWith(["query_record:q1"]);
    expect(frame.getAttribute("sandbox")).toBe("allow-scripts");
    expect(frame.getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(frame.getAttribute("title")).toBe("分子视图");
    const srcDoc = frame.getAttribute("srcdoc") ?? "";
    expect(srcDoc).toContain("window.__SEXTANS_DATA__={\"value\":7}");
    expect(srcDoc).toContain("default-src 'none'");
    expect(srcDoc).toContain("connect-src 'none'");
    expect(srcDoc).toContain("frame-src 'none'");
    expect(srcDoc).toContain("form-action 'none'");
    expect(srcDoc).toContain("trusted-types sextans-free-view");
    expect(srcDoc).toContain("模型内容");
  });

  it("degrades a free view to plain text when building the guarded document fails", () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    const program = freeViewProgram("<p>模型内容</p>");
    const { container } = render(
      <GeneratedInterface
        record={record({ archived: true, descriptor: descriptorWith(program) })}
        resolveFreeViewData={() => ({ ok: true, data: circular })}
      />,
    );
    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    consoleError.mockRestore();
  });

  it("degrades a free view when the data resolver rejects its reference", () => {
    const program = freeViewProgram("<p>模型内容</p>");
    const { container } = render(
      <GeneratedInterface
        record={record({ archived: true, descriptor: descriptorWith(program) })}
        resolveFreeViewData={() => ({ ok: false, data: null })}
      />,
    );
    expect(screen.getByText(FREE_VIEW_UNAVAILABLE_TEXT)).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it.each([
    ["missing dataRef", 'root = Col([view])\nview = HtmlView("<p>x</p>")'],
    ["empty dataRef array", 'root = Col([view])\nview = HtmlView("<p>x</p>", [])'],
    ["non-pinned external URL", 'root = Col([view])\nview = HtmlView("<script src=\\"https://evil.example/x.js\\"></script>", "query_record:q1")'],
    ["pinned URL with query literal", 'root = Col([view])\nview = HtmlView("<script src=\\"https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js?x=1\\"></script>", "query_record:q1")'],
    ["pinned URL with fragment literal", 'root = Col([view])\nview = HtmlView("<link rel=\\"stylesheet\\" href=\\"https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js#x\\">", "query_record:q1")'],
  ])("degrades archived free view with %s to plain text", (_label, program) => {
    const { container } = render(
      <GeneratedInterface record={record({ archived: true, descriptor: descriptorWith(program) })} />,
    );
    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("turns a controlled @ToAssistant click into an editable native confirmation before sending", async () => {
    const program =
      'root = Col([button])\nbutton = Button("继续提问", @ToAssistant("展开第二项"))';
    const onContinueAsking = vi.fn().mockResolvedValue(true);
    render(
      <GeneratedInterface
        record={record({ descriptor: descriptorWith(program) })}
        onContinueAsking={onContinueAsking}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "继续提问" }));
    const field = await screen.findByLabelText("继续提问内容");
    expect(field).toHaveValue("展开第二项");
    expect(onContinueAsking).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: "展开第二项并对比 logP" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() =>
      expect(onContinueAsking).toHaveBeenCalledWith("展开第二项并对比 logP"),
    );
    await waitFor(() => expect(screen.queryByLabelText("继续提问内容")).not.toBeInTheDocument());
  });

  it("accepts a free view continue-asking message only from its own iframe with its token", async () => {
    const onContinueAsking = vi.fn().mockResolvedValue(true);
    const program = freeViewProgram("<p>模型内容</p>");
    const { container } = render(
      <GeneratedInterface
        record={record({ archived: true, descriptor: descriptorWith(program) })}
        onContinueAsking={onContinueAsking}
        resolveFreeViewData={() => ({ ok: true, data: { refs: ["query_record:q1"], records: [] } })}
      />,
    );
    const frame = await waitFor(() => {
      const node = container.querySelector('[data-free-view="frame"]');
      expect(node).not.toBeNull();
      return node as HTMLIFrameElement;
    });
    const srcDoc = frame.getAttribute("srcdoc") ?? "";
    const tokenMatch = /var TOKEN=("(?:[^"\\]|\\.)*")/.exec(srcDoc);
    expect(tokenMatch).not.toBeNull();
    const token = JSON.parse(tokenMatch?.[1] ?? '""') as string;
    const message = {
      type: "sextans-free-view-continue-asking",
      text: "请对比这两个候选",
      token,
    };
    act(() => {
      window.dispatchEvent(new MessageEvent("message", { source: window, data: message }));
    });
    expect(screen.queryByLabelText("继续提问内容")).not.toBeInTheDocument();
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          source: frame.contentWindow,
          data: { ...message, token: "wrong-token" },
        }),
      );
    });
    expect(screen.queryByLabelText("继续提问内容")).not.toBeInTheDocument();
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", { source: frame.contentWindow, data: message }),
      );
    });
    const field = await screen.findByLabelText("继续提问内容");
    expect(field).toHaveValue("请对比这两个候选");
    expect(onContinueAsking).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(onContinueAsking).toHaveBeenCalledWith("请对比这两个候选"));
  });

  it("disables sending continue-asking when the host has no send path (read-only)", async () => {
    const program =
      'root = Col([button])\nbutton = Button("继续提问", @ToAssistant("展开第二项"))';
    render(<GeneratedInterface record={record({ descriptor: descriptorWith(program) })} />);
    fireEvent.click(await screen.findByRole("button", { name: "继续提问" }));
    expect(await screen.findByLabelText("继续提问内容")).toHaveValue("展开第二项");
    expect(screen.getByRole("button", { name: "发送" })).toBeDisabled();
  });

  it("accepts an @OpenUrl button without navigating or forwarding anything", async () => {
    const program =
      'root = Col([button])\nbutton = Button("打开文档", @OpenUrl("https://example.com"))';
    const onContinueAsking = vi.fn().mockResolvedValue(true);
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    const hrefBefore = window.location.href;
    render(
      <GeneratedInterface
        record={record({ descriptor: descriptorWith(program) })}
        onContinueAsking={onContinueAsking}
      />,
    );
    const button = await screen.findByRole("button", { name: "打开文档" });
    fireEvent.click(button);
    await waitFor(() => expect(button).toBeEnabled());
    expect(openSpy).not.toHaveBeenCalled();
    expect(window.location.href).toBe(hrefBefore);
    expect(onContinueAsking).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("继续提问内容")).not.toBeInTheDocument();
    openSpy.mockRestore();
  });

  it("forwards only the continue-asking action and ignores other action types", () => {
    expect(
      continueAskingFromAction({ type: "continue_conversation", humanFriendlyMessage: "继续" }),
    ).toBe("继续");
    expect(continueAskingFromAction({ type: "open_url", params: { url: "https://x.test" } })).toBeNull();
    expect(continueAskingFromAction({ type: "custom", params: {} })).toBeNull();
    expect(continueAskingFromAction({ type: "continue_conversation", humanFriendlyMessage: "  " })).toBeNull();
    expect(continueAskingFromAction(null)).toBeNull();
  });
});

function freeViewProgram(
  html: string,
  dataRef: string = '"query_record:q1"',
  rest: string = '240, "分子视图"',
): string {
  return `root = Col([view])\nview = HtmlView(${JSON.stringify(html)}, ${dataRef}, ${rest})`;
}


describe("GeneratedInterface source-annotated controlled path", () => {
  it("renders controlled query record tables and citations without free view or host injection", async () => {
    const resolver = vi.fn();
    const annotated = record({
      descriptor: {
        ...record().descriptor,
        source_tool_call_ids: ["call-q1"],
        program:
          'root = Col([table, cite])\n' +
          'table = Table(["名称", "分子量（g/mol）"], [["碳酸乙烯酯", 88.06]])\n' +
          'cite = Quote("碳酸乙烯酯分子量 88.06", "来源：化合物检索")',
      },
    });
    const { container } = render(
      <GeneratedInterface record={annotated} resolveFreeViewData={resolver} />,
    );

    expect(await screen.findByText("碳酸乙烯酯")).toBeVisible();
    expect(screen.getByText("88.06")).toBeVisible();
    expect(screen.getByText(/碳酸乙烯酯分子量 88.06/)).toBeVisible();
    expect(container.querySelector("iframe")).toBeNull();
    expect(resolver).not.toHaveBeenCalled();
    expect(container.innerHTML).not.toContain("window.__SEXTANS_DATA__=");
  });

  it("never injects host dataRef records into an interface carrying source_tool_call_ids", async () => {
    const resolver = vi.fn(() => ({
      ok: true as const,
      data: {
        refs: ["query_record:call-q1"],
        records: [{ ref: "query_record:call-q1", kind: "query_record", id: "call-q1", data: { secret: "HOST_ONLY_VALUE" } }],
      },
    }));
    const annotated = record({
      descriptor: {
        ...descriptorWith(
          `root = Col([view])\nview = HtmlView("<div id='x'></div>", "query_record:call-q1")`,
        ),
        source_tool_call_ids: ["call-q1"],
      },
    });
    render(<GeneratedInterface record={annotated} resolveFreeViewData={resolver} />);

    await waitFor(() => expect(resolver).not.toHaveBeenCalled());
    expect(screen.queryByText(/HOST_ONLY_VALUE/)).toBeNull();
    expect(document.querySelector("iframe")).toBeNull();
    expect(screen.getByText(GENERATED_INTERFACE_FALLBACK_TEXT)).toBeVisible();
  });
});
