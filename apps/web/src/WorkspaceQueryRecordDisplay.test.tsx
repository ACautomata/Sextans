import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ApiClient,
  InterfaceDescriptor,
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

function descriptor(program: string): InterfaceDescriptor {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
}

function freeViewDescriptor(refs: string | string[], html: string): InterfaceDescriptor {
  const program = `root = Col([view])\nview = HtmlView(${JSON.stringify(html)}, ${JSON.stringify(refs)}, 260, "查询结果视图")`;
  return descriptor(program);
}

function interfaceEventData(descriptorValue: InterfaceDescriptor, overrides: Record<string, unknown> = {}) {
  return {
    tenant_id: "t1",
    interface_id: "call-iface",
    tool_call_id: "call-iface",
    descriptor: descriptorValue,
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
    ...overrides,
  };
}

function compoundOutput(name: string, requests: { validation?: unknown } = {}) {
  return {
    ok: true,
    schema_version: "1",
    items: [
      {
        compound_id: "c1",
        name,
        cas_number: "96-49-1",
        smiles: "C1COC(=O)O1",
        molecular_formula: "C3H4O3",
        molecular_weight: 88.06,
      },
    ],
    summary: `检索「${name}」共命中 1 个化合物`,
    ...(requests.validation ? { validation: requests.validation } : {}),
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
  return { ...view, emit, openEventStream };
}

function emitQuery(
  emit: (type: SSEEvent["type"], data: SSEEvent["data"], cursor: string) => void,
  cursorBase: number,
  toolCallId: string,
  toolName: string,
  mcpServer: string,
  output: unknown,
) {
  const base = { tenant_id: "t1", tool_call_id: toolCallId, tool_name: toolName, mcp_server: mcpServer };
  emit("review.decided", {
    ...base,
    input: { query: "碳酸乙烯酯" },
    decision: "allow",
    reason: "常规查询，符合当前任务范围",
    rule: "classifier",
    review_mode: "auto",
  }, `${cursorBase}-0`);
  emit("tool_call.started", { ...base, input: { query: "碳酸乙烯酯" }, review_result: "allow" }, `${cursorBase}-1`);
  emit("tool_call.completed", {
    ...base,
    status: "success",
    output,
    error: null,
    duration_ms: 12,
    review_result: "allow",
  }, `${cursorBase}-2`);
}

const RESULT_VIEW_HTML =
  '<div id="out"></div><script>' +
  'var d=window.__SEXTANS_DATA__;var r=d.records[0].data;' +
  'document.getElementById("out").textContent=r.output.items.map(function(i){return i.name+":"+i.smiles;}).join(",");' +
  "</script>";

const EVIDENCE_VIEW_HTML =
  '<div id="evidence"></div><script>' +
  'var d=window.__SEXTANS_DATA__;var r=d.records[0].data;var list=r.output.passages||[];' +
  'document.getElementById("evidence").textContent=list.map(function(p){' +
  'return p.title+"|"+p.identifier+"|"+(p.locator&&p.locator.section);}).join(";");' +
  "</script>";

function knowledgeOutput() {
  return {
    ok: true,
    schema_version: "1",
    query: "成膜添加剂",
    total: 2,
    passages: [
      {
        passage_id: "p1",
        corpus_id: "c1",
        source_type: "literature",
        title: "高镍三元正极电解液成膜添加剂研究进展",
        authors_or_assignee: "张伟, 李娜",
        year: 2023,
        identifier: "10.1000/sextans.2023.001",
        locator: { page: 3, section: "2 成膜添加剂作用机理" },
        excerpt: "碳酸亚乙烯酯（VC）在正极表面优先氧化，形成致密的正极电解质界面膜。",
        score: 0.82,
      },
      {
        passage_id: "p2",
        corpus_id: "c2",
        source_type: "patent",
        title: "一种高镍三元锂电池电解液及添加剂",
        authors_or_assignee: "宁德时代新能源科技股份有限公司",
        year: 2022,
        identifier: "CN114123456A",
        locator: { section: "实施例 1" },
        excerpt: "电解液包含质量分数为 1% 的碳酸亚乙烯酯。",
        score: 0.64,
      },
    ],
    summary: "检索「成膜添加剂」共命中 2 条文献依据",
  };
}

function injectedData(container: HTMLElement): {
  refs: string[];
  records: Array<{ ref: string; kind: string; id: string; data: Record<string, unknown> }>;
} {
  const frame = container.querySelector('[data-free-view="frame"]') as HTMLIFrameElement | null;
  expect(frame).not.toBeNull();
  const srcdoc = frame?.getAttribute("srcdoc") ?? "";
  const marker = "window.__SEXTANS_DATA__=";
  const start = srcdoc.indexOf(marker);
  expect(start).toBeGreaterThan(-1);
  const end = srcdoc.indexOf(";</script>", start);
  return JSON.parse(srcdoc.slice(start + marker.length, end));
}

const ARCHIVE_STATUS: RawArchiveStatus = {
  record_count: 2,
  archive: "complete",
  prompt_trimmed: false,
  raw_missing: false,
  last_sequence: 2,
  anomaly_count: 0,
};

function archiveRecord(
  id: string,
  sequence: number,
  payload: Record<string, unknown>,
): RawArchiveRecord {
  return {
    id,
    tenant_id: "t1",
    session_id: task.id,
    user_id: user.id,
    run_id: "run-1",
    sequence,
    actor_kind: "main_assistant",
    actor_id: "main",
    role: "assistant",
    kind: "tool.result",
    payload,
    payload_text: JSON.stringify(payload),
    sha256: "a".repeat(64),
    source: "raw_runtime",
    integrity: "complete",
    integrity_verified: true,
    history_completeness: "complete",
    correlation_id: null,
    causation_id: null,
    references: [],
    created_at: "2026-01-01T00:00:00Z",
  };
}

function legacyInterfaceArchiveRecord(
  id: string,
  sequence: number,
  interfaceId: string,
  descriptorValue: InterfaceDescriptor,
): RawArchiveRecord {
  return archiveRecord(id, sequence, {
    tool_call_id: interfaceId,
    tool_name: "generate_interface",
    status: "success",
    output: {
      ok: true,
      interface_id: interfaceId,
      schema_version: "1",
      descriptor: descriptorValue,
      presentation: {
        decision: "allow",
        reason: "界面描述符合受控组件与确定性要求",
        rule: "presentation_rules",
        code: null,
      },
    },
  });
}

beforeEach(() => window.localStorage.clear());

describe("query record generated display", () => {
  it("replays archived legacy free view in place of the heuristic table and keeps native audit states", async () => {
    const output = compoundOutput("碳酸乙烯酯", {
      validation: {
        status: "failed",
        scope: { domain: "compound", covered: ["compound.exists"], limitations: [] },
        violations: [{ code: "v1", message: "结构式与名称不一致" }],
      },
    });
    const archive = {
      status: ARCHIVE_STATUS,
      records: [
        legacyInterfaceArchiveRecord(
          "r-iface-1",
          1,
          "call-iface",
          freeViewDescriptor("query_record:call-q1", RESULT_VIEW_HTML),
        ),
      ],
    };
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(archive),
    });
    await act(async () => {
      emitQuery(emit, 30, "call-q1", "search_compounds", "compound", output);
    });
    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-q1"]');
      expect(node).not.toBeNull();
      expect(node?.getAttribute("data-query-record-display")).toBe("generated");
      return node;
    })) as HTMLElement;
    const frame = record.querySelector('[data-free-view="frame"]') as HTMLIFrameElement;
    expect(frame).not.toBeNull();
    expect(frame.getAttribute("srcdoc")).toContain('"ref":"query_record:call-q1"');
    expect(frame.getAttribute("srcdoc")).toContain('"name":"碳酸乙烯酯"');
    expect(record.querySelector(".result-table")).toBeNull();
    expect(within(record).queryByText("结果")).toBeNull();

    expect(screen.getByText("自动审核")).toBeVisible();
    expect(screen.getByText("已放行")).toBeVisible();
    expect(screen.getByText("领域服务返回成功，领域核验未通过")).toBeVisible();
    expect(screen.getAllByText(/结构式与名称不一致/).length).toBeGreaterThan(0);
    expect(container.querySelector('[data-query-record="call-iface"]')).toBeNull();
  });

  it("never mounts a live HtmlView free view or injects data on the new path", async () => {
    const { emit, container } = await openWorkspace();
    const output = compoundOutput("碳酸乙烯酯");
    await act(async () => {
      emitQuery(emit, 31, "call-q1", "search_compounds", "compound", output);
      emit(
        "interface.generated",
        interfaceEventData(freeViewDescriptor("query_record:call-q1", RESULT_VIEW_HTML)),
        "31-3",
      );
    });
    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-q1"]');
      expect(node).not.toBeNull();
      expect(node?.getAttribute("data-query-record-display")).toBe("heuristic");
      return node;
    })) as HTMLElement;
    expect(container.querySelector("iframe")).toBeNull();
    expect(record.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(container.innerHTML).not.toContain("window.__SEXTANS_DATA__=");
    expect((window as unknown as Record<string, unknown>).__SEXTANS_DATA__).toBeUndefined();
    expect(screen.getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(
      within(record)
        .getAllByRole("button", { expanded: false })
        .find((button) => button.textContent?.includes("化合物检索"))!,
    );
    expect(within(record).getByText("碳酸乙烯酯")).toBeVisible();
  });

  it("binds each archived generated interface to its own query record without cross-talk", async () => {
    const archive = {
      status: ARCHIVE_STATUS,
      records: [
        legacyInterfaceArchiveRecord(
          "r-iface-1",
          1,
          "call-iface-1",
          freeViewDescriptor("query_record:call-q1", RESULT_VIEW_HTML),
        ),
        legacyInterfaceArchiveRecord(
          "r-iface-2",
          2,
          "call-iface-2",
          freeViewDescriptor("query_record:call-q2", RESULT_VIEW_HTML),
        ),
      ],
    };
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(archive),
    });
    await act(async () => {
      emitQuery(emit, 40, "call-q1", "search_compounds", "compound", compoundOutput("候选甲"));
      emitQuery(emit, 41, "call-q2", "search_compounds", "compound", compoundOutput("候选乙"));
    });
    await waitFor(() =>
      expect(container.querySelectorAll('[data-query-record-display="generated"]')).toHaveLength(2),
    );
    const first = container.querySelector('[data-query-record="call-q1"]') as HTMLElement;
    const second = container.querySelector('[data-query-record="call-q2"]') as HTMLElement;
    const firstFrame = first.querySelector('[data-free-view="frame"]') as HTMLIFrameElement;
    const secondFrame = second.querySelector('[data-free-view="frame"]') as HTMLIFrameElement;
    expect(firstFrame.getAttribute("srcdoc")).toContain('"id":"call-q1"');
    expect(firstFrame.getAttribute("srcdoc")).toContain('"name":"候选甲"');
    expect(firstFrame.getAttribute("srcdoc")).not.toContain("call-q2");
    expect(secondFrame.getAttribute("srcdoc")).toContain('"id":"call-q2"');
    expect(secondFrame.getAttribute("srcdoc")).toContain('"name":"候选乙"');
  });

  it("replays literature evidence item by item from archived dataRef without inlining it", async () => {
    const output = knowledgeOutput();
    const archive = {
      status: ARCHIVE_STATUS,
      records: [
        legacyInterfaceArchiveRecord(
          "r-iface-k1",
          1,
          "call-iface",
          freeViewDescriptor("query_record:call-k1", EVIDENCE_VIEW_HTML),
        ),
      ],
    };
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(archive),
    });
    await act(async () => {
      emitQuery(emit, 50, "call-k1", "search_knowledge", "knowledge", output);
    });
    await waitFor(() =>
      expect(
        container.querySelector('[data-query-record="call-k1"] [data-free-view="frame"]'),
      ).not.toBeNull(),
    );
    const injected = injectedData(container);
    expect(injected).toEqual({
      refs: ["query_record:call-k1"],
      records: [
        {
          ref: "query_record:call-k1",
          kind: "query_record",
          id: "call-k1",
          data: {
            tool_call_id: "call-k1",
            tool_name: "search_knowledge",
            service: "knowledge",
            output,
          },
        },
      ],
    });
    const srcdoc =
      container
        .querySelector('[data-query-record="call-k1"] [data-free-view="frame"]')
        ?.getAttribute("srcdoc") ?? "";
    const modelHtml = srcdoc.slice(srcdoc.indexOf('<div id="evidence">'));
    expect(modelHtml).toContain("window.__SEXTANS_DATA__");
    for (const literal of [
      "高镍三元正极电解液成膜添加剂研究进展",
      "10.1000/sextans.2023.001",
      "CN114123456A",
      "碳酸亚乙烯酯（VC）在正极表面优先氧化",
    ]) {
      expect(modelHtml).not.toContain(literal);
    }
    const record = container.querySelector('[data-query-record="call-k1"]') as HTMLElement;
    expect(record.getAttribute("data-query-record-display")).toBe("generated");
    expect(within(record).queryByText("文献依据")).toBeNull();
  });

  it("falls back to the heuristic result table when the generated interface is downgraded", async () => {
    const { emit, container } = await openWorkspace();
    await act(async () => {
      emitQuery(emit, 60, "call-q1", "search_compounds", "compound", compoundOutput("碳酸乙烯酯"));
      emit(
        "interface.generated",
        interfaceEventData(freeViewDescriptor("query_record:call-q1", RESULT_VIEW_HTML), {
          decision: "downgrade",
          reason: "本轮展示不适合完整渲染，已降级为文字说明",
          rule: "presentation_classifier",
        }),
        "60-3",
      );
    });
    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-q1"]');
      expect(node).not.toBeNull();
      return node;
    })) as HTMLElement;
    expect(record.getAttribute("data-query-record-display")).toBe("heuristic");
    expect(screen.getByText("本轮展示不适合完整渲染，已降级为文字说明")).toBeVisible();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
    const toggle = within(record)
      .getAllByRole("button", { expanded: false })
      .find((button) => button.textContent?.includes("化合物检索"));
    fireEvent.click(toggle!);
    expect(within(record).getByText("结果")).toBeVisible();
    expect(within(record).getByText("碳酸乙烯酯")).toBeVisible();
    expect(within(record).getByText("C1COC(=O)O1")).toBeVisible();
  });

  it("falls back to heuristic evidence when a generated interface is invalid or inlines data", async () => {
    const { emit, container } = await openWorkspace();
    const output = knowledgeOutput();
    const invalidProgram =
      'root = Col([view])\nview = UnknownView("文献依据", "query_record:call-k1")';
    await act(async () => {
      emitQuery(emit, 70, "call-k1", "search_knowledge", "knowledge", output);
      emit(
        "interface.generated",
        interfaceEventData(descriptor(invalidProgram)),
        "70-3",
      );
    });
    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-k1"]');
      expect(node).not.toBeNull();
      return node;
    })) as HTMLElement;
    expect(record.getAttribute("data-query-record-display")).toBe("heuristic");
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.getByText("此界面暂不可用，已降级为文字说明。")).toBeVisible();
    fireEvent.click(
      within(record)
        .getAllByRole("button", { expanded: false })
        .find((button) => button.textContent?.includes("知识库检索"))!,
    );
    expect(within(record).getByText("文献依据")).toBeVisible();
    expect(within(record).getByText("高镍三元正极电解液成膜添加剂研究进展")).toBeVisible();
    expect(within(record).getByText("10.1000/sextans.2023.001")).toBeVisible();
    expect(within(record).getByText("第 3 页")).toBeVisible();
    expect(within(record).getByText("一种高镍三元锂电池电解液及添加剂")).toBeVisible();
    expect(within(record).getByText("CN114123456A")).toBeVisible();
  });

  it("degrades a free view that inlines data to the authoritative heuristic evidence", async () => {
    const { emit, container } = await openWorkspace();
    const inlined = freeViewDescriptor(
      "query_record:call-k2",
      "<div>CCO</div><p>模型补写：另一条文献</p>",
    );
    await act(async () => {
      emitQuery(emit, 71, "call-k2", "search_knowledge", "knowledge", knowledgeOutput());
      emit("interface.generated", interfaceEventData(inlined), "71-3");
    });
    const fallbackRecord = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-k2"]');
      expect(node).not.toBeNull();
      return node;
    })) as HTMLElement;
    expect(fallbackRecord.getAttribute("data-query-record-display")).toBe("heuristic");
    expect(container.querySelector("iframe")).toBeNull();
    expect(container.querySelector('[data-generated-interface="openui"]')).toBeNull();
    fireEvent.click(
      within(fallbackRecord)
        .getAllByRole("button", { expanded: false })
        .find((button) => button.textContent?.includes("知识库检索"))!,
    );
    expect(within(fallbackRecord).getByText("高镍三元正极电解液成膜添加剂研究进展")).toBeVisible();
    expect(within(fallbackRecord).queryByText(/模型补写/)).toBeNull();
  });

  it("keeps the heuristic query card when no generated interface exists", async () => {
    const { emit, container } = await openWorkspace();
    await act(async () => {
      emitQuery(emit, 80, "call-q1", "search_compounds", "compound", compoundOutput("碳酸乙烯酯"));
    });
    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-q1"]');
      expect(node).not.toBeNull();
      return node;
    })) as HTMLElement;
    expect(record.getAttribute("data-query-record-display")).toBe("heuristic");
    expect(container.querySelector("[data-generated-interface]")).toBeNull();
    fireEvent.click(
      within(record)
        .getAllByRole("button", { expanded: false })
        .find((button) => button.textContent?.includes("化合物检索"))!,
    );
    expect(within(record).getByText("结果")).toBeVisible();
    expect(within(record).getByText("碳酸乙烯酯")).toBeVisible();
  });

  it("falls back to the heuristic card when interface generation fails or is denied", async () => {
    const { emit, container } = await openWorkspace();
    await act(async () => {
      emitQuery(emit, 81, "call-q1", "search_compounds", "compound", compoundOutput("碳酸乙烯酯"));
      emit(
        "review.decided",
        {
          tenant_id: "t1",
          tool_call_id: "call-iface",
          tool_name: "generate_interface",
          mcp_server: "runtime",
          input: { descriptor: freeViewDescriptor("query_record:call-q1", RESULT_VIEW_HTML) },
          decision: "deny",
          reason: "界面程序包含不允许的内容",
          rule: "presentation_rules",
          review_mode: "auto",
        },
        "81-3",
      );
      emit(
        "tool_call.completed",
        {
          tenant_id: "t1",
          tool_call_id: "call-iface",
          tool_name: "generate_interface",
          status: "error",
          output: { ok: false, error: { code: "DENIED", message: "界面程序包含不允许的内容" } },
          error: { code: "DENIED" },
          duration_ms: 1,
          review_result: "deny",
        },
        "81-4",
      );
    });
    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-q1"]');
      expect(node).not.toBeNull();
      return node;
    })) as HTMLElement;
    expect(record.getAttribute("data-query-record-display")).toBe("heuristic");
    expect(container.querySelector("[data-generated-interface]")).toBeNull();
    expect(screen.getByText("已拒绝")).toBeVisible();
    fireEvent.click(
      within(record)
        .getAllByRole("button", { expanded: false })
        .find((button) => button.textContent?.includes("化合物检索"))!,
    );
    expect(within(record).getByText("碳酸乙烯酯")).toBeVisible();
  });

  it("restores the query record display from the raw archive after a refresh", async () => {
    const output = knowledgeOutput();
    const descriptorValue = freeViewDescriptor(
      "query_record:call-k1",
      EVIDENCE_VIEW_HTML,
    );
    const archive = {
      status: ARCHIVE_STATUS,
      records: [
        archiveRecord("r1", 1, {
          tool_call_id: "call-k1",
          tool_name: "search_knowledge",
          status: "success",
          output,
        }),
        archiveRecord("r2", 2, {
          tool_call_id: "call-iface",
          tool_name: "generate_interface",
          status: "success",
          output: {
            ok: true,
            interface_id: "call-iface",
            schema_version: "1",
            descriptor: descriptorValue,
            presentation: {
              decision: "allow",
              reason: "界面描述符合受控组件与确定性要求",
              rule: "presentation_rules",
              code: null,
            },
          },
        }),
      ],
    };
    const { container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(archive),
    });
    await waitFor(() =>
      expect(container.querySelector('[data-free-view="frame"]')).not.toBeNull(),
    );
    const injected = injectedData(container);
    expect(injected.refs).toEqual(["query_record:call-k1"]);
    expect(injected.records[0].data).toMatchObject({
      tool_call_id: "call-k1",
      tool_name: "search_knowledge",
      output: { passages: output.passages },
    });
    const fetched = container.querySelector('[data-free-view="frame"]') as HTMLIFrameElement;
    expect(fetched).not.toBeNull();
    expect(fetched.getAttribute("srcdoc")).toContain('"ref":"query_record:call-k1"');
    expect(fetched.getAttribute("srcdoc")).toContain('"title":"高镍三元正极电解液成膜添加剂研究进展"');
    expect(container.querySelector('[data-generated-interface="openui"]')).not.toBeNull();
  });
});


