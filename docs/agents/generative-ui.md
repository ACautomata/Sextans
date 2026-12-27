# 生成式界面（OpenUI 适配层）

生成式界面通过适配层接入官方 OpenUI 包，不 fork、不剪裁官方组件库。业务术语见 `GLOSSARY.md` 的「生成式界面」小节，架构决策见 `docs/adr/0012-generative-ui-by-openui.md`。

## 锁定的依赖

`apps/web/package.json` 中以精确版本锁定（`pnpm-lock.yaml` 同步）：

- `@openuidev/react-lang` 1.4.2
- `@openuidev/intelligent-ui-library` 0.0.7
- `@openuidev/lang-core` 1.4.2
- `zod` 4.6.7

安装遥测默认关闭：根 `package.json` 的 `pnpm.onlyBuiltDependencies` 为空（不运行依赖的 postinstall），`apps/web` 的生成脚本、`Makefile`、`apps/web/Dockerfile` 与 CI 的 web 任务都设置 `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1`。`apps/web/src/generative-ui/devtools-guard.ts` 在开发模式关闭 devtools 自动挂载；生产构建由 `NODE_ENV` 条件剔除 devtools 引导代码。

## 适配层文件

- `apps/web/src/generative-ui/library.tsx`：加固后的组件库——移除非确定性函数 `Random/Pick/Shuffle/Now/Today`；以 adapter 覆盖注册 `HtmlView` 自由视图（不剪裁官方库）；通过同 props 包装覆盖可见英文默认文案（`Select`/`Input`/`TextArea`/`Flashcard`/`Timer`）。
- `apps/web/src/generative-ui/free-view/policy.ts`：adapter 独立维护的自由视图策略——固定库 URL 白名单与 SRI、严格 CSP、URL 预检、数据转义注入、Trusted Types 策略与受保护水槽/高度测量脚本的生成。
- `apps/web/src/generative-ui/free-view/HtmlView.tsx`：官方 `HtmlView` 的 adapter 覆盖组件（`sandbox="allow-scripts"`、`srcDoc`、`referrerPolicy="no-referrer"`、高度 80–2400 px、中文占位与默认标题、必需 `dataRef`）。
- `apps/web/src/generative-ui/free-view/data.ts` / `context.ts`：`dataRef` 格式（`kind:record-id`）、权威记录解析器 `createFreeViewDataResolver`（仅当前租户/当前研发任务，失败即整体不可用，凭据字段剥离）与宿主桥（数据解析、继续提问）。
- `apps/web/src/generative-ui/free-view/inline-data.ts`：内联任务数据检测器（与运行时 `presentation/inline_data.py` 同规则镜像）。
- `apps/web/src/generative-ui/free-view/action.ts`：动作白名单——仅 `continue_conversation`（`@ToAssistant`）被接受，其他动作忽略。
- `apps/web/src/generative-ui/prompt.ts`：中文系统提示词（静态只读，绑定与 Query/Mutation 关闭，含自由视图路由、固定库 URL、继续提问规则）。
- `apps/web/src/generative-ui/validate.ts`：渲染前的严格校验与降级判定（含 `HtmlView` 的 `dataRef` 格式（`missing_data_ref` / `invalid_data_ref`）、外部 URL（`free_view_url`）与内联任务数据（`inline_data`）预检）。
- `apps/web/src/generative-ui/GeneratedInterface.tsx`：`ThemeProvider` + `Renderer` 渲染与纯文本降级（错误边界兜底）、自由视图宿主上下文、继续提问原生确认输入。
- `apps/web/src/generative-ui/archive.ts`：从原始运行记录的 `tool.result` 派生界面（含 `surface`，旧记录缺省 `message`），用于刷新恢复。
- `apps/web/src/generative-ui/surface.ts` / `SurfaceInterface.tsx`：上下文与协作明细区域（`hot_note`、`memory_index`、`activity_timeline`、`team_board`、`review_detail`、`validation_detail`）与权威 `dataRef` 的绑定判定、生成界面渲染及固定展示降级。
- `apps/web/src/generative-ui/query-record.ts`：查询记录与生成界面的关联映射（按 `HtmlView` 的 `dataRef` 解析 `query_record:<tool_call_id>`、界面可用性判定、绑定与独立渲染分类）。
- `apps/web/src/components/GeneratedQueryRecord.tsx`：查询记录位置的生成界面/启发式降级选择（生成界面渲染失败回退启发式）。
- `apps/web/src/generative-ui/generate-openui.node.ts`：构建期生成脚本。

## 生成产物（已提交）

`make openui`（等价于 `pnpm --filter @sextans/web generate:openui`）从适配层重新生成并写出四个文件：

