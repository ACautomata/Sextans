---
name: 数值建模与实验规划
description: 检索复用历史实验规划报告资产，在代码沙箱中草稿试跑建模脚本并经正式数值求解后提交实验规划报告
bound_tools:
  - Bash
  - solve_model
  - get_run_result
  - search_experiment_planning_reports
  - submit_experiment_planning_report
input_conventions: 草稿 Bash 的 command 为非空命令字符串，timeout 为 1 至 120 的整数秒（默认 60），run_in_background 为布尔值（默认 false）；solve_model 的 code 为定稿 Python 脚本内容字符串（不传草稿路径），params 为对象（默认 {}），resources 可选 cpus、memory_mb、walltime_seconds（默认 600）与 queue，timeout 为前台等待秒数（1 至 120，默认 60），run_in_background 默认 false；get_run_result 只需必填的 run_id；submit_experiment_planning_report 的 report 对象必填 goal、model_rationale、quoted_metrics，可选 parameters、objective_constraints、sections、exploratory_notes（operation_id 与 tool_call_id 由平台覆盖注入，模型无需自行编造）；search_experiment_planning_reports 可选 query、limit（1 至 50，默认 10）、offset（默认 0）与 artifact_id。参数名与物理量单位需自行明确并保持前后一致，所有数值必须为有限值（禁止 NaN 与无穷大）。
output_conventions: Bash 草稿结果带 exploratory 与 kind=draft_smoke 探索性标记，只供探索参考；solve_model 窗口内完成返回 run_status、metrics、result、params、run_id 与 operation_id，转后台返回 pending=true、operation_id、run_id，后台完成后由系统唤醒带回终态结果；search_experiment_planning_reports 返回 items（含历史 artifact_card）与 total；submit_experiment_planning_report 返回 published、artifact_card、report_id 与中文 reason（通过结构预检时即保存提交记录并发布普通产物卡片，published=true 且 artifact_card 为已发布卡片；结构不合规时返回 INVALID_INPUT 错误信封，不保存任何记录）。所有引用正式结果时须同时记录该次调用的 tool_call_id、run_id、实际执行的 params 与 metrics 原值。published=true 后若生成卡片只读数据正文，在后续单独一步调用 generate_interface，source_tool_call_ids 只填本次 submit_experiment_planning_report 的 tool_call_id。
---
# 数值建模与实验规划

## 标准工作流

