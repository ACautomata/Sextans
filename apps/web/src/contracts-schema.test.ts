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
const computePropertiesOutputValidator = validatorFor(
  "compute_properties_output.schema.json",
);
const interfaceDescriptorValidator = validatorFor("interface_descriptor.schema.json");
const interfaceGeneratedValidator = validatorFor("interface_generated_data.schema.json");
const generateInterfaceInputValidator = validatorFor("generate_interface_input.schema.json");
const generateInterfaceOutputValidator = validatorFor("generate_interface_output.schema.json");

const INTERFACE_DESCRIPTOR = {
  schema_version: "sextans.interface.v1",
  kind: "openui_lang",
  library: "@openuidev/intelligent-ui-library",
  library_version: "0.0.7",
  program: 'root = Col([Text("查询结果")])',
};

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
    sseEvent("interface.generated", {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      interface_id: "call-1",
      tool_call_id: "call-1",
      descriptor: INTERFACE_DESCRIPTOR,
      decision: "allow",
      reason: "界面描述符合受控组件与确定性要求",
      rule: "presentation_rules",
      code: null,
    }),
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

describe("molecule properties compute output schema", () => {
  const output = {
    schema_version: "1",
    ok: true,
    results: [
      {
        smiles: "CCO",
        valid: true,
        molecular_formula: "C2H6O",
        molecular_weight: 46.07,
        properties: { molecular_weight: 46.07 },
        conformer: {
          method: "rdkit-etkdg-v3-mmff94",
          seed: 98859589,
          units: "angstrom",
          atoms: [
            { element: "C", x: -0.8595, y: 0.0479, z: -0.277 },
            { element: "O", x: 0.4357, y: 0.2314, z: 0.4864 },
          ],
          bonds: [{ a: 0, b: 1, order: 1.0, aromatic: false }],
        },
        conformer_error: null,
        error: null,
        error_code: null,
      },
      {
        smiles: "not-a-smiles",
        valid: false,
        molecular_formula: null,
        molecular_weight: null,
        properties: {},
        conformer: null,
        conformer_error: null,
        error: "无法识别的字符：n",
        error_code: "invalid_smiles",
      },
    ],
    valid_count: 1,
    invalid_count: 1,
    summary: "共计算 2 个分子，成功 1 个，无效 1 个",
  };

  it("accepts conformer coordinates and structured invalid-SMILES errors", () => {
    expect(computePropertiesOutputValidator(output)).toBe(true);
  });

  it("rejects malformed conformer atoms and unknown error codes", () => {
    expect(
      computePropertiesOutputValidator({
        ...output,
        results: [{ ...output.results[0], conformer: { method: "x", seed: 1, atoms: [] } }],
      }),
    ).toBe(false);
    expect(
      computePropertiesOutputValidator({
        ...output,
        results: [{ ...output.results[1], error_code: "unknown" }],
      }),
    ).toBe(false);
  });
});

