import { describe, expect, it } from "vitest";
import {
  descriptorSurface,
  isInterfaceSurface,
  surfaceBindingMatched,
} from "./surface";

const descriptor = {
  schema_version: "sextans.interface.v1",
  kind: "openui_lang",
  library: "@openuidev/intelligent-ui-library",
  library_version: "0.0.7",
  program: 'root = Col([Text("说明")])',
};

describe("generated interface surfaces", () => {
  it("defaults missing or unknown surfaces to the message stream", () => {
    expect(descriptorSurface(descriptor)).toBe("message");
    expect(descriptorSurface({ ...descriptor, surface: "hot_note" })).toBe("hot_note");
    expect(descriptorSurface({ ...descriptor, surface: "sidebar" as never })).toBe("message");
    expect(isInterfaceSurface("validation_detail")).toBe(true);
    expect(isInterfaceSurface("validation")).toBe(false);
  });

  it("binds every detail surface to its task-scoped authoritative record kind", () => {
    expect(surfaceBindingMatched("message", [], "s1")).toBe(true);
    expect(surfaceBindingMatched("hot_note", ["hot_note:s1"], "s1")).toBe(true);
    expect(surfaceBindingMatched("hot_note", ["hot_note:s2"], "s1")).toBe(false);
    expect(surfaceBindingMatched("hot_note", ["team_board:s1"], "s1")).toBe(false);
    expect(surfaceBindingMatched("memory_index", ["memory_index:s1"], "s1")).toBe(true);
    expect(surfaceBindingMatched("activity_timeline", ["activity_timeline:s1"], "s1")).toBe(true);
    expect(surfaceBindingMatched("team_board", ["team_board:s1"], "s1")).toBe(true);
    expect(surfaceBindingMatched("review_detail", ["review_record:s1"], "s1")).toBe(true);
    expect(surfaceBindingMatched("validation_detail", ["validation_report:s1"], "s1")).toBe(true);
    expect(
      surfaceBindingMatched("validation_detail", ["artifact:a1", "validation_report:s1"], "s1"),
    ).toBe(true);
    expect(surfaceBindingMatched("hot_note", ["hot_note:s1"], null)).toBe(false);
  });
});
