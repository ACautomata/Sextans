import { describe, expect, it } from "vitest";
import { loadConformerSamples } from "../../test/conformer-fixture";
import {
  FREE_VIEW_DATA_REF_KINDS,
  createFreeViewDataResolver,
  normalizeDataRef,
  parseDataRef,
  type FreeViewTaskDataSources,
} from "./data";

function sources(
  overrides: Partial<FreeViewTaskDataSources> = {},
): FreeViewTaskDataSources {
  return {
    sessionId: "s1",
    tenantId: "t1",
    reviews: [
      {
        toolCallId: "call-1",
        toolName: "search_compounds",
        mcpServer: "compound",
        status: "success",
        output: { ok: true, items: [{ name: "碳酸乙烯酯", molecular_weight: 88.06 }] },
      },
      {
        toolCallId: "call-running",
        toolName: "compute_properties",
        mcpServer: "properties",
        status: "running",
      },
      {
        toolCallId: "call-error",
        toolName: "compute_properties",
        mcpServer: "properties",
        status: "error",
        output: { ok: false },
      },
    ],
    artifacts: [
      {
        id: "art-1",
        tenant_id: "t1",
        session_id: "s1",
        artifact_type: "molecule_candidates",
        title: "候选分子",
        summary: "已排序",
        payload: { candidates: [{ molecule_id: "M-001" }] },
        object_key: "tenant/t1/session/s1/artifact/art-1.json",
        status: "pending_review",
        revision: 2,
        refs: ["art-1"],
        validation_state: "verified",
        validation_report: { passed: true },
      },
      {
        id: "art-other-session",
        tenant_id: "t1",
        session_id: "s2",
        artifact_type: "molecule_candidates",
        title: "其他任务",
        summary: "",
        payload: {},
        status: "pending_review",
        revision: 1,
        refs: [],
      },
      {
        id: "art-other-tenant",
        tenant_id: "t2",
        session_id: "s1",
        artifact_type: "molecule_candidates",
        title: "其他租户",
        summary: "",
        payload: {},
        status: "pending_review",
        revision: 1,
        refs: [],
      },
    ],
    hotNote: {
      session_id: "s1",
      ok: true,
      version: 2,
      note: {
        revision_id: "rev-1",
        tenant_id: "t1",
        session_id: "s1",
        version: 2,
        content: { goal: "验证低温配方", hotspots: ["离子电导率"] },
        content_sha256: "a".repeat(64),
        created_at: "2026-01-01T00:00:00Z",
      },
    },
    teamBoard: {
      tasks: [{ id: "task-1", title: "核对证据", status: "completed" }],
      messages: [{ id: "msg-1", content: "已完成核对" }],
    },
    rawArchiveRecords: [
      {
        kind: "tool.result",
        payload: {
          tool_call_id: "call-archive",
          tool_name: "compute_properties",
          status: "success",
          output: { ok: true, properties: { logp: 1.24 } },
        },
      },
      {
        kind: "tool.result",
        payload: {
          tool_call_id: "call-archive-error",
          tool_name: "compute_properties",
          status: "error",
          output: { ok: false },
        },
      },
    ],
    ...overrides,
  };
}

describe("free view data reference format", () => {
  it("supports query records, artifacts, hot notes and team boards", () => {
    expect([...FREE_VIEW_DATA_REF_KINDS]).toEqual([
      "query_record",
      "artifact",
      "hot_note",
      "team_board",
    ]);
    expect(parseDataRef("query_record:call-1")).toEqual({
      ref: "query_record:call-1",
      kind: "query_record",
      recordId: "call-1",
    });
    expect(parseDataRef(" artifact:0190f000-0000-7000-8000-000000000001 ")?.recordId).toBe(
      "0190f000-0000-7000-8000-000000000001",
    );
    expect(parseDataRef("hot_note:s1")?.kind).toBe("hot_note");
    expect(parseDataRef("team_board:s1")?.kind).toBe("team_board");
  });

  it.each([
    "",
    "query_record",
    "query_record:",
    ":call-1",
    "unknown:x",
    "query_record:call 1",
    "query_record:call\n1",
    `query_record:${"a".repeat(201)}`,
    `x${"a".repeat(256)}`,
    "Query_Record:q1",
  ])("rejects malformed reference %j", (ref) => {
    expect(parseDataRef(ref)).toBeNull();
  });

  it("keeps the existing normalizeDataRef constraints", () => {
    expect(normalizeDataRef([" artifact:art-1 ", "artifact:art-1", "hot_note:s1"])).toEqual([
      "artifact:art-1",
      "hot_note:s1",
    ]);
    expect(normalizeDataRef(Array.from({ length: 9 }, (_, i) => `artifact:a${i}`))).toBeNull();
    expect(normalizeDataRef(`artifact:${"a".repeat(257)}`)).toBeNull();
  });
});