- `apps/web/src/generative-ui/generated/openui-spec.json`：静态 spec 与白名单元数据。
- `apps/web/src/generative-ui/generated/system-prompt.zh.txt`：中文系统提示词。
- `services/agent-runtime/runtime/app/presentation/generated/openui-library.json`：运行时确定性校验使用的白名单（组件、函数、内建函数、允许/拒绝动作、非确定性函数、禁用词、长度上限与降级软上限 `program_downgrade_chars`、自由视图策略：组件名、CSP、固定库 URL、命名空间豁免、`data_ref_kinds` / 长度与数量上限）。
- `services/agent-runtime/runtime/app/presentation/generated/system-prompt.zh.txt`：运行时注入主助手系统提示词的同一份中文提示词。

`make openui-check` 与 `apps/web/src/generative-ui/generated-artifacts.test.ts` 校验提交产物与适配层一致（含 spec 摘要和提示词摘要）；运行时 `InterfaceLibrary` 还会校验白名单与合同的库名/版本/信封版本及提示词摘要。

## 升级 OpenUI 的流程

1. 在 `apps/web/package.json` 修改三个 `@openuidev/*` 包与 `zod` 的精确版本，并同步 `apps/web/src/generative-ui/library.tsx` 中的版本常量（`LIBRARY_VERSION`、`REACT_LANG_VERSION`、`LANG_CORE_VERSION`）以及 `packages/contracts/src/sextans/contracts/generative_ui.py` 的 `INTERFACE_LIBRARY_VERSION`。
2. `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm install` 更新锁文件。
3. 检查上游新增/移除的组件与函数：在 `library.tsx` 更新 `REMOVED_COMPONENTS`、`BUILTIN_FUNCTIONS`、`ALLOWED_ACTIONS`/`DENIED_ACTIONS` 与默认文案覆盖；检查上游 `HtmlView` 的沙箱/高度语义是否变化并同步 `free-view/` 覆盖组件；必要时更新 `prompt.ts`。固定库 URL 与 SRI 只在 `free-view/policy.ts` 维护，不跟随上游白名单变化。
4. `make openui` 重新生成 spec、白名单与提示词；`make schemas` 重新导出合同快照（若信封版本变更）。
5. 运行 `pnpm --filter @sextans/web test`（含 spec/提示词漂移与严格解析回归）、`uv run pytest`（合同与运行时校验）与 `make check`，并确认 `pnpm build` 产物不含 `data-openui-devtools-auto-mount`。
6. 版本变化记入 PR 描述；若仓库内有可靠性样本（`evals/` 或 issue #147 结果），重跑一次确认合法率不回退。

## 呈现决策审核门

`generate_interface` 工具调用与其它工具一样进入 `ReviewCoordinator.auto_review`，由 `PresentationGate` 给出 `allow` / `downgrade` / `deny`：

