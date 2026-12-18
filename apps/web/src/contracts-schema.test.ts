import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import Ajv2020 from "ajv/dist/2020";
import { describe, expect, it } from "vitest";

const SCHEMA_CANDIDATES = [
  resolve(process.cwd(), "../../packages/contracts/schemas"),
  resolve(process.cwd(), "packages/contracts/schemas"),
];
const SCHEMA_DIR = SCHEMA_CANDIDATES.find((dir) => existsSync(dir)) ?? SCHEMA_CANDIDATES[0];

function loadSchema(name: string): Record<string, unknown> {
  return JSON.parse(readFileSync(resolve(SCHEMA_DIR, name), "utf-8")) as Record<
    string,
    unknown
  >;
}

function validatorFor(name: string) {
  const ajv = new Ajv2020({ strict: false, allErrors: true, validateFormats: false });
  return ajv.compile(loadSchema(name));
}

const sseEventValidator = validatorFor("sse_event.schema.json");
const artifactCardValidator = validatorFor("artifact_card.schema.json");
const artifactCreatedValidator = validatorFor("artifact_created_data.schema.json");
const experimentPlanValidator = validatorFor("experiment_plan_payload.schema.json");
const moleculePayloadValidator = validatorFor("molecule_formulation_payload.schema.json");
const formulationMaterialValidator = validatorFor(
  "formulation_material_payload.schema.json",
);
const formulationCandidatesValidator = validatorFor(
  "formulation_candidates_payload.schema.json",
);

function sseEvent(type: string, data: Record<string, unknown>) {
  return {
    schema_version: "1",
    id: "1-0",
    type,
    session_id: "0190f000-0000-7000-8000-000000000010",
    data,
    created_at: "2026-01-01T00:00:00Z",
  };
}

const REVIEW_DATA = {
  tenant_id: "0190f000-0000-7000-8000-000000000001",
  tool_call_id: "call-1",
  tool_name: "search_compounds",
  mcp_server: "compound",
  input: { query: "成膜添加剂" },
  decision: "allow",
  reason: "常规查询",
  rule: "classifier",
  review_mode: "auto",
};

const MOLECULE_PAYLOAD = {
  candidates: [
    {
      molecule_id: "M-001",
      smiles: "O=S1(=O)CCCO1",
      name: "1,3-丙烷磺酸内酯",
      properties: { homo_ev: -7.1, lumo_ev: 0.4, logp: -0.2 },
      rank: 1,
      rationale: "成膜性能好",
    },
  ],
  criteria: { weights: { homo_ev: -1.0, lumo_ev: 1.0 } },
  evidence_refs: ["P-1"],
};

const FORMULATION_CANDIDATES_PAYLOAD = {
  candidates: [
    {
      name: "高镍三元电解液候选配方 A",
      components: [
        { name: "碳酸乙烯酯", role: "solvent", ratio: 0.3 },
        { name: "六氟磷酸锂", role: "lithium_salt", ratio: 0.2 },
      ],
      process_params: { temperature_c: 45, water_content_ppm: 12 },
      validation_report: {
        passed: true,
        rules_checked: 10,
        errors: 0,
        warnings: 0,
        findings: [],
      },
      rationale: "通过全部硬约束校验",
    },
  ],
};

const FORMULATION_MATERIAL_PAYLOAD = {
  formulation: {
    components: [
      { name: "碳酸乙烯酯", role: "solvent", ratio: 0.3 },
      { name: "六氟磷酸锂", role: "lithium_salt", ratio: 0.2 },
    ],
    process_params: { temperature_c: 45, water_content_ppm: 12 },
  },
  validation_report: { passed: true, rules_checked: 10 },
  evidence_refs: ["P-1"],
};

const EXPERIMENT_PLAN_PAYLOAD = {
  template_id: "electrolyte_preparation",
  template_name: "电解液配制实验方案",
  template_version: 2,
  title: "实验方案：高镍三元电解液候选配方 A",
  objective: "验证候选配方的成膜与循环性能",
  sections: [{ title: "实验目的", content: "验证候选配方的成膜与循环性能" }],
  steps: [
    {
      order: 1,
      title: "原料准备与称量",
      description: "按物料清单称量各组分",
      duration_min: 30,
    },
  ],
  bill_of_materials: [
    { name: "碳酸乙烯酯", role: "溶剂", ratio: 0.3, amount: 30.0, unit: "g", note: "" },
  ],
  params: { formulation_name: "高镍三元电解液候选配方 A", batch_size_g: 100 },
  evidence_refs: ["P-1"],
};

