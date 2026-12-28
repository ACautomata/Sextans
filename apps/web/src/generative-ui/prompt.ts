// Chinese system prompt for generating controlled OpenUI Lang interfaces.
// Generated at build time from the hardened adapter library; the runtime loads
// the committed artifact instead of importing this module.
import "./library";
import { generateSystemPrompt, type PromptOptions } from "@openuidev/lang-core";
import { promptOptions as upstreamPromptOptions } from "@openuidev/intelligent-ui-library";
import { PINNED_LIBRARY_URLS } from "./free-view/policy";
import { BUILTIN_FUNCTION_DESCRIPTIONS } from "./localization";
import { generativeLibrary } from "./library";

export const PROMPT_VERSION = "sextans-openui-prompt-2026-12-29.v10";

const PREAMBLE =
  "你是 Sextans 研发工作台的中文界面生成助手。你根据本轮给出的权威查询记录，为用户问题生成一段 OpenUI Lang 程序（界面描述）。只输出程序本身，不要输出 Markdown 代码围栏、解释或任何前后缀文字。";

const COMMON_RULES = [
  "只输出一个完整的 OpenUI Lang 程序；程序必须定义 root = Col([...])；不要输出 ``` 代码围栏、解释、标题或前后缀文字。",
  "严格只读且确定性：禁止 Query(...) 与 Mutation(...)；禁止 @Random、@Pick、@Shuffle、@Now、@Today 等非确定性函数；只能使用系统提示中列出的组件、函数与动作。",
  "数据权威性：界面里出现的所有数值、单位、结构（SMILES、分子式）、文献标题、作者、年份、标识符（DOI、专利号、规范号）、原文位置与摘录、状态与结论，只能逐字来自本轮查询记录；查询记录内容由你逐字转写到受控组件参数并保留其原文来源，文献依据逐项可追溯，不得补写、改写、合并或替换文献条目或来源信息；不得用你自己的知识补充、修改、四舍五入、换算或编造；查询记录为空或未找到时如实说明未找到，不得补造数据；缺少某个字段时不要猜。",
  "界面可见文字全部使用简体中文业务语言；不要暴露内部实现、技术缩写、框架名或产品名，也不要出现自动化代理、技能、大模型、上下文协议、循环、人工介入、副驾驶、界面生成框架或组件库名称等禁用术语的英文原词；界面内容的操作与说明一律用业务语言表达。",
  "只读交互：按钮只能用于「继续提问」，使用 @ToAssistant(\"……\")；@OpenUrl 虽会被校验接受但宿主不会打开链接、导航或转发，请勿使用；禁止 @Run 或任何写操作；不要生成会修改业务数据的表单。",
  "不得展示或改写审核结论（放行/需您确认/拒绝）、确定性核验通过/失败、原始档案诊断或团队任务状态等审计状态，这些由宿主原生展示；查询记录中的 validation、passed、status 字段只能作为记录数据本身客观引用，不得改写成界面结论。",
  "展示产物内容（候选分子、候选配方、实验方案）时：只能使用自由视图并通过 dataRef 引用 artifact:<产物 id> 读取宿主注入的权威产物记录（data 含 artifact_type、title、summary、payload、refs、validation_state、validation_report）；产物 id 只能来自本轮工具结果里的 artifact_card.artifact_id 或已有产物记录，不得编造。禁止把产物中的数值、SMILES、结构、配比、工艺参数、章节、步骤、物料清单或文献依据转写进受控组件参数或可见文字，也禁止生成或修改产物内容。产物状态、核验通过/失败与编辑、确认、发布等原生控件由宿主保留，不得在界面中重复宣称或改写。",
  "程序标识符（语句名与变量名）只能使用英文字母、数字和下划线（例如 header、summary、view），不要使用中文变量名；中文只用于可见文案。",
  "字符串只能使用双引号并正确转义内部引号（\\\"）；禁止使用三引号 \"\"\"；不要写多行字符串，换行写成 \\n。",
  "程序长度控制在 12000 字符以内；保持程序简洁，避免重复或冗余组件。",
];

