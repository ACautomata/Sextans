// Scripted mock of the control-plane API + SSE stream for Playwright E2E.
// No database, Redis, runtime or MCP services are required: it reproduces the key
// path (login -> streaming reply -> tool call -> auto_review escalate -> confirm ->
// same-session revision plus read-only historical lineage).
import http from "node:http";

const PORT = Number(process.env.MOCK_API_PORT || 8000);
const BASE_COMPONENTS = [
  { name: "碳酸乙烯酯", role: "solvent", ratio: 0.3 },
  { name: "碳酸甲乙酯", role: "solvent", ratio: 0.45 },
  { name: "氟代碳酸乙烯酯", role: "additive", ratio: 0.05 },
  { name: "六氟磷酸锂", role: "lithium_salt", ratio: 0.2 },
];

const now = () => new Date().toISOString();
const user = {
  id: "u1",
  tenant_id: "t1",
  username: "lin",
  display_name: "林工",
  role: "member",
};

let loggedIn = false;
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
    user_id: "u1",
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
  return record;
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
  loggedIn = false;
  eventSeq = 0;
  messageSeq = 0;
  sessionSeq = 1;
  hotNotes.clear();
  createSessionRecord({ id: "s1" });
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
  emit(sessionId, "interrupt.requested", {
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
  });
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "interrupted" });
}

async function runAsyncScript(sessionId, runId, failed = false) {
  const operationId = `operation-${runId}`;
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
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "waiting" });
  emit(sessionId, "run.completed", { run_id: runId, status: "waiting" });
  await delay(900);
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
  sessions.get(sessionId).waiting_for = [];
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
  sessions.get(sessionId).waiting_for = [];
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

async function runSimpleReplyScript(sessionId, runId, text) {
  emit(sessionId, "session.status", { tenant_id: "t1", run_id: runId, status: "running" });
  await delay(40);
  emit(sessionId, "message.delta", { run_id: runId, delta: text });
  await delay(40);
  sessions.get(sessionId).waiting_for = [];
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
  sessions.get(sessionId).waiting_for = [];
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
  if (method === "POST" && path === "/__reset") {
    resetState();
    return sendJson(res, 200, { reset: true });
  }
  if (method === "GET" && path === "/api/auth/me") {
    return sendJson(res, 200, { user: loggedIn ? user : null });
  }
  if (method === "POST" && path === "/api/auth/login") {
    const body = await readBody(req);
    if (!body.username || !body.password) {
      return sendJson(res, 401, { code: "UNAUTHENTICATED", message: "账号或密码错误" });
    }
    loggedIn = true;
    return sendJson(res, 200, { user });
  }
  if (method === "POST" && path === "/api/auth/logout") {
    loggedIn = false;
    return sendJson(res, 204, null);
  }
  if (method === "GET" && path === "/api/sessions/lineage") {
    return sendJson(res, 200, { roots: lineageTree() });
  }
  if (method === "GET" && path === "/api/sessions") {
    return sendJson(res, 200, { sessions: [...sessions.values()] });
  }
  if (method === "POST" && path === "/api/sessions") {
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
    if (method === "GET" && rest === "") {
      return sendJson(res, 200, { session });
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
      const runId = `run-${message.id}`;
      sendJson(res, 202, { message, run_id: runId });
      const validationMode = text.includes("不合法配方") ? "invalid" :
        text.includes("修正后重试") ? "correct" : text.includes("重复发布") ? "correct" :
        text.includes("无规则覆盖") ? "uncovered" : text.includes("伪造") ? "forged" :
        text.includes("篡改") ? "tampered" : null;
      if (validationMode) {
        void runValidationScript(sessionId, runId, validationMode);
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
      sendJson(res, 202, { run_id: `run-resume-${resumeMatch[1]}` });
      if (resumeMatch[1].startsWith("int-127-")) {
        void runValidationResumeScript(sessionId, resumeMatch[1], action);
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
