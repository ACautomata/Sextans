const TOOL_LABELS: Record<string, string> = {
  search_knowledge: "知识库检索",
  list_corpora: "知识库列表",
  fetch_passage: "文献片段读取",
  search_compounds: "化合物库检索",
  get_compound: "化合物详情",
  compute_properties: "物性数据库计算",
  rank_candidates: "候选分子排序",
  validate_formulation: "配方规则校验",
  find_similar_formulations: "相似配方检索",
  list_templates: "实验模板列表",
  render_experiment_plan: "实验方案渲染",
};

export function toolLabel(toolName: string): string {
  return TOOL_LABELS[toolName] ?? "领域查询";
}