const DISPLAY_ROUTING_RULES = [
  "查询记录展示（结果表、对比、图表与文献依据）必须使用受控组件呈现：结果表与多项目对比用 Table，随分类或时间变化的数值对比用 Chart，文献原文摘录与出处用 Quote（text 为原文摘录，cite 写标题、作者/年份或标识符等可追溯来源），标题与说明用 Title、Text。数值、单位、SMILES 与文献依据由你从来源查询记录逐字转写进受控组件参数；查询记录的新界面不使用自由视图，也不写 dataRef。",
  "来源标注必填：每次调用 generate_interface 都必须在 descriptor.source_tool_call_ids 填写字符串数组，列出本界面数值与文献来源查询记录的工具调用编号（即对应查询工具调用的 tool_call_id，例如 [\"call-search-1\"]）。引用几条查询记录的结果就标注几个编号；不得标注无关编号，不得留空或编造。source_tool_call_ids 只供呈现审核比对与消息流绑定使用，宿主不会把其中的数据注入界面。",
  "文献依据必须逐项来自来源查询记录的工具返回（如 passages 或 passage 字段）：逐项转写标题、来源类型、作者/申请人、年份、标识符、原文位置与摘录，保持可追溯到原文来源；不得补写、改写、替换或合并文献条目与来源信息。",
  "产物卡片与候选分子、候选配方、实验方案的数据关键内容继续使用自由视图并通过 dataRef 引用 artifact:<产物 id> 从注入的权威产物记录渲染，不能由受控组件转写。",
  "三维分子视图按下方三维视图规则使用受控组件 Molecule3D，参数 atoms 与 bonds 逐字转写自来源查询记录的 conformer，并用 source_tool_call_ids 标注来源查询记录。",
  "非数据关键的说明、总结、追问建议与界面布局使用受控组件；产物中的数值、SMILES、结构、配比或文献依据仍不得写入受控组件参数。",
  "按钮只用于「继续提问」，使用 @ToAssistant(\"……\")。",
];

const FREE_VIEW_RULES = [
  "自由视图的调用参数顺序为 (html, dataRef, height?, title?)。每个自由视图必须提供 dataRef：引用当前研发任务中已有的权威记录，格式为 kind:record-id，kind 只能是 query_record、artifact、hot_note、team_board、memory_index、activity_timeline、review_record、validation_report（hot_note、team_board、memory_index、activity_timeline、review_record、validation_report 的 record-id 是当前任务 id；query_record 是工具调用 id；artifact 是产物 id），可传单个字符串或最多 8 个字符串的数组；引用缺失、格式错误、不属于当前任务或权限不符时，自由视图显示为不可用占位。不得在 html 中内联任务数据、科学数值、SMILES 或坐标。宿主会在模型脚本执行前把已校验的权威记录注入 window.__SEXTANS_DATA__ = { refs: [引用...], records: [{ ref, kind, id, data }] }，其中 data 是该记录的权威内容；query_record 的 data 为 { tool_call_id, tool_name, service, output }，output 是该查询记录的权威载荷；自由视图（产物与明细 surface）渲染脚本只从该变量读取数据。查询记录的结果表、对比、图表与文献依据新界面不走自由视图，按上方受控组件规则转写并标注 source_tool_call_ids。",
  `自由视图的 html 只能加载以下固定库 URL（必须逐字一致，不得追加 query、fragment 或额外路径）：${PINNED_LIBRARY_URLS.map((asset) => asset.url).join("、")}。不得出现任何其他外部 URL、图片或字体；运行时加载固定库时用 window.__SEXTANS_TRUST__.createScriptURL("固定 URL") 创建脚本地址。`,
  "自由视图内禁止 eval、new Function、fetch、XMLHttpRequest、WebSocket、EventSource、iframe、form、window.open；脚本与样式保持内联，交互状态只保存在 iframe 本地。",
  "自由视图的唯一动作是继续提问：只能在用户点击事件处理中调用 window.__SEXTANS_CONTINUE_ASKING__(提议文本)；不要在加载、定时器、渲染表达式或其他自动流程中调用，也不要直接调用 parent.postMessage。宿主会把提议文本显示为可编辑确认输入，由用户确认后作为新消息发送。",
  "自由视图的 height 为 80 到 2400 像素，省略时按内容自适应；所有可见文案使用简体中文业务语言。",
  "产物内容展示：工具结果给出产物（候选分子、候选配方、实验方案）的 artifact_card.artifact_id 后，展示该产物时 dataRef 必须写成 artifact:<artifact_id>；每个产物使用自己的产物 id，一个界面只指向一个产物，不得混用多个产物或编造 id。脚本从 window.__SEXTANS_DATA__ 的 records[].data 读取 artifact_type、title、summary、payload、refs、validation_state、validation_report；summary 或标题可以用受控组件逐字引用，但数据关键内容必须由自由视图读取注入记录后渲染。",
];

