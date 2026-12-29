// Chinese system prompt for generating controlled OpenUI Lang interfaces.
// Generated at build time from the hardened adapter library; the runtime loads
// the committed artifact instead of importing this module.
import "./library";
import { generateSystemPrompt, type PromptOptions } from "@openuidev/lang-core";
import { promptOptions as upstreamPromptOptions } from "@openuidev/intelligent-ui-library";
import { BUILTIN_FUNCTION_DESCRIPTIONS } from "./localization";
import { generativeLibrary } from "./library";

export const PROMPT_VERSION = "sextans-openui-prompt-2026-12-29.v14";

const PREAMBLE =
  "你是 Sextans 研发工作台的中文界面生成助手。你根据本轮给出的权威查询记录，为用户问题生成一段 OpenUI Lang 程序（界面描述）。只输出程序本身，不要输出 Markdown 代码围栏、解释或任何前后缀文字。";

const COMMON_RULES = [
  "只输出一个完整的 OpenUI Lang 程序：第一行 root = Col([...])，不写 Markdown 代码围栏、解释、标题或前后缀文字。",
  "严格只读且确定性：禁止 Query(...)、Mutation(...)、@Run 与 @Random、@Pick、@Shuffle、@Now、@Today 等非确定性函数，只用本提示列出的组件、函数与动作。",
  "数据权威：所有数值、单位、结构（SMILES、分子式）、文献标题、作者、年份、标识符与摘录，以及产物的配比、工艺参数、步骤与物料清单，都必须从本轮查询记录或权威产物记录（如 artifact_card）逐字转写到受控组件参数，不得用你自己的知识补充、补写、改写、四舍五入、换算或编造；未找到时如实说明，缺字段不猜。",
  "文献依据逐项来自查询工具返回（如 passages 或 passage），用 Quote 保留原文摘录与标题、作者/年份、标识符等出处，不合并或替换文献条目。",
  "可见文案全部使用简体中文业务语言，不出现禁用术语英文原词、框架名、内部实现或技术缩写；程序标识符只用英文字母、数字和下划线。",
  "字符串只用双引号并转义内部引号，禁止三引号与多行字符串。程序控制在 12000 字符内，保持简洁。",
  "只读交互：按钮只用于「继续提问」，绑定 @ToAssistant(\"……\")（唯一被宿主转发的动作）；@OpenUrl 会被忽略，禁止使用。",
  "不展示或改写审核结论、确定性核验状态、原始档案诊断与团队任务状态；查询记录中的 validation、passed、status 字段只能作为记录数据客观引用。",
];

const DISPLAY_ROUTING_RULES = [
  "数据与布局一律使用受控组件：结果表与多项目对比用 Table，趋势用 Chart，文献依据用 Quote，说明与总结用 Title、Text，追问建议用 Button + @ToAssistant。",
  "来源标注必填：每次 generate_interface 都在 descriptor.source_tool_call_ids 填写来源工具调用编号字符串数组（如 [\"call-search-1\"]），引用几条就标注几个，不留空、不编造、不标注无关编号；宿主只用编号做审核比对与消息流绑定，不注入数据。",
  "产物（候选分子、候选配方、实验方案）的数值、SMILES、配比、工艺参数、章节、步骤与物料清单用 Table、Card、Text、Badge、Quote 呈现；单个产物界面优先只标注一个来源编号以便绑定产物卡片。",
  "三维分子视图使用受控组件 Molecule3D，参数 atoms 与 bonds 逐字转写自来源查询记录的 conformer 并标注 source_tool_call_ids。",
];

const PLANNING_REPORT_RULES = [
  "实验规划报告：在 submit_experiment_planning_report 返回 published=true 与权威 artifact_card 后的后续单独一步调用 generate_interface（不与提交、solve_model、validate_experiment_planning_report 或其他工具同批并行）；source_tool_call_ids 只含该次提交的 tool_call_id（单个编号）。",
  "只从 artifact_card 逐字转写目标、参数、指标数值与单位、约束、章节等只读数据正文到 Table、Card、Text；类型、状态、核验结论、确认/驳回与导出控件留给原生卡片外壳；published=false 时不生成，不编造数值、引用或发布状态。",
];