describe("SSE event envelope JSON Schema", () => {
  const events = [
    sseEvent("message.delta", { delta: "你好" }),
    sseEvent("message.completed", {
      run_id: "run-1",
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      role: "assistant",
      content: [{ type: "text", text: "你好" }],
      status: "completed",
    }),
    sseEvent("tool_call.started", {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      tool_call_id: "call-1",
      tool_name: "search_compounds",
      mcp_server: "compound",
      input: { query: "成膜添加剂" },
      review_result: "allow",
    }),
    sseEvent("tool_call.completed", {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      tool_call_id: "call-1",
      tool_name: "search_compounds",
      status: "success",
      output: { ok: true },
      error: null,
      duration_ms: 12,
      review_result: "allow",
    }),
    sseEvent("review.decided", REVIEW_DATA),
    sseEvent("artifact.created", {
      schema_version: "1",
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      artifact_id: "0190f000-0000-7000-8000-000000000099",
      artifact_type: "molecule_candidates",
      title: "候选分子（1 个）",
      summary: "已排序",
      payload: MOLECULE_PAYLOAD,
      refs: ["0190f000-0000-7000-8000-000000000099"],
      tool_call_id: "call-1",
    }),
    sseEvent("skill.activated", {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      skill_id: "molecule_screening",
      name: "分子筛查",
      action: "activated",
      active_skills: ["molecule_screening"],
    }),
    sseEvent("interrupt.requested", {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      run_id: "run-1",
      interrupt_id: "int-1",
      reviews: [
        {
          tool_call_id: "call-1",
          tool_name: "compute_properties",
          mcp_server: "properties",
          input: { smiles: ["CCO"] },
          reason: "需您确认",
        },
      ],
    }),
    sseEvent("interrupt.resolved", {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      interrupt_id: "int-1",
      action: "confirm",
      decisions: [REVIEW_DATA],
    }),
    sseEvent("session.status", {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      run_id: "run-1",
      status: "idle",
    }),
    sseEvent("error", {
      run_id: "run-1",
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      code: "UPSTREAM_UNAVAILABLE",
      message: "该服务暂不可用",
    }),
    sseEvent("run.completed", { run_id: "run-1", status: "completed" }),
  ];

  it.each(events.map((event) => [event.type, event] as const))(
    "accepts %s events",
    (_type, event) => {
      expect(sseEventValidator(event)).toBe(true);
    },
  );

  it("rejects events with missing or unknown types", () => {
    const missing = { ...sseEvent("message.delta", {}), type: undefined };
    expect(sseEventValidator(missing)).toBe(false);
    expect(sseEventValidator(sseEvent("unknown.event", {}))).toBe(false);
    expect(sseEventValidator({ ...sseEvent("message.delta", {}), session_id: 1 })).toBe(
      false,
    );
  });
});

describe("artifact payload JSON Schemas", () => {
  it("validates artifact cards and artifact.created events", () => {
    const card = {
      schema_version: "1",
      artifact_type: "molecule_candidates",
      title: "候选分子（1 个）",
      summary: "已排序",
      payload: MOLECULE_PAYLOAD,
      refs: ["0190f000-0000-7000-8000-000000000099"],
    };
    expect(artifactCardValidator(card)).toBe(true);
    expect(
      artifactCardValidator({ ...card, artifact_type: "unknown_type" }),
    ).toBe(false);

    const created = {
      schema_version: "1",
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      artifact_id: "0190f000-0000-7000-8000-000000000099",
      artifact_type: "experiment_plan",
      title: "实验方案",
      summary: "含章节与步骤",
      payload: EXPERIMENT_PLAN_PAYLOAD,
      refs: ["0190f000-0000-7000-8000-000000000099"],
      tool_call_id: "call-1",
    };
    expect(artifactCreatedValidator(created)).toBe(true);
    expect(artifactCreatedValidator({ ...created, artifact_id: undefined })).toBe(false);
  });

  it("validates typed artifact payloads against contracts schemas", () => {
    expect(moleculePayloadValidator(MOLECULE_PAYLOAD)).toBe(true);
    expect(formulationMaterialValidator(FORMULATION_MATERIAL_PAYLOAD)).toBe(true);
    expect(formulationCandidatesValidator(FORMULATION_CANDIDATES_PAYLOAD)).toBe(true);
    expect(experimentPlanValidator(EXPERIMENT_PLAN_PAYLOAD)).toBe(true);

    expect(
      moleculePayloadValidator({ candidates: [{ smiles: "CCO" }] }),
    ).toBe(false);
    expect(
      experimentPlanValidator({ ...EXPERIMENT_PLAN_PAYLOAD, template_version: 0 }),
    ).toBe(false);
    expect(
      formulationMaterialValidator({
        ...FORMULATION_MATERIAL_PAYLOAD,
        formulation: { components: [{ name: "A", ratio: 0.5 }] },
      }),
    ).toBe(true);
  });
});