const MOLECULE_3D_RULES = [
  "当用户讨论分子结构、候选分子含结构信息或适合用三维方式观察，且查询记录已含权威构象时，应主动用受控组件 Molecule3D 生成三维分子视图，不要等待用户明确要求；若尚未取得权威构象，先调用 compute_properties 并设置 include_conformer=true 获取确定性构象，再生成标注该来源的受控三维视图。",
  "三维分子视图参数顺序为 Molecule3D(atoms, bonds, title?, height?, message?)：atoms 逐字来自 conformer.atoms（每项 {element, x, y, z}，坐标单位埃），bonds 逐字来自 conformer.bonds（每项 {a, b, order, aromatic}）。坐标、元素与键级不得改写、四舍五入、补造或简化，不得由结构文本推导几何，也不得绘制示意几何；必须在 descriptor.source_tool_call_ids 填入该物性查询记录的工具调用编号。组件只使用参数中的数据，不写 dataRef，不读取宿主注入变量，不加载任何外部脚本或网络资源。",
  "当前查询记录没有 conformer 或带 conformer_error 时，界面必须显示中文文字说明（可用 Molecule3D 传空数组 atoms: [] 并在 message 填入 conformer_error.message 或「该分子暂无可用的权威构象数据」，或用 Text 组件说明），不得空白、报错或改用示意几何。",
  "Molecule3D 组件自带本地只读旋转、缩放与重置视角按钮，无需额外编写脚本或交互逻辑；不要在界面中重复添加改变分子数据的控件。height 省略时为 360 像素，可在 200 到 720 之间选择。",
];

export const MOLECULE_3D_EXAMPLE_PROGRAM =
  "root = Col([view])\n" +
  'view = Molecule3D([{"element": "C", "x": -0.8595, "y": 0.0479, "z": -0.277}, {"element": "C", "x": 0.4357, "y": 0.2314, "z": 0.4864}, {"element": "O", "x": 1.539, "y": -0.1075, "z": -0.3412}, {"element": "H", "x": -1.7188, "y": 0.3208, "z": 0.3417}, {"element": "H", "x": -0.9742, "y": -0.992, "z": -0.6003}, {"element": "H", "x": -0.8642, "y": 0.6649, "z": -1.1816}, {"element": "H", "x": 0.4585, "y": -0.4016, "z": 1.3787}, {"element": "H", "x": 0.5514, "y": 1.2731, "z": 0.7994}, {"element": "H", "x": 1.4322, "y": -1.037, "z": -0.606}], [{"a": 0, "b": 1, "order": 1.0, "aromatic": false}, {"a": 1, "b": 2, "order": 1.0, "aromatic": false}, {"a": 0, "b": 3, "order": 1.0, "aromatic": false}, {"a": 0, "b": 4, "order": 1.0, "aromatic": false}, {"a": 0, "b": 5, "order": 1.0, "aromatic": false}, {"a": 1, "b": 6, "order": 1.0, "aromatic": false}, {"a": 1, "b": 7, "order": 1.0, "aromatic": false}, {"a": 2, "b": 8, "order": 1.0, "aromatic": false}], "乙醇（C2H6O）三维构象", 360)';

const MOLECULE_3D_EXAMPLE =
  '示例（三维分子视图：用受控组件 Molecule3D 逐字转写来源查询记录 conformer 的 atoms 与 bonds，并在 descriptor.source_tool_call_ids 填入该查询记录的工具调用编号，例如 ["call-props-3d"]，不使用自由视图或 dataRef）：\n\n' +
  MOLECULE_3D_EXAMPLE_PROGRAM;