1. **检索历史资产复用思路**：开始建模前，先调用 `search_experiment_planning_reports` 检索本租户已发布的实验规划报告（可用 `query` 传物理背景关键词、`limit`/`offset` 分页或用 `artifact_id` 精确查询），参考其模型假设、参数范围与实验设计。历史报告来自其他历史会话，只能作为背景参考；本次报告的引用指标应取自当前会话新产生的正式求解结果。定稿前如需再参考历史方案，也可再次检索。
2. **Bash 草稿 smoke（结果仅探索用）**：把物理问题拆成可验证的数学模型假设、参数与量纲，用 `Bash` 在代码沙箱中编写草稿 `.py` 脚本并做 smoke 草稿试跑，验证量纲、接口、数值量级与边界条件。同一研发任务的草稿工作区跨多次 `Bash` 调用保留草稿文件。
3. **前台与后台草稿纪律**：前台 `Bash` 默认 `timeout=60`（范围 1–120 秒），到点直接杀掉草稿命令进程组并内联返回 `stdout`/`stderr`、`timed_out=true` 与退出码；需要跑稍久的草稿诊断时可设 `run_in_background=true`，命令立即返回 `log_path`，稍后用 `Bash`（如 `tail`/`cat`）读取日志。后台草稿有沙箱硬墙钟上限，不会进入等待队列，也绝不会自动唤醒会话，不要空转轮询。
4. **solve_model 正式求解**：草稿 smoke 排错完成后，把定稿脚本整理为独立的代码内容字符串 `code`（不是草稿沙箱文件路径），连同 `params` 与需要时的 `resources.walltime_seconds` 调用 `solve_model` 正式提交求解。`timeout`（默认 60，最大 120 秒）只是前台等待窗口，像 `srun` 前台附加，到点未完成或设置 `run_in_background=true`（类似 `sbatch`）会自动转后台并返回 `pending=true`、`operation_id` 和 `run_id`，**不会判失败也不会杀掉计算**。
5. **等待系统唤醒，绝不轮询**：收到 `pending=true` 时，向用户说明正式计算正在进行即可结束本轮，**等待系统自动通知并唤醒带回最终结果，绝不反复调用 `get_run_result` 轮询**；`get_run_result` 仅供偶尔单次核对状态。正式作业只有在自身 `walltime_seconds` 硬墙钟到期或本身失败时才会以 `timeout`/`failed` 终态结束。
6. **核对正式终态并整理报告**：系统唤醒带回结果后，先检查 `run_status`：只有 `succeeded` 才是成功正式结果（同时 `metrics`/`result` 可用）；`failed` 或 `timeout` 是真实领域终态，应如实阅读 `error_message`/`stdout`/`stderr` 修正模型后重新提交正式求解，不要把「工具调用成功」当成「求解成功」。拿到 `run_status == "succeeded"` 后，整理报告正文：`goal`、`model_rationale`、`parameters`、`quoted_metrics`（`value` 取正式求解 `metrics` 原值，写明指标名、`metric_key`、`unit`），以及来自用户明确要求或经你明确声明依据的 `objective_constraints`（`target`/`tolerance`）与规划 `sections`。需要对照写法时可再次调用 `search_experiment_planning_reports`。
7. **单独一轮正式提交并等待人工确认**：在**单独一轮**（不与 `solve_model` 或任何其他工具同批并行调用）调用 `submit_experiment_planning_report`。`submit_experiment_planning_report` 只做结构预检：字段与数值类型合规时立即保存提交记录并发布普通产物卡片，不再逐条核对运行记录或引用编号；因此提交前请自行核对所填指标、参数与模型依据真实准确。
8. **提交人工确认与落库**：`submit_experiment_planning_report` 会触发 `consequential_publication` 人工确认门。请在触发前向用户用中文说明即将「提交正式实验规划报告候选」供其确认（可修改报告内容后再确认），这与报告落库后工作台中的「确认产物」是前后两层不同防线，不要混为一谈。人工确认前服务端不会收到提交；确认后由服务端做结构预检并保存提交记录与产物卡片，返回 `published=true` 与 `artifact_card`，随后由系统在后台完成落库，无需你重复提交。
9. **发布成功后生成卡片只读数据正文（后续单独一步）**：仅当 `submit_experiment_planning_report` 返回 `published=true` 且带 `artifact_card` 时，在**后续单独一步**（单独一轮）调用 `generate_interface` 生成报告卡片内的只读数据正文；**绝不**与 `submit_experiment_planning_report`、`solve_model` 或任何其他工具同批并行调用，也不构造伪依赖的并行调用。`descriptor.source_tool_call_ids` 只能填本次 `submit_experiment_planning_report` 的 `tool_call_id`（单个编号），不能填 `solve_model`、草稿 `Bash` 或其他工具编号。只把 `artifact_card` 中的目标、模型依据、参数、引用指标数值与单位、目标约束、规划章节等真实数据正文逐字转写到受控组件（如 `Table`、`Card`、`Text`、`Title`），不编造数值、引用或发布状态；产物类型、状态徽标、确认/驳回/编辑按钮与 Word/PDF 导出控件均由原生卡片外壳和控制面导出负责，不要生成或伪造。
10. **被拒或未通过时的处理**：若用户拒绝提交，尊重决定并按用户意见调整；若返回 `INVALID_INPUT`（例如字段缺失、出现旧字段或数值非有限）或 `published=false`，阅读中文 `reason` 与错误详情，修正报告结构后重新在单独一轮提交；绝不篡改指标数值，绝不把探索性试跑结果当作正式求解结果。`published=false`、提交被拒或缺少 `artifact_card` 时不要调用 `generate_interface` 展示已发布正文；生成界面被拒、降级或渲染失败时工作台会自动回退原生卡片正文，无需反复生成。

## 草稿纪律与边界

- `Bash` 返回的结果带 `exploratory=true`、`kind=draft_smoke`，属于**探索性数据**，只能用于建模调试与思路验证。
- **绝不**把 `Bash` 草稿试跑结果当作正式求解结果，也不要把草稿试跑的数值填进实验规划报告的引用指标；正式依据必须来自 `solve_model` 成功运行。
- 沙箱默认断网、非 root、只读系统根目录、无业务凭据：不要在草稿中联网安装依赖、访问内部服务或读取宿主敏感路径；科学计算栈（`numpy`/`scipy`/`sympy`/`pandas`）已在镜像中预装。
- 不要在草稿中遗留不受管理的孤儿进程；后台任务写日志到工作区，避免输出无限增长。