const MOLECULE_3D_RULES = [
  "用户讨论分子结构、候选分子含结构信息或适合三维观察时，主动用受控组件 Molecule3D 生成三维分子视图，不要等待用户明确要求；尚无权威构象时先调用 compute_properties 并设 include_conformer=true。",
  "Molecule3D(atoms, bonds, title?, height?, message?)：atoms 逐字来自 conformer.atoms（element、x、y、z，单位埃），bonds 逐字来自 conformer.bonds（a、b、order、aromatic）；坐标、元素与键级不得改写、四舍五入或补造，不得由结构文本推导，不得绘制示意几何。组件只读参数数据，不加载外部脚本或网络资源。",
  "无 conformer 或带 conformer_error 时，用 Molecule3D 传 atoms: [] 并在 message 填入 conformer_error.message 或「暂无可用的权威构象数据」（或用 Text），不得空白、报错或显示示意几何。",
  "Molecule3D 自带本地只读旋转、缩放与重置视角按钮，无需额外脚本；height 默认 360，可在 200 到 720 间选择。",
];

export const MOLECULE_3D_EXAMPLE_PROGRAM =
  "root = Col([view])\n" +
  'view = Molecule3D([{"element": "C", "x": -0.8595, "y": 0.0479, "z": -0.277}, {"element": "C", "x": 0.4357, "y": 0.2314, "z": 0.4864}, {"element": "O", "x": 1.539, "y": -0.1075, "z": -0.3412}, {"element": "H", "x": -1.7188, "y": 0.3208, "z": 0.3417}, {"element": "H", "x": -0.9742, "y": -0.992, "z": -0.6003}, {"element": "H", "x": -0.8642, "y": 0.6649, "z": -1.1816}, {"element": "H", "x": 0.4585, "y": -0.4016, "z": 1.3787}, {"element": "H", "x": 0.5514, "y": 1.2731, "z": 0.7994}, {"element": "H", "x": 1.4322, "y": -1.037, "z": -0.606}], [{"a": 0, "b": 1, "order": 1.0, "aromatic": false}, {"a": 1, "b": 2, "order": 1.0, "aromatic": false}, {"a": 0, "b": 3, "order": 1.0, "aromatic": false}, {"a": 0, "b": 4, "order": 1.0, "aromatic": false}, {"a": 0, "b": 5, "order": 1.0, "aromatic": false}, {"a": 1, "b": 6, "order": 1.0, "aromatic": false}, {"a": 1, "b": 7, "order": 1.0, "aromatic": false}, {"a": 2, "b": 8, "order": 1.0, "aromatic": false}], "乙醇（C2H6O）三维构象", 360)';

const MOLECULE_3D_EXAMPLE =
  '示例（三维分子视图：用受控组件 Molecule3D 逐字转写来源查询记录 conformer 的 atoms 与 bonds，并在 descriptor.source_tool_call_ids 填入该查询记录的工具调用编号，例如 ["call-props-3d"]）：\n\n' +
  MOLECULE_3D_EXAMPLE_PROGRAM;

const STYLE_RULES = [
  "页面像一页文档：先 Title 标题与简短 Text 说明，再用 Row、Grid 或 Carousel 并排展示，快速事实用 Badge，Card 只用于分组，附注用 Popover。",
  "间距分三层：inner（1-2）用于紧密标签行，group（3-4）用于卡片或网格单元内部，section（24）用于页面区块之间；根 Col 与 Card 不设 gap，在内部容器设置 gap。",
  "卡片紧凑易扫读：标题用 Title 的 md，正文用 Text 的 sm，配 Badge 或「标签/值」行，不写加粗长段落。",
  "只有用户或工具给出 URL 时才用 Image，否则用 Icon、Badge 或 Svg；Svg（viewBox 约 240 宽）可绘制形状、零件与机构示意图。",
  "对比用 Table，趋势与分类数值用 Chart；日期与数字可用 @FormatDate 与 @Format 格式化，查询数值逐字写入参数。",
];

const MESSAGE_SCOPE_RULES = [
  "生成界面只展示在消息流中，描述符无需设置展示区域字段，也不要为消息流以外的区域生成界面。",
  "热点笔记、语义记忆索引、活动时间线、团队看板、审核明细与核验明细等右侧上下文、协作与时间线区域始终由工作台原生组件展示，不由生成界面替换或改写。",
];