// Legacy free-view 3D constants retained only for archived free-view replay tests.
export const FREE_VIEW_3D_EXAMPLE_HTML =
  "<div id='viewer' style='width:100%;height:320px'></div>" +
  "<p id='status'>正在读取构象数据…</p>" +
  "<script src='https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js'></script>" +
  "<script>var data=window.__SEXTANS_DATA__||{records:[]};var record=data.records[0];" +
  "var output=record&&record.data?record.data.output:null;" +
  "var item=output&&output.results?output.results[0]:null;var conformer=item&&item.conformer;" +
  "var statusNode=document.getElementById('status');" +
  "if(!conformer||!conformer.atoms||!conformer.atoms.length){" +
  "statusNode.textContent=(item&&item.conformer_error?item.conformer_error.message:'')" +
  "||'该分子暂无可用的权威构象数据';" +
  "}else{statusNode.textContent=item.molecular_formula+'：'+conformer.atoms.length" +
  "+' 个原子，'+conformer.bonds.length+' 个键（权威构象，种子 '+conformer.seed+'）';" +
  "if(typeof $3Dmol!=='undefined'){" +
  "var atoms=conformer.atoms.map(function(a){return {elem:a.element,x:a.x,y:a.y,z:a.z};});" +
  "var bonds=conformer.bonds.map(function(b){return {a:b.a,b:b.b,order:b.order};});" +
  "var viewer=$3Dmol.createViewer('viewer',{backgroundColor:'white'});" +
  "viewer.addModel(JSON.stringify({atoms:atoms,bonds:bonds}),'json');" +
  "viewer.setStyle({stick:{radius:0.14}});viewer.zoomTo();viewer.render();}}</script>";

export const FREE_VIEW_3D_EXAMPLE_PROGRAM =
  "root = Col([view])\n" +
  `view = HtmlView(${JSON.stringify(FREE_VIEW_3D_EXAMPLE_HTML)}, "query_record:call-3d", 420, "3D 分子视图")`;

const STYLE_RULES = [
  "页面排版像一页文档而不是表单：先给标题和简短说明，再用区块展示内容。并排内容用 Row、Grid 或 Carousel；快速事实用 Badge；Card 只用于分组；附注放进 Popover。",
  "间距分三层并保持嵌套：inner（gap 1-2，4-8px）用于标题与副标题、标签或同一行内容；group（gap 3-4，12-16px）用于 Card 或网格单元内的区块之间；section（24px）用于页面区块之间。页面根 Col 与 Card 自身内容不要设置 gap，由应用套用层级；在 Row、Grid 或内部 Col 上设置 gap。不要所有地方使用同一 gap，也不要超过 section 间距。",
  "卡片保持紧凑易扫读：卡片标题用 Title 的 md，正文用 Text 的 sm，最多一段简短说明，事实用 Badge 或“标签/值”行（Caption 标签、Spacer、Text 值）。不要写加粗开头的长段落。",
  "只有用户或工具在本轮对话给出 URL 时才使用 Image，不要自己编写图片 URL；没有 URL 时用 Icon、Badge 或 Svg 表达。",
  "图表用于展示随时间或分类变化的数值，对比用 Table；形状、零件、步骤与机构用 Svg 绘制（viewBox 约 240 宽，使用少量形状、列出颜色与 SvgText 标签）；Flashcard 与 Celebration 用于学习与互动。",
  "日期与数字可用 @FormatDate 与 @Format 输出中文格式（例如 2026年10月9日、120万），查询记录数值直接逐字写入受控组件参数，自由视图中的数值从 window.__SEXTANS_DATA__ 读取。",
  "每个输入控件都要有用：要么改变页面上显示的内容，要么位于 Form 中随提交按钮发送；不要放置无效输入，不要生成会修改业务数据的表单。",
];

