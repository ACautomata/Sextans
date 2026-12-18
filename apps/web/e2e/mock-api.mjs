// Scripted mock of the control-plane API + SSE stream for Playwright E2E.
// No database, Redis, runtime or MCP services are required: it reproduces the key
// path (login -> streaming reply -> tool call -> auto_review escalate -> confirm ->
// handoff draft/confirm -> downstream session read-only upstream).
import http from "node:http";

const PORT = Number(process.env.MOCK_API_PORT || 8000);
const STAGE_LABELS = { molecule: "分子筛查", formulation: "配方筛查", material: "实验材料编写" };
const NEXT_STAGE = { molecule: "formulation", formulation: "material" };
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
let handoffSeq = 0;

const sessions = new Map();
const messages = new Map();
const artifacts = new Map();
const handoffs = [];
const events = new Map();
const sseClients = new Map();

function createSessionRecord(overrides = {}) {
  const id = overrides.id || `s${++sessionSeq}`;
  const record = {
    id,
    tenant_id: "t1",
    user_id: "u1",
    stage: "molecule",
    title: "高镍三元电解液添加剂筛查",
    status: "active",
    review_mode: "auto",
    run_state: "idle",
    active_run_id: null,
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
  handoffSeq = 0;
  createSessionRecord({ id: "s1" });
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
  });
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
      refs: ["art-2"],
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

function buildDraft(session, instruction) {
  const toStage = NEXT_STAGE[session.stage];
  const isMolecule = session.stage === "molecule";
  const payload = isMolecule
    ? {
        candidates: [
          {
            molecule_id: "M-001",
            smiles: "O=S1(=O)CCCO1",
            name: "1,3-丙烷磺酸内酯",
            properties: { homo_ev: -6.8 },
            rank: 1,
            rationale: "成膜性能好",
          },
          {
            molecule_id: "M-002",
            smiles: "C1=COC(=O)O1",
            name: "碳酸亚乙烯酯",
            properties: { homo_ev: -7.3 },
            rank: 2,
            rationale: "常用成膜添加剂",
          },
        ],
        criteria: { weights: { homo_ev: -1.0 } },
        evidence_refs: ["10.1000/sextans.2023.001"],
      }
    : {
        formulation: {
          components: BASE_COMPONENTS,
          process_params: { temperature_c: 45, water_content_ppm: 12 },
        },
        validation_report: { passed: true, rules_checked: 10, errors: 0, warnings: 0, findings: [] },
        evidence_refs: ["10.1000/sextans.2023.001"],
      };
  const prompt = isMolecule
    ? "基于上游候选分子筛选满足高镍三元电解液要求的配方。"
    : "基于上游候选配方与规则校验报告编写实验材料。";
  const draftArtifacts = (artifacts.get(session.id) || []).map((item) => item.id);
  return {
    id: `h-${++handoffSeq}`,
    handoff_id: `h-${handoffSeq}`,
    tenant_id: "t1",
    from_session_id: session.id,
    to_session_id: null,
    from_stage: session.stage,
    to_stage: toStage,
    instruction: instruction || "",
    prompt,
    payload,
    artifact_refs: draftArtifacts,
    suggested_skills: isMolecule ? ["formulation_screening"] : ["material_writing"],
    redaction_notes: [],
    status: "draft",
    created_by: "u1",
    created_at: now(),
    confirmed_at: null,
    idempotency_key: null,
  };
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
      stage: body.stage || "molecule",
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
      const body = await readBody(req);
      const text = String(body.content || "");
      const message = appendUserMessage(sessionId, text);
      const runId = `run-${message.id}`;
      sendJson(res, 202, { message, run_id: runId });
      if (text.includes("越权")) {
        void runDenyScript(sessionId, runId);
      } else if (session.stage === "molecule" && !session.parent_session_id) {
        void runEscalateScript(sessionId, runId);
      } else {
        void runSimpleReplyScript(sessionId, runId, "已根据交接文档开始配方筛查。");
      }
      return;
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
      if (body.action === "confirm") artifact.status = "approved";
      if (body.action === "reject") artifact.status = "rejected";
      if (body.action === "edit") {
        artifact.status = "approved";
        if (body.payload) artifact.payload = body.payload;
      }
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
      const body = await readBody(req);
      const draft = buildDraft(session, String(body.instruction || ""));
      handoffs.push(draft);
      return sendJson(res, 201, { handoff: draft });
    }
    const confirmMatch = rest.match(/^handoffs\/([^/]+)\/confirm$/);
    if (method === "POST" && confirmMatch) {
      const body = await readBody(req);
      const handoff = handoffs.find((item) => item.handoff_id === confirmMatch[1]);
      if (!handoff) {
        return sendJson(res, 404, { code: "NOT_FOUND", message: "handoff not found" });
      }
      if (handoff.status === "confirmed") {
        return sendJson(res, 200, {
          handoff,
          session: findSession(handoff.to_session_id),
        });
      }
      if (typeof body.prompt === "string") handoff.prompt = body.prompt;
      if (body.payload && typeof body.payload === "object") handoff.payload = body.payload;
      if (Array.isArray(body.artifact_refs)) handoff.artifact_refs = body.artifact_refs;
      if (Array.isArray(body.suggested_skills)) handoff.suggested_skills = body.suggested_skills;
      handoff.status = "confirmed";
      handoff.confirmed_at = now();
      handoff.idempotency_key = req.headers["idempotency-key"] || "idem-mock";
      const failedInit = handoff.instruction.includes("初始化失败");
      const child = createSessionRecord({
        stage: handoff.to_stage,
        title: `${session.title} · ${STAGE_LABELS[handoff.to_stage]}`,
        status: failedInit ? "initializing_failed" : "active",
        depth: session.depth + 1,
        parent_session_id: session.id,
        handoff_id: handoff.handoff_id,
      });
      handoff.to_session_id = child.id;
      session.read_only = true;
      session.updated_at = now();
      if (!failedInit) {
        appendAssistantMessage(child.id, "已根据交接文档开始配方筛查。");
      }
      return sendJson(res, 200, { handoff, session: child });
    }
    if (method === "POST" && rest === "handoff/retry") {
      session.status = "active";
      session.updated_at = now();
      if ((messages.get(sessionId) || []).length === 0) {
        appendAssistantMessage(sessionId, "已根据交接文档开始配方筛查。");
      }
      return sendJson(res, 202, { session });
    }
    if (method === "PATCH" && rest === "review-mode") {
      const body = await readBody(req);
      session.review_mode = body.mode === "manual" ? "manual" : "auto";
      session.updated_at = now();
      return sendJson(res, 200, { session });
    }
    if (method === "POST" && rest === "stop") {
      return sendJson(res, 202, { cancelled: true });
    }
    const resumeMatch = rest.match(/^interrupts\/([^/]+)\/resume$/);
    if (method === "POST" && resumeMatch) {
      const body = await readBody(req);
      const action = ["confirm", "edit", "reject"].includes(body.action) ? body.action : "reject";
      sendJson(res, 202, { run_id: `run-resume-${resumeMatch[1]}` });
      void runResumeScript(sessionId, resumeMatch[1], action, body.args);
      return;
    }
  }

  return sendJson(res, 404, { code: "NOT_FOUND", message: `no mock route for ${method} ${path}` });
});

server.listen(PORT, "127.0.0.1", () => {
  console.log(`mock control-plane listening on http://127.0.0.1:${PORT}`);
});