- **确定性规则先执行**（`presentation/rules.py`）：信封版本与参数 schema（`GenerateInterfaceInput`）、`Query`/`Mutation` 拒绝、受控组件非确定性函数拒绝、构建期白名单内的组件/函数/动作、禁用词、根组件、程序长度上限（超过 12000 字符拒绝；超过 8000 字符且未超上限降级为文字说明），以及权威数据引用检查（含自由视图内联任务数据拒绝）。确定性规则给出 `deny` 或 `downgrade` 时不再调用分类器。`recheck` 在确定性规则之后、权威数据规则之前执行 `SurfaceBindingRule`（`rule=interface_surface, code=SURFACE_DATA_REFERENCE_MISMATCH`）：非 `message` 的 `surface` 必须有 `HtmlView` 引用与 surface 对应 kind 且 record-id 等于当前任务 id 的 `dataRef`（`hot_note→hot_note`、`memory_index→memory_index`、`activity_timeline→activity_timeline`、`team_board→team_board`、`review_detail→review_record`、`validation_detail→validation_report`），否则确定性拒绝。
- **权威数据引用端口**：`PresentationGate(data_rule=AuthoritativeDataRule(extractor, records))` 是可注入接缝。`FreeViewDataReferenceExtractor` 从程序里 `HtmlView(..., dataRef)` 的字面量/字符串数组字面量提取 `DataReference(kind, record_id)`，非字面量、缺失、空、超过 8 项或格式错误产生无效引用标记；`AuthoritativeRecordQuery.exists(reference, context)` 按当前租户/当前会话（`PresentationContext.tenant_id` 与 `session_id`）查控制面权威记录。`main.py` 的 lifespan 注入 `AuthoritativeDataRule(FreeViewDataReferenceExtractor(interface_library), PostgresAuthoritativeRecordQuery(archive_pool))`。缺失、格式错误、未找到或越权都在分类器之前确定性拒绝，业务文案不泄露内部细节（归档记录里保留 `presentation.code` 审计码）。
- **可插拔分类器**：`PresentationClassifier` 协议只要求 `async classify(descriptor, context) -> PresentationOutcome`。`LlmPresentationClassifier` 使用 `ModelPurpose.PRESENTATION_REVIEW`（`PRESENTATION_REVIEW_*` 配置，与主助手/自动审核分别可配），中文提示词、只输出 JSON `{decision, reason}`。`ScriptedPresentationClassifier` 用于脚本模式与测试。超时（`PRESENTATION_CLASSIFIER_TIMEOUT_SECONDS`，默认 15 秒）、调用异常、输出不可解析或非法决策都降级为 `downgrade`（`CLASSIFIER_TIMEOUT` / `CLASSIFIER_UNAVAILABLE` / `CLASSIFIER_UNPARSEABLE`），不渲染界面。`PRESENTATION_CLASSIFIER_ENABLED=false` 时只走确定性规则。
- **业务文案与审计分离**：`PresentationOutcome.reason` 是面向业务人员的文案；`rule`、`code`、`source`（`rules` / `classifier` / `classifier_unavailable`）、`classifier`（模型名）是内部审计字段。`PresentationReasonGuard` 会把含禁用词或内部标识（如 `classifier`、`分类器`、`openui`、`presentation_classifier`）的理由替换为该决策的默认业务文案；前端 `GeneratedInterface.tsx` 的 `businessReason` 再做一次防御。界面只渲染 `reason`，`rule`/`code` 不得出现在可见文案中。
- **拒绝**：`review.decided` 事件与原始运行记录给出 `deny` 与理由；不执行工具、不产生 `interface.generated`；主助手的工具消息（`ToolMessageBuilder.denied`）返回结构化原因（`decision: deny`、`reason`、`error.details.rule/review_code`、`presentation`），模型可据此改写或说明。
- **降级**：工具正常完成，事件 `interface.generated` 带 `decision: downgrade` 与业务理由；前端 `GeneratedInterface` 渲染纯文本理由，不渲染 OpenUI 程序，消息流中原有启发式表格/审核状态保持可用。
- **审计**：原始运行记录 `review.decided` 的 payload 额外包含 `code` 与 `presentation` 审计对象（`decision`、`reason`、`rule`、`code`、`source`、`classifier`）；`tool.call` 的 `review` 决策与拒绝的 `tool.result` 的 `decision` 保留 `presentation` 与 `presentation_audit`，成功的 `tool.result` 在 `output` 中保留 `presentation`，界面描述全文仍完整归档。`interface.generated` SSE 事件与 `PresentationRecord` 契约字段不变（`decision`、`reason`、`rule`、`code`），其中 `reason` 是业务文案。

## 提示词与校验分工

- 后端（`services/agent-runtime/runtime/app/presentation/`）做确定性关键词/白名单校验与呈现决策（先确定性规则，再可插拔分类器），并写入审核事件与原始运行记录；它不解析 OpenUI Lang。
- 前端 `validate.ts` 运行 OpenUI 严格解析：根组件、组件/函数存在性、必填与类型、孤儿语句、`Query`/`Mutation`、非确定性函数、动作白名单与禁用词；失败或 `downgrade` 决策都降级为纯文本，不展示空白或报错页。
- 新的审查规则应加在 `presentation/rules.py` 与 `validate.ts` 两处并各配测试；新的呈现决策分类器只依赖 `PresentationClassifier` 协议。

## 自由视图（HtmlView 覆盖）

自由视图是对官方 `HtmlView` 的 adapter 覆盖（`library.tsx` 用 `createLibrary` 注入 `HtmlViewComponent`），官方包不修改。它保持官方 iframe 语义：`sandbox="allow-scripts"`（无 `allow-same-origin`，因此源为 opaque，不能读宿主 DOM/Cookie/存储）、`srcDoc`、`referrerPolicy="no-referrer"`、`loading="lazy"`、高度限制 80–2400 px（省略时按内容自适应，初始 360 px，高度消息仅接受来自自身 iframe 的 `event.source`），占位文案为「正在准备自由视图…」，默认标题为「自由视图」。`eval` / `new Function` 由 CSP 无 `'unsafe-eval'` 禁止。

adapter 施加比上游更严格的 CSP（`free-view/policy.ts`，`buildFreeViewCsp`）：

- `default-src 'none'`、`connect-src 'none'`、`frame-src 'none'`、`object-src 'none'`、`form-action 'none'`、`base-uri 'none'`
- `script-src` / `style-src` 仅 `'unsafe-inline'` 加 adapter 固定库文件**完整 URL** 白名单；无按主机放行、无 Google Fonts、无任意外链图片
- `img-src data: blob:`、`media-src data: blob:`、`font-src data:`
- `trusted-types sextans-free-view; require-trusted-types-for 'script'`：只允许 adapter 策略名，策略把外部 URL 水槽限定在固定 URL 白名单内