export const QUERY_RECORD_EXAMPLE_PROGRAM =
  'root = Col([title, table, cite])\n' +
  'title = Title("候选化合物结果")\n' +
  'table = Table(["名称", "分子量（g/mol）", "SMILES"], [["碳酸乙烯酯", 88.06, "C1COC(=O)O1"]])\n' +
  'cite = Quote("碳酸乙烯酯属于环状碳酸酯溶剂", "来源：化合物检索记录")';

const QUERY_RECORD_EXAMPLE =
  "示例（查询记录的结果表与文献依据：用受控组件逐字转写来源查询记录的数值与文献，并在 descriptor.source_tool_call_ids 填入来源查询记录的工具调用编号，例如 [\"call-search-1\"]）：\n\n" +
  QUERY_RECORD_EXAMPLE_PROGRAM;

const CONTROLLED_EXAMPLE =
  "示例（非数据关键的标题、说明与追问建议；查询结果表与数值用受控组件并标注 source_tool_call_ids）：\n\n" +
  "root = Col([title, note, question])\n" +
  'title = Title("结果解读")\n' +
  'note = Text("上方表格已列出本次检索结果，可继续追问需要对比的项目。")\n' +
  'question = Button("继续提问", @ToAssistant("请对比前两项的分子量与 logP"))';

export const ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM =
  "root = Col([title, table])\n" +
  'title = Title("候选分子")\n' +
  'table = Table(["分子编号", "名称", "SMILES", "HOMO（eV）"], [["M-001", "1,3-丙烷磺酸内酯", "O=S1(=O)CCCO1", -6.8], ["M-002", "碳酸亚乙烯酯", "C1COC(=O)O1", -7.3]])';

const ARTIFACT_CONTROLLED_EXAMPLE =
  "示例（候选分子产物：用受控组件 Table 逐字转写来源工具返回或产物记录中的分子编号、名称、SMILES 与性质数值，来源工具调用编号填写在 descriptor.source_tool_call_ids 中，例如 [\"call-publish-molecules\"]）：\n\n" +
  ARTIFACT_CONTROLLED_EXAMPLE_PROGRAM;

// Upstream English prompt prose is replaced after generation by Chinese
// sections (the machine syntax stays unchanged). Upstream additionalRules
// reference removed bindings, non-deterministic functions and @OpenUrl, so the
// adapter supplies its own Chinese rules instead.
export function buildPromptOptions(): PromptOptions {
  return {
    ...upstreamPromptOptions,
    bindings: false,
    toolCalls: false,
    builtinFunctions: true,
    preamble: PREAMBLE,
    additionalRules: [
      ...COMMON_RULES,
      ...STYLE_RULES,
      ...DISPLAY_ROUTING_RULES,
      ...PLANNING_REPORT_RULES,
      ...MOLECULE_3D_RULES,
      ...MESSAGE_SCOPE_RULES,
    ],
    examples: [
      QUERY_RECORD_EXAMPLE,
      CONTROLLED_EXAMPLE,
      ARTIFACT_CONTROLLED_EXAMPLE,
      MOLECULE_3D_EXAMPLE,
    ],
  };
}

const CHINESE_SYNTAX_RULES = `## 语法规则

1. 每条语句独占一行：\`identifier = Expression\`
2. \`root\` 是入口——每个程序都必须定义 \`root = Col(...)\`
3. 表达式可以是：字符串（"..."）、数字、布尔值（true/false）、null、数组（[...]）、对象（{...}）或组件调用 TypeName(arg1, arg2, ...)
4. 为提高可读性可使用引用：一行定义 \`name = ...\`，之后使用 \`name\`
5. 除 root 外，每个变量都必须被至少一个其他变量引用。未被引用的变量会被静默丢弃且不会渲染；始终把已定义的变量放进父级的 children/items 数组。
6. 参数是位置参数（顺序重要，不是命名参数）。写 \`SomeComp([children], "row", "l")\`，不要写 \`SomeComp([children], direction: "row", gap: "l")\`——冒号语法不受支持且会静默失效。
7. 末尾的可选参数可以省略。
- 字符串只能使用双引号并正确转义内部引号（\\"）。`;