describe("authoritative task data resolver", () => {
  it("resolves a query record from task reviews", () => {
    const resolution = createFreeViewDataResolver(sources())(["query_record:call-1"]);
    expect(resolution.ok).toBe(true);
    expect(resolution.data).toEqual({
      refs: ["query_record:call-1"],
      records: [
        {
          ref: "query_record:call-1",
          kind: "query_record",
          id: "call-1",
          data: {
            tool_call_id: "call-1",
            tool_name: "search_compounds",
            service: "compound",
            output: { ok: true, items: [{ name: "碳酸乙烯酯", molecular_weight: 88.06 }] },
          },
        },
      ],
    });
  });

  it("falls back to archived tool results for query records after refresh", () => {
    const resolution = createFreeViewDataResolver(sources({ reviews: [] }))([
      "query_record:call-archive",
    ]);
    expect(resolution.ok).toBe(true);
    const data = resolution.data as { records: Array<{ data: Record<string, unknown> }> };
    expect(data.records[0].data).toEqual({
      tool_call_id: "call-archive",
      tool_name: "compute_properties",
      service: "",
      output: { ok: true, properties: { logp: 1.24 } },
    });
  });

  it("resolves an artifact of the current tenant and task without internal storage keys", () => {
    const resolution = createFreeViewDataResolver(sources())(["artifact:art-1"]);
    expect(resolution.ok).toBe(true);
    const data = resolution.data as {
      records: Array<{ data: Record<string, unknown> }>;
    };
    expect(data.records[0].data).toEqual({
      id: "art-1",
      artifact_type: "molecule_candidates",
      title: "候选分子",
      summary: "已排序",
      payload: { candidates: [{ molecule_id: "M-001" }] },
      status: "pending_review",
      revision: 2,
      refs: ["art-1"],
      validation_state: "verified",
      validation_report: { passed: true },
    });
    expect(JSON.stringify(resolution.data)).not.toContain("object_key");
  });

  it("resolves the current hot note and team board of the task", () => {
    const resolver = createFreeViewDataResolver(sources());
    const note = resolver(["hot_note:s1"]);
    expect(note.ok).toBe(true);
    expect((note.data as { records: Array<{ data: unknown }> }).records[0].data).toEqual({
      session_id: "s1",
      version: 2,
      revision_id: "rev-1",
      content: { goal: "验证低温配方", hotspots: ["离子电导率"] },
      content_sha256: "a".repeat(64),
      created_at: "2026-01-01T00:00:00Z",
    });
    const board = resolver(["team_board:s1"]);
    expect(board.ok).toBe(true);
    expect((board.data as { records: Array<{ data: unknown }> }).records[0].data).toEqual({
      tasks: [{ id: "task-1", title: "核对证据", status: "completed" }],
      messages: [{ id: "msg-1", content: "已完成核对" }],
    });
  });

  it("resolves multiple references in order in one injection", () => {
    const resolver = createFreeViewDataResolver(sources());
    const resolution = resolver([
      "query_record:call-1",
      "artifact:art-1",
      "hot_note:s1",
      "team_board:s1",
    ]);
    expect(resolution.ok).toBe(true);
    const data = resolution.data as {
      refs: string[];
      records: Array<{ ref: string; kind: string }>;
    };
    expect(data.refs).toEqual([
      "query_record:call-1",
      "artifact:art-1",
      "hot_note:s1",
      "team_board:s1",
    ]);
    expect(data.records.map((record) => record.kind)).toEqual([
      "query_record",
      "artifact",
      "hot_note",
      "team_board",
    ]);
  });

  it.each([
    ["missing query record", ["query_record:missing"]],
    ["running query record", ["query_record:call-running"]],
    ["failed query record", ["query_record:call-error"]],
    ["archived error record", ["query_record:call-archive-error"]],
    ["missing artifact", ["artifact:missing"]],
    ["artifact from another task", ["artifact:art-other-session"]],
    ["artifact from another tenant", ["artifact:art-other-tenant"]],
    ["hot note of another task", ["hot_note:s2"]],
    ["team board of another task", ["team_board:s2"]],
    ["malformed reference", ["not-a-ref"]],
    ["unknown reference kind", ["secret:x"]],
    ["one invalid among valid references", ["query_record:call-1", "artifact:missing"]],
  ])("fails closed for %s", (_label, refs) => {
    const resolver = createFreeViewDataResolver(sources());
    expect(resolver(refs)).toEqual({ ok: false, data: null });
  });

  it("fails closed without an active tenant or task", () => {
    expect(
      createFreeViewDataResolver(sources({ sessionId: null }))(["query_record:call-1"]),
    ).toEqual({ ok: false, data: null });
    expect(
      createFreeViewDataResolver(sources({ tenantId: null }))(["query_record:call-1"]),
    ).toEqual({ ok: false, data: null });
    expect(createFreeViewDataResolver(sources({ hotNote: null }))(["hot_note:s1"])).toEqual({
      ok: false,
      data: null,
    });
  });

  it("rejects task-scoped records outside the current session", () => {
    const resolver = createFreeViewDataResolver(
      sources({ sessionId: "s2", tenantId: "t1" }),
    );
    expect(resolver(["hot_note:s1"])).toEqual({ ok: false, data: null });
    expect(resolver(["team_board:s1"])).toEqual({ ok: false, data: null });
    expect(resolver(["artifact:art-1"])).toEqual({ ok: false, data: null });
  });

  it("resolves a real authoritative conformer query record for a 3D view", () => {
    const samples = loadConformerSamples();
    const { ethanol, aspirin } = samples;
    const ethanolConformer = ethanol.results[0].conformer;
    const aspirinConformer = aspirin.results[0].conformer;
    expect(ethanolConformer).not.toBeNull();
    expect(aspirinConformer).not.toBeNull();
    expect(ethanolConformer?.atoms).toHaveLength(9);
    expect(ethanolConformer?.bonds).toHaveLength(8);
    expect(aspirinConformer?.atoms).toHaveLength(21);
    expect(aspirinConformer?.bonds).toHaveLength(21);
    expect(ethanolConformer?.method).toBe("rdkit-etkdg-v3-mmff94");
    expect(ethanolConformer?.seed).toBe(98859589);
    const resolution = createFreeViewDataResolver(
      sources({
        reviews: [
          {
            toolCallId: "call-3d",
            toolName: "compute_properties",
            mcpServer: "properties",
            status: "success",
            output: ethanol,
          },
        ],
      }),
    )(["query_record:call-3d"]);
    expect(resolution.ok).toBe(true);
    const data = resolution.data as {
      records: Array<{ data: { output: typeof ethanol; tool_name: string } }>;
    };
    expect(data.records[0].data.tool_name).toBe("compute_properties");
    expect(data.records[0].data.output).toEqual(ethanol);
  });

  it("unwraps archived tool-result envelopes so refreshed 3D views read conformer data", () => {
    const { ethanol } = loadConformerSamples();
    const envelope = {
      schema_version: "mcp.tool-result.v1",
      data: ethanol,
      declarations: [
        {
          type: "memory.index.suggested",
          reason: "保留可复现的确定性物性计算依据",
          summary: ethanol.summary,
          tags: ["properties", "deterministic"],
          operation: { tool_name: "compute_properties" },
        },
      ],
    };
    const resolution = createFreeViewDataResolver(
      sources({
        reviews: [],
        rawArchiveRecords: [
          {
            kind: "tool.result",
            payload: {
              tool_call_id: "call-3d",
              tool_name: "compute_properties",
              status: "success",
              output: envelope,
            },
          },
        ],
      }),
    )(["query_record:call-3d"]);
    expect(resolution.ok).toBe(true);
    const data = resolution.data as {
      records: Array<{ data: { output: typeof ethanol } }>;
    };
    expect(data.records[0].data.output).toEqual(ethanol);
    expect(data.records[0].data.output.results[0].conformer?.atoms).toHaveLength(9);
  });

  it("never exposes credentials embedded in authoritative records", () => {
    const resolver = createFreeViewDataResolver(
      sources({
        artifacts: [
          {
            ...sources().artifacts[0],
            payload: {
              candidates: [{ molecule_id: "M-001" }],
              authorization: "Bearer secret-token",
              api_key: "sk-secret",
              nested: {
                password: "hunter2",
                access_token: "tok-1",
                refresh_token: "tok-2",
                token: "tok-3",
                secret: "shh",
                cookie: "sid=1",
                ok: true,
              },
            },
          },
        ],
      }),
    );
    const resolution = resolver(["artifact:art-1"]);
    expect(resolution.ok).toBe(true);
    const serialized = JSON.stringify(resolution.data);
    for (const forbidden of ["secret-token", "sk-secret", "hunter2", "tok-1", "tok-2", "tok-3", "shh", "sid=1"]) {
      expect(serialized).not.toContain(forbidden);
    }
    expect(serialized).toContain("M-001");
    expect(serialized).toContain('"ok":true');
  });
});