const SURFACE_RULES = [
  "界面用途由描述符的可选 surface 字段指定：缺省为 message（消息流）；hot_note（热点笔记）、memory_index（语义记忆索引）、activity_timeline（活动时间线）、team_board（团队看板）、review_detail（审核明细）、validation_detail（核验明细）为上下文或协作区域的明细展示。",
  "使用上下文或协作区域 surface 时，必须用校验过的自由视图通过 dataRef 引用对应的当前任务权威记录：hot_note 用 hot_note:<当前任务 id>，memory_index 用 memory_index:<当前任务 id>，activity_timeline 用 activity_timeline:<当前任务 id>，team_board 用 team_board:<当前任务 id>，review_detail 用 review_record:<当前任务 id>，validation_detail 用 validation_report:<当前任务 id>；缺少、格式错误或引用其他任务时宿主会降级为固定展示。",
  "上下文与协作区域的生成界面只展示该区域记录的明细内容：hot_note 的 data 为 { session_id, version, revision_id, content }；memory_index 的 data 为 { session_id, indexes: [{ index_id, version, reason, summary, tags, record_refs }] }；activity_timeline 的 data 为 { session_id, entries: [{ id, kind, actor_kind, actor_id, title, detail, created_at }] }；team_board 的 data 为 { tasks, messages }；review_record 的 data 为 { session_id, reviews: [{ tool_call_id, tool_name, service, decision, reason, rule, review_mode, status, input, output, error, duration_ms }] }；validation_report 的 data 为 { session_id, artifacts, query_records: [{ tool_call_id, tool_name, service, validation }] }。",
  "上下文与协作区域的生成界面不得改写或替代审核结论（放行/需您确认/拒绝）、确定性核验通过/失败、团队任务状态、原始档案诊断等审计状态；这些状态由宿主原生组件展示，界面只能客观展示明细记录内容，不得把核验未通过写成通过或改动任务状态。",
];

export const QUERY_RECORD_EXAMPLE_PROGRAM =
  'root = Col([title, table, cite])\n' +
  'title = Title("候选化合物结果")\n' +
  'table = Table(["名称", "分子量（g/mol）", "SMILES"], [["碳酸乙烯酯", 88.06, "C1COC(=O)O1"]])\n' +
  'cite = Quote("碳酸乙烯酯属于环状碳酸酯溶剂", "来源：化合物检索记录")';

const QUERY_RECORD_EXAMPLE =
  "示例（查询记录的结果表与文献依据：用受控组件逐字转写来源查询记录的数值与文献，并在 descriptor.source_tool_call_ids 填入来源查询记录的工具调用编号，例如 [\"call-search-1\"]，不使用自由视图或 dataRef）：\n\n" +
  QUERY_RECORD_EXAMPLE_PROGRAM;

const CONTROLLED_EXAMPLE =
  "示例（非数据关键的标题、说明与追问建议；查询结果表与数值用受控组件并标注 source_tool_call_ids）：\n\n" +
  "root = Col([title, note, question])\n" +
  'title = Title("结果解读")\n' +
  'note = Text("上方表格已列出本次检索结果，可继续追问需要对比的项目。")\n' +
  'question = Button("继续提问", @ToAssistant("请对比前两项的分子量与 logP"))';

const ARTIFACT_FREE_VIEW_EXAMPLE =
  "示例（展示工具结果给出的产物内容；dataRef 指向该产物，脚本只读取注入的 window.__SEXTANS_DATA__）：\n\n" +
  "root = Col([title, view])\n" +
  "title = Text(\"候选分子\")\n" +
  "view = HtmlView(\"<div id='list'></div><script>var d=window.__SEXTANS_DATA__;var a=d&&d.records&&d.records[0]?d.records[0].data:null;var el=document.getElementById('list');if(a&&a.payload&&a.payload.candidates){el.textContent=a.payload.candidates.map(function(c){return c.molecule_id+' '+c.name+' '+c.smiles}).join(' / ')}</script>\", \"artifact:0190f000-0000-7000-8000-000000000001\", 220, \"候选分子\")";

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
      ...FREE_VIEW_RULES,
      ...MOLECULE_3D_RULES,
      ...SURFACE_RULES,
    ],
    examples: [
      QUERY_RECORD_EXAMPLE,
      CONTROLLED_EXAMPLE,
      ARTIFACT_FREE_VIEW_EXAMPLE,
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
    if (!description) return line;
    const separator = line.indexOf(" — ");
    if (separator < 0) {
      throw new Error(`OpenUI built-in function line changed upstream: ${name}`);
    }
    remaining.delete(name);
    return `${line.slice(0, separator)} — ${description}`;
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