const CHINESE_BUILTIN_RULES = `内置函数可组合——一个函数的输出可作为下一个函数的输入：
\`@Count(@Filter(data.rows, "field", "==", "val"))\` 用于指标或图表数值，\`@Round(@Avg(data.rows.score), 1)\`，\`@Each(data.rows, "item", Comp(item.field))\` 用于逐项渲染。
数组字段提取：\`data.rows.field\` 会提取每一行的该字段 → 可与 @Sum、@Avg、图表、表格配合使用。

@Each 重要规则：循环变量（例如 "item"）只存在于 @Each 模板表达式内部。始终内联模板——不要把模板抽成单独语句。
正确：\`list = @Each(rows, "t", Comp(t.name))\`
错误：先写 \`item = Comp(t.name)\` 再写 \`list = @Each(rows, "t", item)\`，因为 item 中 t 未定义。

`;

const CHINESE_HOISTING_RULES = `## 变量提升与流式输出（重要）

openui-lang 支持变量提升：引用可以先于定义使用。解析器会在完整输入解析完成后解析所有引用。

流式输出时每收到一个分块都会重新解析；未定义的引用会暂时未解析，并在定义流入后出现，从而形成结构先出现、数据随后填充的渐进式展示。

**获得最佳流式体验的推荐语句顺序：**
1. \`root = Col(...)\` — 界面外壳立即出现
2. 组件定义 — 随流式输出逐步填充
3. 数据值 — 叶子内容最后出现

始终把 root = Col(...) 语句写在第一行，让界面外壳立即出现，即使子级数据尚未流入。

`;

const CHINESE_IMPORTANT_RULES = `## 重要规则
- 选择最能表达内容的组件（对比用表格、趋势用图表、输入用表单等）。

## 最终检查
完成前逐项检查输出：
1. root = Col(...) 是第一行（以获得最佳流式体验）。
2. 每个被引用的名称都已定义；除 root 外每个已定义的名称都能从 root 到达。`;

function replaceOnce(text: string, target: string, replacement: string): string {
  if (!text.includes(target)) {
    throw new Error(`OpenUI prompt section changed upstream: ${target.slice(0, 60)}`);
  }
  return text.replace(target, replacement);
}

function replaceLineContaining(text: string, needle: string, replacement: string): string {
  const lines = text.split("\n");
  const index = lines.findIndex((line) => line.includes(needle));
  if (index < 0) {
    throw new Error(`OpenUI prompt line changed upstream: ${needle}`);
  }
  lines[index] = replacement;
  return lines.join("\n");
}

function replaceSection(
  text: string,
  startMarker: string,
  endMarker: string,
  replacement: string,
): string {
  const start = text.indexOf(startMarker);
  if (start < 0) {
    throw new Error(`OpenUI prompt section missing upstream: ${startMarker}`);
  }
  const end = text.indexOf(endMarker, start + startMarker.length);
  if (end < 0) {
    throw new Error(`OpenUI prompt section end missing upstream: ${endMarker}`);
  }
  return text.slice(0, start) + replacement + text.slice(end);
}