固定库 URL 白名单（版本与 SRI sha384 固定在 `PINNED_LIBRARY_URLS`）：cdn.jsdelivr.net、unpkg.com 上的 three@0.160.0 `build/three.module.js` 与 3dmol@2.4.2 `build/3Dmol-min.js`；cdnjs.cloudflare.com 上的 three.js 0.160.0 `three.module.min.js` 与 3Dmol 2.4.2 `3Dmol-min.js`；esm.sh 上的 `three@0.160.0` 与 `three@0.160.0/es2022/three.mjs`。3dmol 在 esm.sh 上会拉取未固定的内部模块，因此不在白名单内，3Dmol 请使用其余三个主机。匹配为精确字符串相等：追加 query、fragment、额外路径或大小写/协议变化都会被拒绝。模型 HTML 中字面出现的固定 URL `<script src>` / `<link href>` 会在注入前自动补上 `integrity` 与 `crossorigin="anonymous"`。

渲染前预检（前端 `validate.ts` + 后端 `presentation/rules.py` 的 `FreeViewRule`）扫描每个 `HtmlView` 的 HTML 文本中的所有外部 URL（含 HTML 实体解码；W3C XML 命名空间 URI 作为标识符豁免），逐个要求精确命中固定白名单，否则降级/拒绝：前端错误码 `free_view_url`，后端 `rule=interface_free_view, code=FREE_VIEW_URL_NOT_ALLOWED`。`<meta http-equiv="refresh">` 在注入前被移除。

运行时护栏（`buildFreeViewGuardScript`，在模型 HTML 之前执行）：

- 创建唯一 Trusted Types 策略 `sextans-free-view`，暴露 `window.__SEXTANS_TRUST__`（`createScriptURL` / `createHTML`）；`createScript` 拒绝（不允许 eval）。策略只返回精确命中固定白名单的脚本 URL，`createHTML` 拒绝含白名单外/带 query/fragment URL 的 HTML。
- 受保护水槽：包装 `setAttribute`、`appendChild`/`insertBefore`/`replaceChild`、`innerHTML`/`outerHTML`/`insertAdjacentHTML`、`document.write`、`textContent`（script/style）、以及 `HTMLScriptElement.src`、`HTMLLinkElement.href`、`HTMLImageElement.src`、`HTMLIFrameElement.src`、`HTMLFormElement.action`、`HTMLObjectElement.data`、`HTMLEmbedElement.src`、`HTMLBaseElement.href` 等属性 setter；`iframe`/`frame`/`object`/`embed`/`base`/`form` 元素、`meta refresh` 及非白名单/追加 query/fragment 的 URL 被拒绝。
- 阻断 `fetch`、`XMLHttpRequest`、`WebSocket`、`EventSource`、`sendBeacon`、`window.open`，与 CSP 的 `connect-src 'none'` 双保险。
- 拦截链接点击（非 `#hash` 链接不导航），阻止顶层导航和弹窗（`sandbox` 无 `allow-top-navigation`/`allow-popups`/`allow-forms`/`allow-downloads`）。

**残余风险声明（如实）**：CSP 的源匹配忽略 query string，且同源世界内运行时构造的 URL 无法被完全拦截。上述预检 + Trusted Types + 水槽护栏覆盖了字面 URL、模板拼接经水槽注入脚本/样式/资源、以及 fetch/XHR/frame/form 等路径，但不宣称覆盖所有同源世界旁路（例如脚本直接写 `location` 触发的导航、非水槽 API 的旁路行为）。注入数据仅限用户本就可查看的记录（#153 接入），这是一个纵深防御边界而非完整外联保证。

## 只读交互闸门与「继续提问」

生成界面只读展示。程序中含 `Query(...)` / `Mutation(...)` 会被前后端拒绝（`statement_forbidden` / `INTERFACE_STATEMENT_FORBIDDEN`）；`Renderer` 不传 `toolProvider`，不执行任何前端工具，不注册浏览器端工具提供者；非确定性函数仍被拒绝。

唯一被转发的动作是「继续提问」（`@ToAssistant` → OpenUI `continue_conversation` 动作；`free-view/action.ts` 只接受该类型，`@OpenUrl` 等被校验拒绝，其他运行时动作事件被忽略）。流程：

1. 受控组件：用户点击带 `@ToAssistant("提议文本")` 的按钮，`Renderer.onAction` 的回调只把文本交给 `GeneratedInterface`，不直接发送。
2. 自由视图：模型只能在用户点击事件处理中调用 `window.__SEXTANS_CONTINUE_ASKING__(文本)`；注入脚本要求 `event.isTrusted` 手势（2 秒窗口）且 `navigator.userActivation` 不为 false，才向宿主 `postMessage({ type: "sextans-free-view-continue-asking", text, token })`。加载、重放、定时器或渲染表达式自动调用因无用户手势被忽略。宿主监听只接受 `event.source === 该 iframe 的 contentWindow` 且 `token` 等于该次挂载随机生成并只存在于注入脚本闭包中的值、文本非空且 ≤ 2000 字符的消息；伪造的直接 `postMessage` 因无 token 被忽略。
3. 宿主把提议文本显示为界面下方的原生可编辑确认框（`<textarea aria-label="继续提问内容">` + 「发送」/「取消」按钮，`data-continue-asking="prompt"`），不自动发送。用户编辑并点击「发送」后，经 `Workspace` 的 `sendText`（与 `Composer` 共用发送路径、幂等键、错误提示）作为新用户消息发给主助手；只读会话或 `sendContinueAsking` 拒绝时发送按钮禁用。
4. 自由视图内的输入控件只修改 iframe 本地临时状态，不产生任何写入；确认、编辑、拒绝、导出、取消、交接等写操作仍由原生组件经既有 REST 完成。