describe("generated interface contracts", () => {
  it("validates the versioned interface descriptor envelope", () => {
    expect(interfaceDescriptorValidator(INTERFACE_DESCRIPTOR)).toBe(true);
    expect(
      interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, surface: "hot_note" }),
    ).toBe(true);
    expect(
      interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, surface: "activity_timeline" }),
    ).toBe(true);
    expect(interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, surface: "sidebar" })).toBe(
      false,
    );
    expect(interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, extra: true })).toBe(false);
    expect(interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, program: "" })).toBe(false);
    expect(
      interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, program: "x".repeat(12001) }),
    ).toBe(false);
    expect(
      interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, source_tool_call_ids: ["call-q1", "call-q2"] }),
    ).toBe(true);
    expect(
      interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, source_tool_call_ids: "call-q1" }),
    ).toBe(false);
    expect(
      interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, schema_version: "v9" }),
    ).toBe(true);
    expect(interfaceDescriptorValidator({ kind: "openui_lang" })).toBe(false);
  });

  it("validates interface.generated data and the tool input/output envelope", () => {
    const eventData = {
      tenant_id: "0190f000-0000-7000-8000-000000000001",
      interface_id: "call-1",
      tool_call_id: "call-1",
      descriptor: INTERFACE_DESCRIPTOR,
      decision: "downgrade",
      reason: "已降级为文字说明",
      rule: "presentation_classifier",
      code: null,
    };
    expect(interfaceGeneratedValidator(eventData)).toBe(true);
    expect(
      interfaceGeneratedValidator({ ...eventData, decision: "blocked" }),
    ).toBe(false);
    expect(
      interfaceGeneratedValidator({ ...eventData, descriptor: undefined }),
    ).toBe(false);

    expect(
      generateInterfaceInputValidator({ descriptor: INTERFACE_DESCRIPTOR }),
    ).toBe(true);
    expect(generateInterfaceInputValidator({ descriptor: INTERFACE_DESCRIPTOR, extra: 1 })).toBe(
      false,
    );
    expect(generateInterfaceInputValidator({})).toBe(false);
    expect(
      generateInterfaceInputValidator({
        descriptor: { ...INTERFACE_DESCRIPTOR, surface: "message" },
      }),
    ).toBe(true);
    expect(
      generateInterfaceInputValidator({
        descriptor: { ...INTERFACE_DESCRIPTOR, dataRef: "query_record:q1" },
      }),
    ).toBe(false);
    const legacyFreeViewProgram =
      'root = Col([view])\nview = HtmlView("<p>x</p>", "query_record:q1")';
    expect(
      interfaceDescriptorValidator({ ...INTERFACE_DESCRIPTOR, program: legacyFreeViewProgram }),
    ).toBe(true);
    expect(
      generateInterfaceInputValidator({
        descriptor: { ...INTERFACE_DESCRIPTOR, program: legacyFreeViewProgram },
      }),
    ).toBe(true);

    const output = {
      ok: true,
      interface_id: "call-1",
      schema_version: "1",
      descriptor: INTERFACE_DESCRIPTOR,
      presentation: {
        decision: "allow",
        reason: "界面描述符合受控组件与确定性要求",
        rule: "presentation_rules",
        code: null,
      },
    };
    expect(generateInterfaceOutputValidator(output)).toBe(true);
    expect(
      generateInterfaceOutputValidator({ ...output, presentation: { decision: "skip" } }),
    ).toBe(false);

    const presentationAudit = {
      decision: "deny",
      reason: "界面数值与来源查询记录不一致",
      rule: "presentation_classifier",
      code: null,
      rule_tier: "hard_deny",
      rules_version: "sextans-presentation-rules-2026-12-28.v1",
      rules_source: "services/agent-runtime/config/presentation_rules.json",
      source_tool_call_ids: ["call-q1"],
      source: "classifier",
      classifier: "presentation-model",
    };
    expect(
      generateInterfaceOutputValidator({
        ...output,
        descriptor: { ...INTERFACE_DESCRIPTOR, source_tool_call_ids: ["call-q1"] },
        presentation: presentationAudit,
      }),
    ).toBe(true);
    expect(
      interfaceGeneratedValidator({
        ...eventData,
        decision: "deny",
        descriptor: { ...INTERFACE_DESCRIPTOR, source_tool_call_ids: ["call-q1"] },
        rule_tier: "hard_deny",
        rules_version: "sextans-presentation-rules-2026-12-28.v1",
        rules_source: "services/agent-runtime/config/presentation_rules.json",
        source_tool_call_ids: ["call-q1"],
        source: "classifier",
        classifier: "presentation-model",
      }),
    ).toBe(true);
    expect(
      generateInterfaceOutputValidator({
        ...output,
        presentation: { ...presentationAudit, rule_tier: 5 },
      }),
    ).toBe(false);
  });
});