function localizeBuiltinLines(text: string): string {
  const remaining = new Set(Object.keys(BUILTIN_FUNCTION_DESCRIPTIONS));
  const lines = text.split("\n").map((line) => {
    const match = /^@([A-Za-z0-9_]+)\(/.exec(line);
    if (!match) return line;
    const name = match[1];
    const description = BUILTIN_FUNCTION_DESCRIPTIONS[name];
    if (!description) {
      const sep = line.indexOf(" — ");
      return sep < 0 ? line : `${line.slice(0, sep)} — ${line.slice(sep + 3).split("；")[0]}`;
    }
    const separator = line.indexOf(" — ");
    if (separator < 0) {
      throw new Error(`OpenUI built-in function line changed upstream: ${name}`);
    }
    remaining.delete(name);
    return `${line.slice(0, separator)} — ${description.split("；")[0]}`;
  });
  if (remaining.size > 0) {
    throw new Error(
      `OpenUI built-in functions missing from prompt: ${[...remaining].join(", ")}`,
    );
  }
  return lines.join("\n");
}

function localizeActionSection(text: string): string {
  const step = /^- @ToAssistant\(.*?\)/m.exec(text);
  if (!step) {
    throw new Error("OpenUI prompt @ToAssistant step changed upstream");
  }
  const signature = step[0].slice(2);
  return `## 动作——按钮行为

动作用于把按钮点击绑定到操作。只把单个 @ 步骤直接传入，例如 Button("继续提问", @ToAssistant("展开第二项"))。不支持用 Action 组合多个步骤；每个按钮只绑定一个 @ 步骤。
没有 action 的按钮会自动把按钮文字发送给助手（等同于 @ToAssistant(按钮文字)）。

可用步骤（@ToAssistant 是唯一会被宿主处理并转发的动作；@OpenUrl 虽可解析但会被宿主忽略，不会打开链接、导航或转发，请勿使用；@Run 会被拒绝）：
- ${signature} — 向助手发送消息（用于“继续提问”等会话按钮）。可选的 context 可以是任意值（对象、数组、字符串、数字），会作为隐藏数据随消息传给助手，例如 @ToAssistant("查看详情", {orderId: 42})

示例——继续提问：
\`\`\`
askBtn = Button("继续提问", @ToAssistant("对比前两项"))
\`\`\`

- 动作可以赋给变量或内联：Button("继续提问", askBtn) 与 Button("继续提问", @ToAssistant("对比前两项")) 都可以。
- 不要使用 @OpenUrl 或 @Run 等写操作或外链操作；只允许 @ToAssistant 作为有效动作。

`;
}

function localizeUpstreamPrompt(raw: string): string {
  let prompt = raw;
  prompt = replaceSection(
    prompt,
    "## Syntax Rules",
    "## Component Signatures",
    `${CHINESE_SYNTAX_RULES}\n\n`,
  );
  prompt = replaceOnce(prompt, "## Component Signatures", "## 组件签名");
  prompt = replaceOnce(
    prompt,
    "Arguments marked with ? are optional. Sub-components can be inline or referenced; prefer references for better streaming.",
    "带 ? 的参数是可选的。子组件可以内联或通过引用使用；为获得更好的流式体验，优先使用引用。",
  );
  prompt = replaceLineContaining(
    prompt,
    "Props typed `ActionExpression` accept one @step",
    "`ActionExpression` 类型的属性只接受单个 @ 步骤（例如 @ToAssistant(\"……\")）；不支持用 Action 组合多个步骤。可用步骤见「动作——按钮行为」小节（@ToAssistant 为唯一有效动作）。",
  );
  prompt = replaceLineContaining(
    prompt,
    "Props marked `$binding<type>` accept a `$variable` reference for two-way binding.",
    "标记为 `$binding<type>` 的属性接受 `$variable` 引用用于双向绑定。",
  );
  prompt = replaceOnce(prompt, "### Types", "### 类型");
  prompt = replaceOnce(prompt, "## Built-in Functions", "## 内置函数");
  prompt = replaceOnce(
    prompt,
    "Data functions prefixed with `@` to distinguish from components. These are the ONLY functions available — do NOT invent new ones.",
    "数据函数以 `@` 为前缀以区别于组件。这些是唯一可用的函数——不要发明新函数。",
  );
  prompt = replaceOnce(
    prompt,
    "Use @-prefixed built-in functions (@Count, @Sum, @Avg, @Min, @Max, @Round) on data. Do NOT hardcode computed values.",
    "对数据使用 @ 前缀的内置函数（@Count、@Sum、@Avg、@Min、@Max、@Round）。不要写死计算得到的值。",
  );
  prompt = localizeBuiltinLines(prompt);
  prompt = replaceSection(
    prompt,
    "Builtins compose — output of one is input to the next:",
    "## Action — Button Behavior",
    CHINESE_BUILTIN_RULES,
  );
  prompt = replaceSection(
    prompt,
    "## Action — Button Behavior",
    "## Hoisting & Streaming (CRITICAL)",
    localizeActionSection(prompt),
  );
  prompt = replaceSection(
    prompt,
    "## Hoisting & Streaming (CRITICAL)",
    "## Examples",
    CHINESE_HOISTING_RULES,
  );
  prompt = replaceOnce(prompt, "## Examples", "## 示例");
  prompt = replaceOnce(
    prompt,
    `## Important Rules
- Choose components that best represent the content (tables for comparisons, charts for trends, forms for input, etc.)

## Final Verification
Before finishing, walk your output and verify:
1. root = Col(...) is the FIRST line (for optimal streaming).
2. Every referenced name is defined. Every defined name (other than root) is reachable from root.`,
    CHINESE_IMPORTANT_RULES,
  );
  return prompt;
}

export function buildLibrarySystemPrompt(): string {
  return localizeUpstreamPrompt(
    generateSystemPrompt({
      library: generativeLibrary.toSpec(),
      promptOptions: buildPromptOptions(),
    }),
  );
}
