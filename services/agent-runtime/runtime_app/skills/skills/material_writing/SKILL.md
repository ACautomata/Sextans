---
name: 实验材料撰写
description: 基于实验模板渲染实验方案与物料清单
bound_tools:
  - list_templates
  - render_experiment_plan
input_conventions: 输入为上游交接的候选配方、工艺参数与实验目的。
output_conventions: 输出实验方案产物卡片，包含章节、步骤与物料清单。
---
# 实验材料撰写

## 工作方法

1. 调用 `list_templates` 列出可用实验模板，选择与实验目的匹配的模板。
2. 整理候选配方、工艺参数与物料清单作为模板参数：`formulation_name`（配方名称）、`components`（`[{ name, role, ratio }]`）、`process_params`、`batch_size_g`（配制批次质量，用于计算物料用量）、`objective`（实验目的）、`evidence_refs`（文献依据）。
3. 调用 `render_experiment_plan(template_id, params)` 渲染实验方案，核对章节、步骤与物料清单是否完整；`template_id` 使用模板名（最新启用版本）或「模板名@版本」。
4. 将渲染结果整理为「实验方案」产物卡片（章节、步骤、物料清单）。

## 注意事项

- 实验方案内容以模板渲染结果为准，不要自行增删关键工艺参数。
- 物料清单中的用量与配比必须与上游候选配方一致。
