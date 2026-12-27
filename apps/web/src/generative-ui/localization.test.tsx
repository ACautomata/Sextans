import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { GeneratedInterfaceRecord } from "./types";
import { GeneratedInterface } from "./GeneratedInterface";

function recordWithProgram(program: string): GeneratedInterfaceRecord {
  return {
    interfaceId: "iface-i18n",
    toolCallId: "call-i18n",
    descriptor: {
      schema_version: "sextans.interface.v1",
      kind: "openui_lang",
      library: "@openuidev/intelligent-ui-library",
      library_version: "0.0.7",
      program,
    },
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
  };
}

async function renderProgram(program: string) {
  const view = render(<GeneratedInterface record={recordWithProgram(program)} />);
  await waitFor(() => {
    expect(view.container.querySelector('[data-generated-interface="openui"], [data-generated-interface="fallback"]')).not.toBeNull();
  });
  return view;
}

describe("generated interface visible copy localization", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders Chinese default placeholders for Select, Input and TextArea", async () => {
    const program = [
      "root = Col([selectBox, inputBox, textAreaBox])",
      'selectBox = Select($choice, ["甲", "乙"], "类别")',
      'inputBox = Input($name, "名称")',
      'textAreaBox = TextArea($notes, "备注")',
    ].join("\n");
    const { container } = await renderProgram(program);

    expect(container.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.getByText("请选择…")).toBeVisible();
    expect(screen.getAllByPlaceholderText("请输入")).toHaveLength(2);
    expect(screen.queryByText(/^Select|^Choose|Select…|Choose…/i)).not.toBeInTheDocument();
  });

  it("renders Chinese timer default label and flashcard hint", async () => {
    const program = [
      "root = Col([timerBox, card])",
      "timerBox = Timer($left)",
      'card = Flashcard("正面中文", "背面中文")',
    ].join("\n");
    const { container } = await renderProgram(program);

    expect(container.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.getByRole("timer", { name: "计时器" })).toBeVisible();
    expect(screen.getByText("点击翻转")).toBeVisible();
    expect(screen.queryByText("Tap to flip")).not.toBeInTheDocument();
  });

  it("renders YouTube with a Chinese default title", async () => {
    const program = 'root = Col([video])\nvideo = YouTube("dQw4w9WgXcQ")';
    const { container } = await renderProgram(program);

    const iframe = container.querySelector("iframe");
    expect(iframe).not.toBeNull();
    expect(iframe?.getAttribute("title")).toBe("视频");
  });

  it("renders Code with Chinese default language and copy feedback", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const program = 'root = Col([snippet])\nsnippet = Code("const answer = 42")';
    const { container } = await renderProgram(program);

    expect(container.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.getByText("代码")).toBeVisible();
    const copyButton = screen.getByRole("button", { name: "复制代码" });
    expect(copyButton).toHaveTextContent("复制");
    expect(screen.queryByText(/^Copy$|^Copied$/)).not.toBeInTheDocument();

    await act(async () => {
      fireEvent.click(copyButton);
    });
    expect(writeText).toHaveBeenCalledWith("const answer = 42");
    expect(await screen.findByRole("button", { name: "已复制" })).toHaveTextContent("已复制");
  });

  it("shows a Chinese failure label when copying is unavailable", async () => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });
    const program = 'root = Col([snippet])\nsnippet = Code("hello()", "ts")';
    await renderProgram(program);

    expect(screen.getByText("ts")).toBeVisible();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    });
    expect(await screen.findByRole("button", { name: "复制失败" })).toHaveTextContent("复制失败");
  });

  it("renders Carousel navigation controls with Chinese labels", async () => {
    const program = [
      "root = Col([rail])",
      'rail = Carousel([Text("第一项"), Text("第二项")])',
    ].join("\n");
    const { container } = await renderProgram(program);

    expect(container.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
    expect(screen.getByRole("button", { name: "上一项" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "下一项" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "可横向滚动内容" })).toBeInTheDocument();
    expect(screen.getByText("第一项")).toBeVisible();
    expect(screen.getByText("第二项")).toBeVisible();
    expect(screen.queryByRole("button", { name: /scroll|previous|next/i })).not.toBeInTheDocument();
  });
});
