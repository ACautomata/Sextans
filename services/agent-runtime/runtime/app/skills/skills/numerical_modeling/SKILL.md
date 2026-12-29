---
name: 数值建模与实验规划
description: 在代码沙箱中编写与试跑数值建模草稿脚本，验证量纲、接口与基础逻辑后进入正式数值求解并等待系统唤醒带回结果
bound_tools:
  - Bash
  - solve_model
  - get_run_result
input_conventions: 草稿 Bash 的 command 为非空命令字符串，timeout 为 1 至 120 的整数秒（默认 60），run_in_background 为布尔值（默认 false）；solve_model 的 code 为定稿 Python 脚本内容字符串（不传草稿路径），params 为对象（默认 {}），resources 可选 cpus、memory_mb、walltime_seconds（默认 600）与 queue，timeout 为前台等待秒数（1 至 120，默认 60），run_in_background 默认 false；get_run_result 只需必填的 run_id。参数名与物理量单位需自行明确并保持前后一致，数值必须为有限值。
output_conventions: Bash 草稿结果带 exploratory 与 kind=draft_smoke 探索性标记，只供探索参考；solve_model 窗口内完成返回 run_status、metrics、result、params、run_id 与 operation_id，转后台返回 pending=true、operation_id、run_id，后台完成后由系统唤醒带回终态结果；所有引用正式结果时须同时记录该次调用的 tool_call_id、run_id 与实际执行的 params。
---
# 数值建模与实验规划

## 工作方法

1. 先把物理问题拆成可验证的数学模型假设、参数与量纲，再用 `Bash` 在代码沙箱中写草稿 `.py` 脚本并做 smoke 草稿试跑。
2. 同一研发任务的草稿工作区跨多次 `Bash` 调用保留草稿文件，可以反复编辑脚本、修正报错、验证小算例的数值量级与边界条件。
3. 前台 `Bash` 默认 `timeout=60`（范围 1–120 秒），到点会直接杀掉草稿命令进程组并内联返回已产出的 `stdout`/`stderr`、`timed_out=true` 与退出码；据此缩小算例或修正死循环，不要指望超时后继续后台计算。
4. 需要跑稍久的草稿诊断时可设 `run_in_background=true`：命令立即返回 `log_path`，输出持续写入工作区日志；稍后用 `Bash`（如 `tail`/`cat`）读取日志判断进度。后台草稿有沙箱硬墙钟上限，不会进入等待队列，也绝不会自动唤醒会话，不要空转轮询。
5. 草稿 smoke 排错完成后，把定稿脚本整理为独立的代码内容字符串 `code`（不是草稿沙箱文件路径），连同 `params`（以及需要时的 `resources.walltime_seconds`）调用 `solve_model` 正式提交求解。
6. `solve_model` 像 `srun` 前台附加：`timeout`（默认 60，最大 120 秒）只是前台等待窗口，到点未完成会自动转后台并返回 `pending=true`、`operation_id` 和 `run_id`，**不会判失败也不会杀掉计算**；需要立即后台提交（类似 `sbatch`）时可设 `run_in_background=true`。
7. 收到 `pending=true` 时，向用户说明正式计算正在进行即可结束本轮，**等待系统自动通知并带回最终结果，绝不反复调用 `get_run_result` 轮询**；`get_run_result` 仅供偶尔单次核对状态。正式作业只有在自身 `walltime_seconds` 硬墙钟到期或本身失败时才会以 `timeout`/`failed` 终态结束。
8. 系统唤醒带回结果后，先检查 `run_status`：只有 `succeeded` 才是成功正式结果（同时 `metrics`/`result` 可用）；`failed` 或 `timeout` 是真实领域终态，应如实阅读 `error_message`/`stdout`/`stderr` 修正模型后重新提交，不要把「工具调用成功」当成「求解成功」。
9. 每次引用正式求解结果时，记录该次求解的 `tool_call_id`、`run_id` 与实际执行的 `params`（以及报告用到的 `metrics` 原值）；后续核验或提交实验规划报告时，正式 `run_refs` 只能引用这些本会话成功的正式求解记录，**在单独一轮**提交、不与 `solve_model` 并行。

## 草稿纪律与边界

- `Bash` 返回的结果带 `exploratory=true`、`kind=draft_smoke`，属于**探索性数据**，只能用于建模调试与思路验证。
- **绝不**把 `Bash` 草稿试跑结果当作正式求解结果，也绝不把草稿 `Bash` 的调用标识填进实验规划报告的正式 `run_refs`；正式依据必须来自 `solve_model` 成功运行。
- 沙箱默认断网、非 root、只读系统根目录、无业务凭据：不要在草稿中联网安装依赖、访问内部服务或读取宿主敏感路径；科学计算栈（`numpy`/`scipy`/`sympy`/`pandas`）已在镜像中预装。
- 不要在草稿中遗留不受管理的孤儿进程；后台任务写日志到工作区，避免输出无限增长。