## 上下文与协作明细 surface（#159）

`InterfaceDescriptor` 新增可选字段 `surface`（`InterfaceSurface` 合同枚举，缺省 `message`，旧归档缺省按 `message` 处理；`packages/contracts` 的 `InterfaceDescriptor` 与 `packages/api-client` 同步，`make schemas` 维护快照）：

- 可选值：`message`（消息流，默认）、`hot_note`（热点笔记）、`memory_index`（语义记忆索引）、`activity_timeline`（活动时间线）、`team_board`（团队看板）、`review_detail`（审核明细）、`validation_detail`（核验明细）。
- **区域绑定**：非 `message` surface 的界面必须通过 `HtmlView` 的 `dataRef` 引用当前任务对应 kind 的权威记录（`hot_note→hot_note:<session_id>`、`memory_index→memory_index:<session_id>`、`activity_timeline→activity_timeline:<session_id>`、`team_board→team_board:<session_id>`、`review_detail→review_record:<session_id>`、`validation_detail→validation_report:<session_id>`）。后端 `SurfaceBindingRule` 在呈现决策阶段确定性拒绝不匹配的界面；前端 `surfaceBindingMatched` 在渲染前再次校验，绑定不匹配时降级为固定展示。
- **原生边界**：生成界面只展示明细内容，不能替代或改写原生状态——热点笔记版本/作者/修订元数据与原始事实链接、记忆索引的原始事实链接、审核结论（放行/需您确认/拒绝，`ReviewBar`）、查询与领域核验结论（`QueryRecordCard` / `ArtifactValidationReport`）、团队任务状态徽标与调整表单、活动时间线卡片（含失败 `role="alert"` 与原始依据详情）、原始档案诊断、人工确认卡片与交接对话框，以及工作台外壳/顶栏/任务树/输入框/订阅状态始终由宿主原生组件渲染。`MessageStream` 只渲染 `surface === "message"` 的界面到消息流；明细 surface 不会出现在消息流，各区域互不串扰。
- **接入位置**：`ContextPanel` 在「热点笔记」「语义记忆索引」区域用 `SurfaceInterface` 渲染可用的明细界面（渲染时替换该区域的固定详情正文，保留元数据与原始事实链接；否则保留固定详情并附降级提示），并把 surface props 传给 `TeamPanel`；`TeamPanel` 在「协作者团队」内渲染 `team_board` 明细并始终保留原生队友/任务看板/调整表单；`ActivityTimeline` 在「统一事件流」顶部渲染 `activity_timeline` 明细并始终保留原生时间线卡片；`MessageStream` 在审核区域后渲染 `review_detail` 与 `validation_detail` 明细，原生审核条、查询核验卡与产物核验报告始终保留。
- **降级**：无界面记录（旧会话）、`decision === "deny"`（不渲染界面，固定展示照常）、`downgrade`（固定展示 + `businessReason` 文案）、前端严格校验失败（未知组件/参数错误/内联数据/非法引用等，固定展示 + 通用降级文案）、或 `dataRef` 绑定不匹配（固定展示 + 通用降级文案）都不空白、不报错、不产生 `role="alert"`，且没有 iframe。降级文案位于 `[data-generated-surface="<surface>"][data-surface-state="fallback"]`；生成界面位于 `[data-generated-surface="<surface>"][data-surface-state="openui"]`。
- **关联与恢复**：`surface` 随 `interface.generated` 事件和归档的 `tool.result.output.descriptor` 保存；刷新或重放时 `interfacesFromArchive` 恢复带 `surface` 的界面记录，权威数据经既有 REST 投影（热点笔记、记忆索引、团队看板、产物、原始档案）与 SSE 事件重建，原生产物核验状态等审计状态继续由原生组件展示。
- **测试**：`WorkspaceContextSurfaces.test.tsx` 覆盖六个区域渲染、权威数据注入与凭据剥离、原生元数据/状态/失败警报保留、降级/非法程序/错误 kind/跨任务绑定、旧会话、区域隔离与归档恢复；`SurfaceInterface` 的判定逻辑在 `surface.test.ts`，`validate`/`archive`/`stream-interfaces` 覆盖 `surface` 校验与旧记录默认；`services/agent-runtime/tests/test_authoritative_data.py` 覆盖新 kind 的 Postgres 查询/跨任务/跨租户与 `SurfaceBindingRule`，`test_generative_interface.py` 覆盖工具 schema `surface` 枚举与明细 surface 的呈现决策；`apps/web/e2e/context-surfaces.e2e.ts` 在浏览器中验证六个区域、降级/错配与刷新恢复。