describe("controlled query record display via source_tool_call_ids", () => {
  function controlledAnnotatedDescriptor(
    program: string,
    sourceIds: string[],
  ): InterfaceDescriptor {
    return { ...descriptor(program), source_tool_call_ids: sourceIds };
  }

  const CONTROLLED_QUERY_PROGRAM =
    'root = Col([title, table, cite])\n' +
    'title = Title("化合物查询结果")\n' +
    'table = Table(["名称", "分子量（g/mol）"], [["碳酸乙烯酯", 88.06]])\n' +
    'cite = Quote("碳酸乙烯酯分子量 88.06", "来源：化合物检索")';

  it("renders controlled components in the message stream without iframe or dataRef injection", async () => {
    const { emit, container } = await openWorkspace();
    const output = compoundOutput("碳酸乙烯酯", {
      validation: {
        status: "passed",
        scope: { domain: "compound", covered: ["compound.exists"], limitations: [] },
      },
    });
    await act(async () => {
      emitQuery(emit, 90, "call-q1", "search_compounds", "compound", output);
      emit(
        "interface.generated",
        interfaceEventData(
          controlledAnnotatedDescriptor(CONTROLLED_QUERY_PROGRAM, ["call-q1"]),
          {
            rule_tier: "allow",
            rules_version: "sextans-presentation-rules-2026-12-28.v1",
            rules_source: "services/agent-runtime/config/presentation_rules.json",
            source_tool_call_ids: ["call-q1"],
            source: "classifier",
          },
        ),
        "90-3",
      );
    });

    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-q1"]');
      expect(node).not.toBeNull();
      expect(node?.getAttribute("data-query-record-display")).toBe("generated");
      return node;
    })) as HTMLElement;

    expect(await within(record).findByText("化合物查询结果")).toBeVisible();
    expect(within(record).getByText("碳酸乙烯酯")).toBeVisible();
    expect(within(record).getAllByText(/88\.06/).length).toBeGreaterThan(0);
    expect(record.querySelector(".result-table")).toBeNull();
    expect(record.querySelector("iframe")).toBeNull();
    expect(record.innerHTML).not.toContain("window.__SEXTANS_DATA__=");
    expect(screen.getByText("自动审核")).toBeVisible();
    expect(screen.getByText("已放行")).toBeVisible();
    expect(container.textContent ?? "").not.toMatch(
      /\b(Agent|Skill|LLM|MCP|Loop|HITL|Copilot|A2UI)\b/,
    );
  });

  it("renders multi-source comparison interfaces standalone while native cards stay", async () => {
    const { emit, container } = await openWorkspace();
    await act(async () => {
      emitQuery(emit, 91, "call-q1", "search_compounds", "compound", compoundOutput("候选甲"));
      emitQuery(emit, 92, "call-q2", "search_compounds", "compound", compoundOutput("候选乙"));
      emit(
        "interface.generated",
        interfaceEventData(
          controlledAnnotatedDescriptor(
            'root = Col([table])\ntable = Table(["名称", "分子量"], [["候选甲", 88.06], ["候选乙", 90.12]])',
            ["call-q1", "call-q2"],
          ),
          { interface_id: "call-iface-cmp", tool_call_id: "call-iface-cmp" },
        ),
        "92-3",
      );
    });

    await waitFor(() =>
      expect(container.querySelectorAll('[data-generated-interface="openui"]')).toHaveLength(1),
    );
    expect(container.querySelectorAll('[data-query-record-display="heuristic"]')).toHaveLength(2);
    expect(screen.getByText("候选甲")).toBeVisible();
    expect(screen.getByText("候选乙")).toBeVisible();
  });

  it("restores annotated controlled interfaces from archive without source_tool_call_ids loss", async () => {
    const output = compoundOutput("碳酸乙烯酯");
    const descriptorValue = controlledAnnotatedDescriptor(
      CONTROLLED_QUERY_PROGRAM,
      ["call-q1"],
    );
    const archive = {
      status: ARCHIVE_STATUS,
      records: [
        archiveRecord("r1", 1, {
          tool_call_id: "call-q1",
          tool_name: "search_compounds",
          status: "success",
          output,
        }),
        archiveRecord("r2", 2, {
          tool_call_id: "call-iface",
          tool_name: "generate_interface",
          status: "success",
          output: {
            ok: true,
            interface_id: "call-iface",
            schema_version: "1",
            descriptor: descriptorValue,
            presentation: {
              decision: "allow",
              reason: "数值一致",
              rule: "presentation_rules",
              code: null,
              source_tool_call_ids: ["call-q1"],
            },
          },
        }),
      ],
    };
    const { emit, container } = await openWorkspace({
      getRawArchive: vi.fn().mockResolvedValue(archive),
    });
    await act(async () => {
      emitQuery(emit, 95, "call-q1", "search_compounds", "compound", output);
    });

    const record = (await waitFor(() => {
      const node = container.querySelector('[data-query-record="call-q1"]');
      expect(node).not.toBeNull();
      expect(node?.getAttribute("data-query-record-display")).toBe("generated");
      return node;
    })) as HTMLElement;
    expect(await within(record).findByText("化合物查询结果")).toBeVisible();
    expect(record.querySelector("iframe")).toBeNull();
  });
});
