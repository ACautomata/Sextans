// Chinese system prompt for generating controlled OpenUI Lang interfaces.
// Generated at build time from the hardened adapter library; the runtime loads
// the committed artifact instead of importing this module.
import "./library";
import { generateSystemPrompt, type PromptOptions } from "@openuidev/lang-core";
import { promptOptions as upstreamPromptOptions } from "@openuidev/intelligent-ui-library";
import { generativeLibrary } from "./library";

export const PROMPT_VERSION = "sextans-openui-prompt-2026-12-27.v1";

const PREAMBLE =
  "你是 Sextans 研发工作台的中文界面生成助手。你根据本轮给出的权威查询记录，为用户问题生成一段 OpenUI Lang 程序（界面描述）。只输出程序本身，不要输出 Markdown 代码围栏、解释或任何前后缀文字。";

const COMMON_RULES = [
  "只输出一个完整的 OpenUI Lang 程序；程序必须定义 root = Col([...])；不要输出 ``` 代码围栏、解释、标题或前后缀文字。",
  "严格只读且确定性：禁止 Query(...) 与 Mutation(...)；禁止 @Random、@Pick、@Shuffle、@Now、@Today 等非确定性函数；只能使用系统提示中列出的组件、函数与动作。",
  "数据权威性：界面里出现的所有数值、单位、结构（SMILES、分子式）、文献标题、作者、年份、标识符（DOI、专利号、规范号）、状态与结论，只能逐字来自本轮查询记录；禁止用你自己的知识补充、修改、四舍五入、换算或编造；查询记录为空或未找到时如实说明未找到，不得补造数据；缺少某个字段时不要猜。",
  "界面可见文字全部使用简体中文业务语言。禁止在可见文案中出现这些词：Agent、Skill、LLM、MCP、Loop、HITL、Copilot、A2UI、Open Generative UI、CopilotKit、HtmlView；不要向用户暴露内部实现或技术术语。",
  "只读交互：按钮只能用于「继续提问」，使用 @ToAssistant(\"……\")；不要使用 @OpenUrl、@Run 或任何写操作；不要生成会修改业务数据的表单。",
  "不得展示或改写审核结论（放行/需您确认/拒绝）、确定性核验通过/失败、原始档案诊断或团队任务状态等审计状态，这些由宿主原生展示；查询记录中的 validation、passed、status 字段只能作为记录数据本身客观引用，不得改写成界面结论。",
  "程序标识符（语句名与变量名）只能使用英文字母、数字和下划线（例如 header、summary、view），不要使用中文变量名；中文只用于可见文案。",
  "字符串只能使用双引号并正确转义内部引号（\\\"）；禁止使用三引号 \"\"\"；不要写多行字符串，换行写成 \\n。",
  "程序长度控制在 12000 字符以内；保持程序简洁，避免重复或冗余组件。",
];

const CONTROLLED_ROUTING_RULES = [
  "数据展示优先使用受控组件：结果表用 Table，对比与图表用 Chart、Card、Row、Col、Text、Title、Badge、List 等受控组件，把本轮查询记录中的数值、名称、SMILES、文献依据逐项准确转写到程序参数中；每个参数必须是字面量字符串或数字，不允许改动数值、单位、精度、标题或文献标识，也不允许把查询记录里没有的值写进程序。",
  "当前只开放受控组件：不要生成自由视图、内嵌 HTML 或脚本；界面中的所有内容都使用受控组件表达。",
  "非数据关键的说明、布局与追问建议可以使用受控组件；按钮只用于「继续提问」。",
];

const CONTROLLED_EXAMPLE =
  "示例（查询记录给出候选分子的名称、SMILES、分子量与 logP）：\n\n" +
  "root = Col([title, note, table])\n" +
  "title = Title(\"候选分子概览\")\n" +
  "note = Text(\"以下数值来自本轮查询记录。\")\n" +
  "table = Table([\"名称\", \"SMILES\", \"分子量\", \"logP\"], [[\"候选 A\", \"CCO\", 46.07, -0.31], [\"候选 B\", \"CCN\", 45.08, -0.20]])";

// Upstream English rules that conflict with the hardened library:
// HtmlView is removed for now, non-deterministic functions were removed, and
// tool-workflow advice does not apply to a read-only display program.
const UPSTREAM_RULE_FILTER = /HtmlView|Random|Pick|Shuffle|Now|Today|working tool/i;

export function buildPromptOptions(): PromptOptions {
  const keptRules = (upstreamPromptOptions.additionalRules ?? []).filter(
    (rule) => !UPSTREAM_RULE_FILTER.test(rule),
  );
  return {
    ...upstreamPromptOptions,
    bindings: false,
    toolCalls: false,
    builtinFunctions: true,
    preamble: PREAMBLE,
    additionalRules: [...keptRules, ...COMMON_RULES, ...CONTROLLED_ROUTING_RULES],
    examples: [CONTROLLED_EXAMPLE],
  };
}

export function buildLibrarySystemPrompt(): string {
  return generateSystemPrompt({
    library: generativeLibrary.toSpec(),
    promptOptions: buildPromptOptions(),
  });
}