## dataRef 契约与权威数据注入（#153）

`HtmlView(html, dataRef, height?, title?)` 的 `dataRef` 是必需属性（`string | string[]`，非空、去重、最多 8 项、每项 ≤ 256 字符且不含控制字符）。

- **引用格式**：`<kind>:<record-id>`，`kind` 仅允许 `query_record`、`artifact`、`hot_note`、`team_board`、`memory_index`、`activity_timeline`、`review_record`、`validation_report`。`record-id` 以字母或数字开头，只含 `[A-Za-z0-9._:-]`，长度 ≤ 200。前端常量在 `free-view/data.ts`，后端常量在 `presentation/data_ref_format.py`，两者通过生成的白名单 `free_view.data_ref_*` 校验一致。
  - `query_record:<tool_call_id>`：当前会话中状态为 `success` 的查询（工具调用）记录，注入 `{ tool_call_id, tool_name, service, output }`。
  - `artifact:<artifact_uuid>`：当前租户、当前会话的产物，注入 `{ id, artifact_type, title, summary, payload, status, revision, refs, validation_state, validation_report }`（不暴露 `object_key` 与租户字段）。
  - `hot_note:<session_id>`（record-id 等于当前会话 id）：注入当前热点笔记 `{ session_id, version, revision_id, content, content_sha256, created_at }`。
  - `team_board:<session_id>`（record-id 等于当前会话 id）：注入 `{ tasks, messages }`。
  - `memory_index:<session_id>`（#159）：当前租户、当前会话的记忆索引，注入 `{ session_id, indexes: [{ index_id, version, reason, summary, tags, record_refs, content_sha256, actor_kind, actor_id, created_at }] }`（不暴露 `user_id`、`idempotency_key`、`tenant_id`）。
  - `activity_timeline:<session_id>`（#159）：当前会话的活动时间线条目，注入 `{ session_id, entries: [{ id, kind, actor_kind, actor_id, title, detail, created_at }] }`（不注入卡片原始依据 `raw`）。
  - `review_record:<session_id>`（#159）：当前会话的审核记录，合并原始档案 `review.decided` / `tool.result` 与流中的实时审核记录，注入 `{ session_id, reviews: [{ tool_call_id, tool_name, service, decision, reason, rule, review_mode, status, input, output, error, duration_ms }] }`（凭据剥离后输出）。
  - `validation_report:<session_id>`（#159）：当前会话的核验明细，注入 `{ session_id, artifacts: [{ id, artifact_type, title, validation_state, validation_report, status, revision }], query_records: [{ tool_call_id, tool_name, service, validation }] }`；`artifacts` 来自当前租户/当前会话产物投影，`query_records` 来自状态为 `success` 且 `output.validation` 存在的工具记录（原始档案 `tool.result` 作为刷新回退）。
- **宿主注入**：`Workspace` 通过 `createFreeViewDataResolver` 从当前任务状态（`stream.reviews` 的成功工具记录、原始档案 `tool.result` 作为刷新回退、`stream.artifacts`、`stream.hotNote`、`teamBoard`、`stream.memoryIndexes`、`stream.collaboration.activities`）构造 resolver 并传给 `MessageStream → GeneratedInterface` 及上下文/协作区域的 `SurfaceInterface`。解析结果固定为 `{ refs: string[], records: [{ ref, kind, id, data }] }`，在 `srcDoc` 的模型 HTML 与模型脚本之前以 `window.__SEXTANS_DATA__ = <安全转义 JSON>`（转义 `<`、U+2028/U+2029）写入。任一引用缺失、格式错误、跨任务、租户不符、空或当前无任务/租户时整次解析失败，`HtmlView` 渲染「数据引用暂不可用，无法显示自由视图。」占位且不挂载 iframe；`GeneratedInterface` 默认 resolver 同样是失败关闭（`unavailableFreeViewDataResolver`）。凭据形字段（authorization/cookie/token/secret/credential/password/api_key/private_key 及 `_secret` 等后缀）在注入前递归剥离。
- **前端校验失败码**：缺失/空 `dataRef` → `missing_data_ref`；格式错误或未知 `kind` → `invalid_data_ref`；外部 URL 不在白名单 → `free_view_url`；模型 HTML 内联任务数据 → `inline_data`。校验失败走既有界面降级（纯文本，不空白、不报错）；记录解析失败走自由视图占位。
- **内联数据检测**（`inline-data.ts` / `inline_data.py` 同规则）：确定性拒绝坐标三元组（两组及以上 `[x,y,z]`、高精度三元组、`{x,y,z}` 对象、`Vector3/vec3/set(...)`）、数值数组或对象记录、SMILES 字符串/可见文本、带 ≥2 位小数的可见科学数值；布局 CSS、读取 `window.__SEXTANS_DATA__` 的渲染脚本、普通 DOM 循环与 SVG 路径不误报。后端规则 `FreeViewInlineDataRule`（`rule=interface_free_view, code=FREE_VIEW_INLINE_DATA`）在确定性阶段拒绝。
- **后端校验**：`FreeViewRule` 检查 `HtmlView` 实参（缺失 `dataRef`、外部 URL、白名单外 URL、非字面量等）；`FreeViewInlineDataRule` 检查字面量 HTML 内联数据；`SurfaceBindingRule` 在 `recheck` 阶段校验明细 surface 的 `dataRef` 绑定（`SURFACE_DATA_REFERENCE_MISMATCH`）；`AuthoritativeDataRule` 在 `recheck` 阶段核验 `DataReference` 存在性（`AUTHORITATIVE_DATA_NOT_FOUND` 等业务拒绝文案）。三个失败码前端 `missing_data_ref`/`free_view_url`/`inline_data` 与后端确定性规则对齐。

