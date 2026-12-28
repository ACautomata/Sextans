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
    memoryIndexes: [
      {
        index_id: "idx-1",
        tenant_id: "t1",
        session_id: "s1",
        version: 2,
        reason: "保存关键确定性核验",
        summary: "主助手摘要",
        tags: ["validation"],
        record_refs: [
          { record_id: "r1", kind: "domain.validation.completed", sequence: 8, sha256: "a".repeat(64), role: "member" },
        ],
        content_sha256: "b".repeat(64),
        user_id: "u1",
        idempotency_key: "key-1",
        actor_kind: "main_assistant",
        actor_id: "main",
        created_at: "2026-01-01T00:00:00Z",
      },
      {
        index_id: "idx-other-session",
        tenant_id: "t1",
        session_id: "s2",
        version: 1,
        reason: "其他任务",
        summary: "不应泄露",
        tags: [],
        record_refs: [],
      },
      {
        index_id: "idx-other-tenant",
        tenant_id: "t2",
        session_id: "s1",
        version: 1,
        reason: "其他租户",
        summary: "不应泄露",
        tags: [],
        record_refs: [],
      },
    ],
    activities: [
      {
        id: "event:1:tool",
        kind: "tool",
        actorKind: "main_assistant",
        actorId: "main",
        title: "查询完成",
        detail: "检索得到 2 条依据",
        raw: { tool_call_id: "call-1", token: "activity-secret" },
        createdAt: "2026-01-01T00:00:01Z",
      },
      {
        id: "event:2:team",
        kind: "team",
        actorKind: "system",
        actorId: "team",
        title: "团队任务更新",
        detail: "核对证据：已完成",
        raw: { task: { id: "task-1" } },
        createdAt: "2026-01-01T00:00:02Z",
      },
    ],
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
  it("supports query records, artifacts, hot notes, team boards and context surfaces", () => {
    expect([...FREE_VIEW_DATA_REF_KINDS]).toEqual([
      "query_record",
      "artifact",
      "hot_note",
      "team_board",
      "memory_index",
      "activity_timeline",
      "review_record",
      "validation_report",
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
    expect(parseDataRef("memory_index:s1")).toEqual({
      ref: "memory_index:s1",
      kind: "memory_index",
      recordId: "s1",
    });
    expect(parseDataRef("activity_timeline:s1")?.kind).toBe("activity_timeline");
    expect(parseDataRef("review_record:s1")?.kind).toBe("review_record");
    expect(parseDataRef("validation_report:s1")?.kind).toBe("validation_report");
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

  it("resolves the current task's memory indexes without internal fields or foreign rows", () => {
    const resolution = createFreeViewDataResolver(sources())(["memory_index:s1"]);
    expect(resolution.ok).toBe(true);
    const data = (resolution.data as { records: Array<{ data: unknown }> }).records[0].data;
    expect(data).toEqual({
      session_id: "s1",
      indexes: [
        {
          index_id: "idx-1",
          version: 2,
          reason: "保存关键确定性核验",
          summary: "主助手摘要",
          tags: ["validation"],
          record_refs: [
            {
              record_id: "r1",
              kind: "domain.validation.completed",
              sequence: 8,
              role: "member",
            },
          ],
          content_sha256: "b".repeat(64),
          actor_kind: "main_assistant",
          actor_id: "main",
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
    });
    expect(JSON.stringify(resolution.data)).not.toContain("key-1");
    expect(JSON.stringify(resolution.data)).not.toContain("u1");
    expect(JSON.stringify(resolution.data)).not.toContain("其他任务");
    expect(JSON.stringify(resolution.data)).not.toContain("其他租户");
  });

  it("resolves the current task's activity timeline without raw event payloads", () => {
    const resolution = createFreeViewDataResolver(sources())(["activity_timeline:s1"]);
    expect(resolution.ok).toBe(true);
    const data = (resolution.data as { records: Array<{ data: unknown }> }).records[0].data;
    expect(data).toEqual({
      session_id: "s1",
      entries: [
        {
          id: "event:1:tool",
          kind: "tool",
          actor_kind: "main_assistant",
          actor_id: "main",
          title: "查询完成",
          detail: "检索得到 2 条依据",
          created_at: "2026-01-01T00:00:01Z",
        },
        {
          id: "event:2:team",
          kind: "team",
          actor_kind: "system",
          actor_id: "team",
          title: "团队任务更新",
          detail: "核对证据：已完成",
          created_at: "2026-01-01T00:00:02Z",
        },
      ],
    });
    expect(JSON.stringify(resolution.data)).not.toContain("activity-secret");
  });

  it("resolves review records from live reviews and archived decisions with credentials stripped", () => {
    const resolution = createFreeViewDataResolver(
      sources({
        reviews: [
          {
            toolCallId: "call-live",
            toolName: "search_compounds",
            mcpServer: "compound",
            status: "success",
            decision: "allow",
            reason: "常规查询",
            rule: "classifier",
            reviewMode: "auto",
            input: { query: "成膜添加剂", token: "input-secret" },
            output: { ok: true, items: [], api_key: "output-secret" },
            durationMs: 12,
          },
        ],
        rawArchiveRecords: [
          {
            kind: "review.decided",
            payload: {
              tool_call_id: "call-archived",
              tool_name: "compute_properties",
              mcp_server: "properties",
              input: { smiles: "CCO" },
              decision: "escalate",
              reason: "需要人工确认",
              rule: "classifier",
              review_mode: "manual",
            },
          },
          {
            kind: "tool.result",
            payload: {
              tool_call_id: "call-archived",
              tool_name: "compute_properties",
              status: "success",
              output: { ok: true, properties: { logp: 1.24 }, secret: "archived-secret" },
              duration_ms: 30,
            },
          },
        ],
      }),
    )(["review_record:s1"]);
    expect(resolution.ok).toBe(true);
    const data = (resolution.data as { records: Array<{ data: { session_id: string; reviews: Array<Record<string, unknown>> } }> })
      .records[0].data;
    expect(data.session_id).toBe("s1");
    expect(data.reviews).toHaveLength(2);
    const archived = data.reviews.find((item) => item.tool_call_id === "call-archived");
    expect(archived).toMatchObject({
      tool_call_id: "call-archived",
      tool_name: "compute_properties",
      service: "properties",
      decision: "escalate",
      reason: "需要人工确认",
      rule: "classifier",
      review_mode: "manual",
      status: "success",
      input: { smiles: "CCO" },
      output: { ok: true, properties: { logp: 1.24 } },
      duration_ms: 30,
    });
    const live = data.reviews.find((item) => item.tool_call_id === "call-live");
    expect(live).toMatchObject({ decision: "allow", reason: "常规查询", duration_ms: 12 });
    const serialized = JSON.stringify(resolution.data);
    for (const secret of ["input-secret", "output-secret", "archived-secret"]) {
      expect(serialized).not.toContain(secret);
    }
  });

  it("resolves validation details from artifacts and query outputs", () => {
    const report = {
      status: "passed",
      scope: { covered: ["valence"] },
      violations: [],
      warnings: ["余量偏低"],
    };
    const resolution = createFreeViewDataResolver(
      sources({
        reviews: [
          {
            toolCallId: "call-val",
            toolName: "validate_formulation",
            mcpServer: "formulation",
            status: "success",
            output: { ok: true, validation: report, token: "val-secret" },
          },
        ],
      }),
    )(["validation_report:s1"]);
    expect(resolution.ok).toBe(true);
    const data = (resolution.data as {
      records: Array<{ data: { session_id: string; artifacts: Array<Record<string, unknown>>; query_records: Array<Record<string, unknown>> } }>;
    }).records[0].data;
    expect(data.session_id).toBe("s1");
    expect(data.artifacts).toEqual([
      {
        id: "art-1",
        artifact_type: "molecule_candidates",
        title: "候选分子",
        validation_state: "verified",
        validation_report: { passed: true },
        status: "pending_review",
        revision: 2,
      },
    ]);
    expect(data.query_records).toEqual([
      {
        tool_call_id: "call-val",
        tool_name: "validate_formulation",
        service: "formulation",
        validation: report,
      },
    ]);
    expect(JSON.stringify(resolution.data)).not.toContain("val-secret");
    expect(JSON.stringify(resolution.data)).not.toContain("其他任务");
  });

  it("recovers validation details from archived tool results after refresh", () => {
    const resolution = createFreeViewDataResolver(
      sources({
        reviews: [],
        artifacts: [],
        rawArchiveRecords: [
          {
            kind: "tool.result",
            payload: {
              tool_call_id: "call-archived-val",
              tool_name: "validate_formulation",
              status: "success",
              output: { ok: true, validation: { status: "failed", violations: ["超量"] } },
            },
          },
        ],
      }),
    )(["validation_report:s1"]);
    expect(resolution.ok).toBe(true);
    const data = (resolution.data as {
      records: Array<{ data: { artifacts: unknown[]; query_records: Array<Record<string, unknown>> } }>;
    }).records[0].data;
    expect(data.artifacts).toEqual([]);
    expect(data.query_records).toEqual([
      {
        tool_call_id: "call-archived-val",
        tool_name: "validate_formulation",
        service: "",
        validation: { status: "failed", violations: ["超量"] },
      },
    ]);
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
    ["memory index of another task", ["memory_index:s2"]],
    ["activity timeline of another task", ["activity_timeline:s2"]],
    ["review record of another task", ["review_record:s2"]],
    ["validation report of another task", ["validation_report:s2"]],
    ["malformed reference", ["not-a-ref"]],
    ["unknown reference kind", ["secret:x"]],
    ["one invalid among valid references", ["query_record:call-1", "artifact:missing"]],
  ])("fails closed for %s", (_label, refs) => {
    const resolver = createFreeViewDataResolver(sources());
    expect(resolver(refs)).toEqual({ ok: false, data: null });
  });

  it("fails closed when the new task-scoped sources are empty", () => {
    expect(
      createFreeViewDataResolver(sources({ memoryIndexes: [] }))(["memory_index:s1"]),
    ).toEqual({ ok: false, data: null });
    expect(
      createFreeViewDataResolver(sources({ reviews: [], rawArchiveRecords: [] }))([
        "review_record:s1",
      ]),
    ).toEqual({ ok: false, data: null });
    expect(
      createFreeViewDataResolver(
        sources({ artifacts: [], reviews: [], rawArchiveRecords: [] }),
      )(["validation_report:s1"]),
    ).toEqual({ ok: false, data: null });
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
    expect(resolver(["memory_index:s1"])).toEqual({ ok: false, data: null });
    expect(resolver(["activity_timeline:s1"])).toEqual({ ok: false, data: null });
    expect(resolver(["review_record:s1"])).toEqual({ ok: false, data: null });
    expect(resolver(["validation_report:s1"])).toEqual({ ok: false, data: null });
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
