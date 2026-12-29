import { describe, expect, it } from "vitest";
import { queryLabel, serviceLabel } from "./domain";
import { mcpServerForTool, toolLabel } from "./toolNames";

describe("numerical planning MCP tool Chinese labels (#198)", () => {
  const expectedTools: Array<[string, string, string]> = [
    ["solve_model", "数值计算求解", "numerics"],
    ["get_run_result", "数值计算结果查询", "numerics"],
    ["submit_experiment_planning_report", "提交实验规划报告", "planning"],
    ["validate_experiment_planning_report", "核验实验规划方案", "planning"],
    ["search_experiment_planning_reports", "检索历史实验规划报告", "planning"],
  ];

  it("maps all five new MCP tools in both label maps without technical codes", () => {
    for (const [tool, label, server] of expectedTools) {
      expect(toolLabel(tool)).toBe(label);
      expect(queryLabel(tool)).toBe(label);
      expect(mcpServerForTool(tool)).toBe(server);
      expect(label).not.toMatch(/[A-Za-z]/);
      expect(label).not.toContain("MCP");
    }
  });

  it("keeps draft Bash label and maps service labels to Chinese", () => {
    expect(toolLabel("Bash")).toBe("草稿试跑");
    expect(queryLabel("Bash")).toBe("草稿试跑");
    expect(mcpServerForTool("Bash")).toBe("sandbox-bash");
    expect(serviceLabel("numerics")).toBe("数值计算");
    expect(serviceLabel("planning")).toBe("实验规划");
    expect(serviceLabel("sandbox-bash")).toBe("代码沙箱");
  });
});