## 产物展示迁移（#158）

- **数据关键内容走自由视图 + dataRef**：候选分子、候选配方、实验方案与产物卡片内容的展示由绑定到该产物的生成界面承担。模型用 `HtmlView` 展示产物时，`dataRef` 写 `artifact:<artifact_id>`（产物 id 取自工具结果中的 `artifact_card.artifact_id`）；宿主按当前租户/当前任务注入权威产物记录（`artifact_type/title/summary/payload/status/revision/refs/validation_state/validation_report`，凭据字段剥离），模型只写渲染与交互脚本，不得把数值、结构、配比、工艺参数、步骤、物料清单或文献依据转写进受控组件参数。`artifact.created` 携带的 `validation_state` / `validation` 同步写入前端产物状态，供原生核验展示与自由视图注入使用。
- **关联映射**：`apps/web/src/generative-ui/artifact-binding.ts` 只从程序里 `HtmlView` 的字面量 `dataRef` 提取 `artifact:<id>`。仅当界面恰好引用当前任务中的一个产物时，才绑定到该产物卡片（多个界面绑定同一产物时最后一条生效）；引用多个产物、引用缺失产物或不引用产物的界面保持独立渲染，不抢占任何产物卡片。绑定只依赖稳定的 artifact id，不按标题、顺序或内容猜测，避免多个 artifact/记录混淆。
- **原生边界**：产物卡片的外壳、标题、状态徽标、`ArtifactRevision`、`ArtifactValidationReport`（核验通过/失败、规则覆盖与原始报告）、确认/编辑/拒绝按钮、原生编辑表单与实验方案导出按钮始终由原生组件渲染。生成界面仅替换 `ArtifactCardShell` 内的数据关键内容；进入编辑时让位于原生编辑表单，保存后恢复生成界面，确认/编辑/拒绝仍经既有 REST。
- **降级**：绑定的界面被降级/拒绝、校验不通过、渲染异常，或没有生成界面（旧会话、历史产物）时，卡片内容回退到既有固定组件（`MoleculeCandidatesCard` / `FormulationCandidatesCard` / `ExperimentPlanCard`），不空白、不渲染额外的纯文字降级条；原生控件与核验状态保持不变。刷新/重放从原始运行记录恢复绑定界面，并按当前产物状态重新注入权威数据。
- **路由提示**：生成提示词（`prompt.ts`，版本 `sextans-openui-prompt-2026-12-28.v5`）与运行时主助手提示（`skills/prompt.py`）要求数据关键内容走自由视图 + `dataRef`，不得用受控组件转写产物数据；运行时呈现分类器提示（`presentation/classifier.py`）同步强调该路由，对以受控组件字面量转写数据关键内容的程序倾向降级。
- **测试**：Vitest `WorkspaceArtifactDisplay.test.tsx` 覆盖四类产物的生成界面渲染、权威数据注入、原生控件/核验状态保持、降级/非法程序/旧会话回退、多产物关联、编辑与确认流程、刷新档案恢复；`stream-artifacts.test.ts` 覆盖 `artifact.created` 的核验字段；E2E `generated-interface.e2e.ts` 的「产物展示迁移」覆盖渲染与刷新恢复、降级回退与多产物绑定。

## 查询记录展示迁移（#157）

查询记录的结果表、对比、图表与文献依据属于数据关键展示，统一由 `HtmlView` 自由视图通过 `dataRef`（`query_record:<tool_call_id>`）读取权威载荷渲染；不用受控组件把查询结果或文献依据转写为程序字面量。

