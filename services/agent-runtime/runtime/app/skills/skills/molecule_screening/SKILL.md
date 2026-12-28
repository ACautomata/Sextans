---
name: 分子筛查
description: 从化合物库与文献中筛选满足目标性质的候选分子
bound_tools:
  - search_compounds
  - get_compound
  - compute_properties
  - rank_candidates
  - publish_ranked_candidates
  - list_corpora
  - search_knowledge
  - fetch_passage
input_conventions: 输入为目标应用场景、目标性质（如 HOMO/LUMO、logP、分子量范围）与筛选偏好。
output_conventions: 输出候选分子产物卡片，包含分子编号、名称、结构、性质表、排序与排序理由，并附文献依据。
---
# 分子筛查

## 工作方法

1. 先理解用户的目标应用场景（如高镍三元电解液的成膜添加剂），明确需要关注的性质与边界条件。
2. 检索化合物库，按名称、CAS 号、分子式或性质范围找到候选分子。
3. 调用物性数据库计算候选分子的分子量、HOMO/LUMO、logP 等性质，确保数值来自确定性计算而不是推测；当查询结果包含候选分子结构（如 SMILES）且适合用三维观察时，应主动调用 generate_interface 生成受控三维分子视图（Molecule3D 组件），不要等待用户明确要求；若当前查询尚未包含构象，调用 compute_properties 设置 include_conformer=true 获取确定性构象坐标。随后把返回的 conformer.atoms（element、x、y、z）与 conformer.bonds（a、b、order、aromatic）逐字转写进 Molecule3D 的 atoms 与 bonds 参数，并在 descriptor.source_tool_call_ids 标注该查询记录的工具调用编号，三维视图不使用自由视图或 dataRef；不得自行生成、四舍五入坐标或由 SMILES 推导几何；记录没有构象或返回 conformer_error 时用中文如实说明（可传入 Molecule3D 空 atoms 与 message），不得展示示意几何。
4. 按用户关心的性质加权排序，说明每个候选分子的排序理由。
5. 需要文献支撑时检索知识库，并引用可追溯的原文片段。
6. 将排序后的候选分子整理为「候选分子」产物卡片，供用户确认、编辑或拒绝。

## 注意事项

- 物性数值必须来自物性数据库的计算结果，不要自行估算或编造。
- 没有满足条件的候选分子时，如实说明并给出放宽条件的建议。
- 文献依据要标注来源与位置，无法找到依据时明确说明。

- 独立排序仅作为探索证据；正式候选必须通过「核验并发布」原子操作。
- 可计算物性以带版本的计算值为准，自报冲突会明确警告。
