import { describe, expect, it } from "vitest";
import type { InterfaceDescriptor } from "@sextans/api-client";
import {
  bindQueryRecordInterfaces,
  isGeneratedInterfaceUsable,
  queryRecordIdsFor,
} from "./query-record";
import type { GeneratedInterfaceRecord } from "./types";

function descriptor(program: string): InterfaceDescriptor {
  return {
    schema_version: "sextans.interface.v1",
    kind: "openui_lang",
    library: "@openuidev/intelligent-ui-library",
    library_version: "0.0.7",
    program,
  };
}

function freeView(program: string, decision: "allow" | "downgrade" | "deny" = "allow") {
  return {
    interfaceId: "call-iface",
    toolCallId: "call-iface",
    descriptor: descriptor(program),
    decision,
    reason: "界面描述符合受控组件与确定性要求",
    archived: true,
  } as GeneratedInterfaceRecord;
}

const SINGLE = `root = Col([view])\nview = HtmlView("<p>ok</p>", "query_record:call-q1", 200, "视图")`;

describe("legacy query record interface binding", () => {
  it("extracts query record ids from archived free view dataRef parameters", () => {
    expect(queryRecordIdsFor(descriptor(SINGLE), true)).toEqual(["call-q1"]);
    const multi = `root = Col([view])\nview = HtmlView("<p>ok</p>", ["query_record:call-q1", "artifact:a1"])`;
    expect(queryRecordIdsFor(descriptor(multi), true)).toEqual(["call-q1"]);
    const duplicated = `root = Col([a, b])\na = HtmlView("<p>a</p>", "query_record:call-q1")\nb = HtmlView("<p>b</p>", "query_record:call-q1")`;
    expect(queryRecordIdsFor(descriptor(duplicated), true)).toEqual(["call-q1"]);
    const other = `root = Col([view])\nview = HtmlView("<p>ok</p>", "hot_note:s1")`;
    expect(queryRecordIdsFor(descriptor(other), true)).toEqual([]);
    const controlled = `root = Col([Table(["名称"], [["候选 A"]])])`;
    expect(queryRecordIdsFor(descriptor(controlled), true)).toEqual([]);
    expect(
      queryRecordIdsFor(
        descriptor(`root = Col([view])\nview = HtmlView("<p>x</p>", "query_record:")`),
        true,
      ),
    ).toEqual([]);
  });

  it("never binds live free views by dataRef or treats them as usable", () => {
    const live = freeView(SINGLE);
    live.archived = false;
    const annotatedLive = freeView(SINGLE);
    annotatedLive.archived = false;
    annotatedLive.descriptor.source_tool_call_ids = ["call-q1"];

    expect(isGeneratedInterfaceUsable(live)).toBe(false);
    expect(isGeneratedInterfaceUsable(annotatedLive)).toBe(false);
    expect(queryRecordIdsFor(live.descriptor)).toEqual([]);
    const binding = bindQueryRecordInterfaces([live]);
    expect(binding.byRecord.size).toBe(0);
    expect(binding.standalone).toEqual([live]);
  });

  it("binds a single-record archived free view and keeps multi-record ones standalone", () => {
    const single = freeView(SINGLE);
    const comparison = freeView(
      `root = Col([view])\nview = HtmlView("<p>ok</p>", ["query_record:call-q1", "query_record:call-q2"])`,
    );
    const artifactOnly = freeView(
      `root = Col([view])\nview = HtmlView("<p>ok</p>", "artifact:art-1")`,
    );
    const binding = bindQueryRecordInterfaces([single, comparison, artifactOnly]);
    expect(binding.byRecord.get("call-q1")?.interfaceId).toBe(single.interfaceId);
    expect(binding.standalone).toEqual([comparison, artifactOnly]);
  });

  it("lets a later interface for the same query record replace the earlier one", () => {
    const first = freeView(SINGLE);
    const second = freeView(SINGLE);
    second.interfaceId = "call-iface-2";
    const binding = bindQueryRecordInterfaces([first, second]);
    expect(binding.byRecord.get("call-q1")?.interfaceId).toBe("call-iface-2");
    expect(binding.standalone).toEqual([]);
  });

  it("only treats allowed and structurally valid archived interfaces as usable", () => {
    expect(isGeneratedInterfaceUsable(freeView(SINGLE))).toBe(true);
    expect(isGeneratedInterfaceUsable(freeView(SINGLE, "downgrade"))).toBe(false);
    expect(isGeneratedInterfaceUsable(freeView(SINGLE, "deny"))).toBe(false);
    expect(
      isGeneratedInterfaceUsable(
        freeView(`root = Col([view])\nview = UnknownView("视图", "query_record:call-q1")`),
      ),
    ).toBe(false);
    expect(
      isGeneratedInterfaceUsable(
        freeView(`root = Col([view])\nview = HtmlView("<div>CCO</div>", "query_record:call-q1")`),
      ),
    ).toBe(false);
  });
});

describe("source_tool_call_ids binding for controlled query records", () => {
  it("extracts ids from source_tool_call_ids before falling back to legacy free view dataRef", () => {
    const controlled = descriptor(`root = Col([Table(["名称"], [["候选 A"]])])`);
    controlled.source_tool_call_ids = ["call-q1", "call-q1", "call-q2"];
    expect(queryRecordIdsFor(controlled)).toEqual(["call-q1", "call-q2"]);

    const annotatedFreeView = descriptor(SINGLE);
    annotatedFreeView.source_tool_call_ids = ["call-q-annotated"];
    expect(queryRecordIdsFor(annotatedFreeView)).toEqual(["call-q-annotated"]);

    const emptyAnnotation = descriptor(SINGLE);
    emptyAnnotation.source_tool_call_ids = [];
    expect(queryRecordIdsFor(emptyAnnotation)).toEqual([]);
    expect(queryRecordIdsFor(emptyAnnotation, true)).toEqual(["call-q1"]);
  });

  it("binds single-source controlled interfaces and keeps multi-source comparisons standalone", () => {
    const single = freeView(`root = Col([Table(["名称"], [["候选 A"]])])`);
    single.archived = undefined;
    single.interfaceId = "call-iface-controlled";
    single.descriptor.source_tool_call_ids = ["call-q1"];
    const comparison = freeView(`root = Col([Table(["名称"], [["候选 A"], ["候选 B"]])])`);
    comparison.archived = undefined;
    comparison.interfaceId = "call-iface-comparison";
    comparison.descriptor.source_tool_call_ids = ["call-q1", "call-q2"];

    const binding = bindQueryRecordInterfaces([single, comparison]);

    expect(binding.byRecord.get("call-q1")?.interfaceId).toBe("call-iface-controlled");
    expect(binding.standalone.map((item) => item.interfaceId)).toEqual([
      "call-iface-comparison",
    ]);
  });
});