- **提示词与呈现决策路由**：中文系统提示词（`prompt.ts` 生成产物）与 `LlmPresentationClassifier.SYSTEM_PROMPT` 明确要求查询记录展示使用自由视图 + `dataRef`；文献依据逐项来自权威载荷（`window.__SEXTANS_DATA__` 中该记录的 `output`，如 `passages`/`passage`），保留标题、来源类型、作者/申请人、年份、标识符、原文位置与摘录，可追溯到原文来源且不得补写、改写、替换或合并文献条目；查询记录 `dataRef` 的 `data` 是 `{ tool_call_id, tool_name, service, output }`，`output` 为权威载荷。分类器对用受控组件转写查询记录数据判为降级，对补写/改写/替换/合并文献依据判为拒绝。主助手提示词（`skills/prompt.py`）的 `generate_interface` 工具说明同步该路由。
- **关联映射**（`apps/web/src/generative-ui/query-record.ts`）：`queryRecordIdsFor` 从校验通过的程序的 `HtmlView` `dataRef` 解析 `query_record` 引用（程序校验失败时按字面引用解析，使失败界面仍在对应记录原位降级）；`bindQueryRecordInterfaces` 把只引用一个查询记录的界面绑定到该记录的工具调用 id，同一记录有多个界面时以后者为准；引用多个查询记录或无查询记录引用的界面保持独立渲染，避免跨记录串扰。`MessageStream` 只把与当前消息流中存在的查询记录匹配的绑定界面收入记录位置，其余界面继续独立渲染（刷新后没有查询记录事件时，归档界面仍从原始运行记录独立恢复并注入权威数据）。
- **替换与降级**：`GeneratedQueryRecord` 在界面记录决策为 `allow` 且前端严格校验通过时，用生成界面替换 `QueryRecordCard` 的启发式结果表/证据正文（`query-generated` 插槽），记录卡片仍是原生外壳（服务/查询名/状态/耗时、摘要与领域核验结论/问题/范围）；决策为 `downgrade`/拒绝、校验不通过（含 `missing_data_ref`、非法格式、内联任务数据等）、没有界面或渲染期出错时回退到既有启发式 `QueryRecordCard` 并保留 `GenerateInterface` 的降级/拒绝业务文案。没有生成界面事件时行为与旧会话一致。`generate_interface` 自身的工具调用不再渲染为查询记录卡片。
- **审计关键状态原生保持**：`ReviewBar`（放行/需您确认/拒绝）与 `QueryRecord` 的原生领域核验（通过/带警告通过/未通过/无法判定/未覆盖）始终由原生组件渲染；生成界面只能出现在其下方，不能替换或改写它们。
- **测试**：`apps/web/src/generative-ui/query-record.test.ts`（引用解析、单/多引用绑定、可用性）、`WorkspaceQueryRecordDisplay.test.tsx`（生成界面替换启发式、原生审核与核验保留、多记录隔离、`generate_interface` 不自成查询记录、文献依据逐项来自注入的权威载荷且模型 HTML 不含证据字面量、降级/非法/内联数据回退、无界面原样、刷新经档案恢复）、`generated-interface.e2e.ts` 的「查询记录展示迁移」；运行时 `test_generative_interface.py` 与 `test_presentation_classifier.py` 校验提示词与分类器路由。

## 安全回归测试

- 单元测试：`apps/web/src/generative-ui/free-view/policy.test.ts`（固定 URL 精确匹配、query/fragment/额外路径/非白名单主机拒绝、CSP 指令、SRI 注入、数据转义注入、高度 clamp）、`HtmlView.test.tsx`（`sandbox="allow-scripts"` 无同源、`referrerpolicy`、中文占位/标题、高度缩放、`event.source` 校验、`dataRef` 归一化）、`validate.test.ts` / `GeneratedInterface.test.tsx`（`missing_data_ref`、`invalid_data_ref`、`free_view_url`、`inline_data`、动作白名单、原生确认发送、只读禁用）、`inline-data.test.ts` / `data.test.ts` / `WorkspaceFreeViewData.test.tsx`（内联数据检测、引用解析与凭据剥离、多引用、跨租户/跨任务/缺失占位、刷新恢复）、`services/agent-runtime/tests/test_generative_interface.py` 与 `test_authoritative_data.py`（后端同规则、权威记录数据库查询、审核门集成）。
- E2E：`apps/web/e2e/generated-interface.e2e.ts` 的「自由视图与只读交互闸门」覆盖沙箱属性与 CSP、Trusted Types 策略名限制与查询串拒绝、白名单外 CDN 与 wrong-path、追加 query/fragment 的字面量与运行时水槽插入（script/style/innerHTML）、fetch/XHR/frame/form 无请求、输入控件不写入、加载与重放自动发送被忽略、刷新重放重新渲染、缺失 `dataRef` 与字面非法 URL 降级、多引用注入与刷新恢复、缺失权威记录占位、内联任务数据降级、凭据不泄露。
