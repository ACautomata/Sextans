# 生成式界面（OpenUI 适配层）

生成式界面通过适配层接入官方 OpenUI 包，不 fork、不剪裁官方组件库。业务术语见 `GLOSSARY.md` 的「生成式界面」小节，架构决策见 `docs/adr/0012-generative-ui-by-openui.md`。

## 锁定的依赖

`apps/web/package.json` 中以精确版本锁定（`pnpm-lock.yaml` 同步）：

- `@openuidev/react-lang` 1.4.2
- `@openuidev/intelligent-ui-library` 0.0.7
- `@openuidev/lang-core` 1.4.2
- `zod` 4.6.7

固定版本只用 `--save-exact` 写入（不要加 `^` / `~`）；`apps/web/src/generative-ui/version-pinning.test.ts` 与后端 `TestTerminologyLocalizationAndVersionPinning` 校验 `package.json`、`pnpm-lock.yaml`、`library.tsx` 常量、合同常量与生成产物互相一致。

安装与运行时遥测默认关闭：

- 根 `package.json` 的 `pnpm.onlyBuiltDependencies` 为空（依赖 postinstall 不执行），`OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1` 同时阻止安装/CLI 遥测；本地安装建议用 `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm install`。
- `apps/web/package.json` 的所有 Node 入口脚本（`dev`/`build`/`preview`/`test`/`typecheck`/`e2e*`/`generate:openui*`/`verify:openui-build`）、`Makefile` 的 `openui`/`openui-check`/`openui-build-check`/`openui-build-verify`、`apps/web/Dockerfile`、CI 的 `web`/`e2e-smoke` 任务都设置 `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1`。
- 上游 `@openuidev/lang-core` 运行时遥测还需 `OPENUI_RUNTIME_TELEMETRY_ENABLED=1` 才开启，且浏览器环境不发送；Node 构建脚本已被上述环境变量关闭。

Devtools：`apps/web/src/generative-ui/devtools-guard.ts` 在导入 `@openuidev/react-lang` 之前设置 `Symbol.for("openui.devtools.autoMount")`，开发模式不自动挂载；生产构建由上游 `NODE_ENV === "development"` 条件死代码消除 devtools 引导。`make openui-build-check`（本地；CI 在 `pnpm build` 后执行 `make openui-build-verify`）会构建并扫描全部 `dist` 文本资源（`apps/web/src/generative-ui/build-guard.ts` + `verify-build.node.ts`），出现 `@openuidev/devtools`、`data-openui-devtools`、`OpenUIDevtools`、`__autoMounted`、`devtools.browser` 即失败（仅允许我们设置的 guard symbol 名称）。

## 适配层文件

- `apps/web/src/generative-ui/library.tsx`：加固后的受控组件库——移除非确定性函数 `Random/Pick/Shuffle/Now/Today`；移除官方自由视图 `HtmlView`（新组件库与生成白名单均不含 `HtmlView`）、注册受控 `Molecule3D`（不剪裁官方库、不 fork）；替换全部组件/分组/函数/notes 的中文描述与函数说明；通过同 props 包装覆盖可见英文默认文案（`Select`/`Input`/`TextArea`/`Flashcard`/`Timer`/`YouTube`）；接入 `Code`/`Carousel` 与 `Input`/`DatePicker`/`Timer`/`Popover` 的本地化渲染器，并覆盖 `FormatDate`/`Format` 的中文输出。
- `apps/web/src/generative-ui/localization.ts`：官方库 52 个组件、6 个组件分组及 notes、54 个确定性函数、14 个内置函数的中文描述/规则文案；适配层在缺失任何条目时直接抛错，避免上游升级后静默回退英文。
- `apps/web/src/generative-ui/localized-components.tsx`：官方 `Code` 与 `Carousel` 的本地化覆盖渲染器（中文默认语言/复制按钮与状态、中文上一项/下一项与区域标签），保留官方组件 schema 与 props 契约。
- `apps/web/src/generative-ui/localized-controls.tsx`：官方 `Input` / `DatePicker`（含日历）/ `Timer` / `Popover` 的 adapter 覆盖渲染器，使用 `@openuidev/react-lang` 公开 hooks 与原生控件实现中文占位、中文数字校验「请输入数字」、中文日历（月份/星期/年月选择/上个月/下个月）、中文日期格式与范围约束错误、中文规则错误、中文倒计时按钮（开始/暂停/继续/重置）以及未命名触发器的「查看详情」无障碍标签；保留上游组件 schema 与 props 契约。
- `apps/web/src/generative-ui/localized-functions.ts`：`FormatDate` 与 `Format` 的 adapter 函数实现覆盖（`zh-CN` 日期/时间/数字/紧凑格式输出，如 `2026年10月9日`、`120万`），只替换函数实现，不修改上游包与 schema。
- `apps/web/src/generative-ui/Molecule3D.tsx` / `molecule3d-projection.ts`：受控三维分子视图组件（#175）与纯函数 3D→2D 投影（见「受控 3D 分子视图（#175）」小节）。
- `apps/web/src/generative-ui/program-source.ts`：程序源码与解析树的共享扫描工具（`splitProgram`、`walkElementNodes`、`freeViewLiteralDataRefs`，自由视图组件名统一取自 `FREE_VIEW_COMPONENT`），供 `validate.ts`、`legacy/validate.ts` 以及仅限 `archived === true` 旧归档的 `query-record.ts` / `artifact-binding.ts` 绑定回退复用，避免重复 tokenizer/遍历；`FREE_VIEW_COMPONENT` 统一取自 `legacy/policy.ts`（`query-record.ts` 与 `program-source.ts` 只导入不另写硬编码，`localized-controls.tsx` 不再引用 `HtmlView`）。
- `apps/web/src/generative-ui/build-guard.ts` / `verify-build.node.ts`：生产构建的纯扫描规则与 Node 校验脚本（devtools 引导泄漏、入口文件与最大 chunk 报告）。
- `apps/web/src/generative-ui/continue-asking.ts`：继续提问动作白名单与上限常量（`continueAskingFromAction` 只接受 `continue_conversation` 并转为原生继续提问确认，`CONTINUE_ASKING_MAX_CHARS = 2000`；从原 `free-view/action.ts` 迁入通用层，不依赖 `legacy/`）。
- `apps/web/src/generative-ui/legacy/`（原 `free-view/` 目录整体迁入，仅供旧归档只读回放）：`library.ts`（在 `generativeLibrary` 基础上追加 `HtmlViewComponent` 的 `legacyLibrary`）、`validate.ts`（`isLegacyFreeViewProgram` 与 `validateLegacyInterface`，返回 `dataRefs`）、`policy.ts`（固定库 URL 白名单与 SRI、严格 CSP、URL 预检、数据转义注入、Trusted Types 策略与受保护水槽/高度测量脚本）、`HtmlView.tsx`（`sandbox="allow-scripts"`、`srcDoc`、`referrerPolicy="no-referrer"`、高度 80–2400 px、必需 `dataRef`）、`data.ts` / `context.ts`（`dataRef` 格式、`createFreeViewDataResolver` 凭据字段剥离与宿主桥 `FreeViewContext`）、`inline-data.ts`、`fixture.ts`（旧 3D 自由视图示例，仅供测试）。新路径从不导入 `legacyLibrary` 或挂载 `HtmlView`。
- `apps/web/src/generative-ui/prompt.ts`：中文系统提示词（`PROMPT_VERSION` `sextans-openui-prompt-2026-12-29.v14`；静态只读，绑定与 Query/Mutation 关闭；只含受控组件转写 + `source_tool_call_ids` 标注、文献 `Quote`、主动受控 `Molecule3D` 3D 规则与示例、六区域原生边界、中文日期/数字格式说明；全文不含 `HtmlView`、`dataRef`、`自由视图`、`__SEXTANS_DATA__` 或 CDN URL）。
- `apps/web/src/generative-ui/validate.ts`：新路径渲染前严格校验与降级判定——`validateProgram` 先扫描非注释代码中的 `HtmlView` 调用或 `dataRef` / `__SEXTANS_DATA__`（命中即返回 `free_view_forbidden`），再做 OpenUI 严格解析、组件/函数白名单、动作白名单与禁用词检查（`@OpenUrl` 被接受但不执行，`@Run` 为 `action_forbidden`）；不含 `HtmlView` 的 `dataRef` 预检，解析器缓存按 library 实例隔离。
- `apps/web/src/generative-ui/GeneratedInterface.tsx`：`ThemeProvider` + `Renderer` 渲染、继续提问原生确认输入与错误边界兜底；仅当 `record.archived === true` 且 `isLegacyFreeViewProgram` 为真时使用 `legacyLibrary` + `validateLegacyInterface` 并提供 `FreeViewContext`（有 `source_tool_call_ids` 时禁用 `dataRef` resolver），其余界面一律走受控 `generativeLibrary` 且不挂载任何数据解析上下文；`decision !== "allow"`、校验失败或渲染异常时回退 `fallback`（或 `data-generated-interface="fallback"` 区块）并附中文业务理由 `businessReason`（无 `role="alert"`）。
- `apps/web/src/generative-ui/archive.ts`：从原始运行记录的 `tool.result` 派生界面（含 `surface` 与 `archived: true` 标记，旧记录 `surface` 缺省 `message`），用于刷新/归档恢复；`mergeInterfaces` 在同 `interfaceId` 合并时保留归档项的 `archived: true`。
- `apps/web/src/generative-ui/surface.ts` / `LegacySurfaceReplay.tsx`：`surface` 字面类型判定与旧归档任务隔离核对（`descriptorSurface` / `surfaceBindingMatched`），以及旧归档非 `message` surface 记录的只读回放组件（`LegacySurfaceReplay`）；`SurfaceInterface.tsx` 与 `DetailReplacement.tsx` 已在 #177 删除。
- `apps/web/src/generative-ui/query-record.ts`：查询记录与生成界面的关联映射（优先按 `source_tool_call_ids` 绑定；仅当 `archived === true` 的旧自由视图归档才回退解析 `dataRef` `query_record:<tool_call_id>`；新路径 `HtmlView` 程序判为不可用）。
- `apps/web/src/components/GeneratedQueryRecord.tsx`：查询记录位置的生成界面/启发式降级选择（生成界面渲染失败回退启发式）。
- `apps/web/src/generative-ui/generate-openui.node.ts`：构建期生成脚本。

## 生成产物（已提交）

`make openui`（等价于 `pnpm --filter @sextans/web generate:openui`）从适配层重新生成并写出四个文件：

- `apps/web/src/generative-ui/generated/openui-spec.json`：静态 spec 与白名单元数据。
- `apps/web/src/generative-ui/generated/system-prompt.zh.txt`：中文系统提示词。
- `services/agent-runtime/runtime/app/presentation/generated/openui-library.json`：运行时确定性校验使用的白名单（组件、函数、内建函数、允许/拒绝动作、非确定性函数、`removed_components: ["HtmlView"]`、禁用词、长度上限与降级软上限 `program_downgrade_chars`；不含 `free_view` 策略段，`free_view` 常量仅保留在前端 `legacy/policy.ts` 与后端旧规则兼容常量中）。
- `services/agent-runtime/runtime/app/presentation/generated/system-prompt.zh.txt`：运行时注入主助手系统提示词的同一份中文提示词。

当前提示词版本为 `sextans-openui-prompt-2026-12-29.v14`（`apps/web/src/generative-ui/prompt.ts` 的 `PROMPT_VERSION`）。`make openui-check` 与 `apps/web/src/generative-ui/generated-artifacts.test.ts` 校验提交产物与适配层一致（含 spec 摘要和提示词摘要）；运行时 `InterfaceLibrary` 还会校验白名单与合同的库名/版本/信封版本及提示词摘要。`make openui-build-check` 额外构建生产包并验证 devtools 已被排除。

## 升级 OpenUI 的流程

1. 用 `--save-exact` 修改 `apps/web/package.json`；至少同步以下四处版本：`@openuidev/react-lang`、`@openuidev/intelligent-ui-library`、`@openuidev/lang-core`、`zod` 的精确版本 → `apps/web/src/generative-ui/library.tsx` 的 `LIBRARY_VERSION`/`REACT_LANG_VERSION`/`LANG_CORE_VERSION` → `packages/contracts/src/sextans/contracts/generative_ui.py` 的 `INTERFACE_LIBRARY_VERSION`。任何一处漏改都会被 `version-pinning.test.ts` 与后端版本测试拦截。
2. 运行 `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm install` 更新 `pnpm-lock.yaml`；确认锁文件 importer specifier 为不带 `^`/`~` 的精确版本，且 `pnpm.onlyBuiltDependencies` 仍为空。
3. 核对上游变更：新增/移除的组件、函数、组件分组、notes、默认文案与可见英文文案。更新 `localization.ts`（适配层在描述/分组/notes/函数缺失时会抛错）与 `library.tsx` 的 `REMOVED_COMPONENTS`、`BUILTIN_FUNCTIONS`、`ALLOWED_ACTIONS`/`DENIED_ACTIONS`、`DEFAULT_PROP_OVERRIDES`；如有新的可见英文文案，在 `localized-components.tsx`、`localized-controls.tsx`、`localized-functions.ts` 或默认 props 覆盖并扩展 `localization.test.tsx`，确实无法安全覆盖的更新「术语与本地化」下的已知未覆盖清单与原因。
4. `prompt.ts` 的 `localizeUpstreamPrompt` 对上游英文段落的替换带存在性断言（缺少 `## Syntax Rules`、`## Component Signatures`、`## Built-in Functions`、`## Action — Button Behavior`、`## Hoisting & Streaming`、`## Important Rules`、`## Final Verification` 或任一内置函数行会直接抛错）；按上游变化同步中文规则、内置函数描述与 `PROMPT_VERSION`（当前 `sextans-openui-prompt-2026-12-29.v14`）。固定库 URL 与 SRI 只在 `legacy/policy.ts` 维护（仅供旧归档回放），不跟随上游白名单变化；检查上游 `HtmlView` 的沙箱/高度语义，必要时同步 `legacy/` 覆盖组件。
5. 运行 `make openui` 重新生成 spec、白名单与提示词；若信封/合同变更再运行 `make schemas` 更新快照。
6. 依次运行 `make openui-check`、`pnpm --filter @sextans/web test`（含 spec/提示词漂移、术语、本地化、版本绑定、严格解析回归）、`uv run pytest`（运行时加载与提示词/禁用词/版本校验）、`make check`、`make openui-build-check` / `make openui-build-verify`（产物构建 + devtools 扫描 + chunk 大小）与 `make e2e`。PR 中记录版本变化、`prompt_version`、主要 chunk 大小与任何新增未覆盖文案/残余风险。
7. 若仓库内有可靠性样本（`evals/` 或 issue #147 结果），重跑一次确认合法率不回退。

## 呈现决策审核门

`generate_interface` 工具调用与其它工具一样进入 `ReviewCoordinator.auto_review`，由 `PresentationGate` 给出 `allow` / `downgrade` / `deny`：

- **确定性规则先执行**（`presentation/rules.py`）：信封版本与参数 schema（`GenerateInterfaceInput`）、`Query`/`Mutation` 拒绝、受控组件非确定性函数拒绝、构建期白名单内的组件/函数/动作（`@OpenUrl` 在白名单内被接受，`@Run` 被拒绝）、禁用词、根组件、程序长度上限（超过 12000 字符拒绝；超过 8000 字符且未超上限降级为文字说明），来源标注存在且格式合法（`SourceAnnotationRule`）、新路径 `HtmlView`/`dataRef` 拒绝（`FreeViewForbiddenRule`）。确定性规则给出 `deny` 或 `downgrade` 时不再调用分类器。`GenerateInterfaceInput` 合同校验器只接受 `surface == "message"`（缺省即 `message`）；非 `message` 的 `surface` 由 `MessageSurfaceRule`（`rule=interface_surface, code=INTERFACE_SURFACE_FORBIDDEN`）在确定性规则阶段拒绝（不调用分类器、不执行工具、不发出 `interface.generated`）。`PresentationGate.evaluate` 不导入也不特判具体规则类：遇到合同 `ValidationError` 时尝试用 `InterfaceDescriptor`（兼容非 `message` surface 枚举）解析并委托注入的 `PresentationRuleSet` 检查，由规则集给出对应违规，仍无违规才返回 `INVALID_INTERFACE_ENVELOPE`。`SurfaceBindingRule` 与 `SURFACE_DATA_REFERENCE_MISMATCH` 已在 #177 移除。门在只读原始档案加载 `source_results`（按 `descriptor.source_tool_call_ids`）之后、调用分类器之前，执行来源比对规则集（默认含 `ConformerCoordinateRule`）；来源记录缺失/截断或不完整时直接 `hard_deny`，坐标不一致同样 `hard_deny`（`rule=interface_conformer, code=CONFORMER_COORDINATE_MISMATCH`），不受分类器或用户意图覆盖。所有规则统一实现异步 `PresentationRule.check(descriptor, PresentationRuleContext)` 协议，由 `PresentationRuleSet` 组合。`SourceToolResult.usable` / `SourceToolResult.failure()` 统一判定来源可用性并给出具体失败码与业务文案。`PresentationGate.recheck` 执行与 `review` 前半段完全相同的确定性规则 + 只读来源档案可用性 + `source_rules` 硬比对（不调用 LLM 分类器），无违规时返回 `(descriptor, None)`；旧的 `context_rules` 参数已移除。
- **接口依赖与组合根**：`PresentationGate` 只依赖 `InterfaceSpec`、`PresentationRuleSet`、`PresentationReasonPolicy`、可选 `PresentationClassifier`、`SourceToolResultReader` 与 `PresentationRules` 配置协议/值对象，不读盘、不导入或构造具体规则类；`ReviewCoordinator` / `ExecutionStack` / `ReActGraph` 依赖 `PresentationReviewer` 协议。具体实现 `InterfaceLibrary`（文件加载/JSON 解析）与 `PresentationGateFactory` 位于外层 `interface_library.py` / `presentation_runtime.py`，由 `main.py` 组合根注入；`InterfacePresentationReview` 承担 `generate_interface` 的呈现门特判与统一 `PresentationContext`（含 `actor_id`）。
- **来源标注与只读回档端口**：`SourceAnnotationRule` 在确定性阶段要求 `descriptor.source_tool_call_ids` 非空且格式合法（`SOURCE_ANNOTATION_MISSING` / `SOURCE_ANNOTATION_INVALID`，最多 16 项）。`PresentationGateFactory.build(classifier=..., source_reader=..., rules_config=..., source_rules=...)` 是可注入接缝：`source_reader` 实现 `SourceToolResultReader` 协议（`read(tool_call_id, context)`），`rules_config` 为 `PresentationRules`（未显式传入时工厂经 `PresentationRulesConfigLoader` 加载仓库版本化配置 `services/agent-runtime/config/presentation_rules.json`，使所有新决策都带 `rules_version`/`rules_source`），`source_rules` 默认注入 `ConformerCoordinateRule()`。`main.py` 的 lifespan 注入 `PostgresSourceToolResultReader(archive_pool, objects, catalog)`（`authoritative_records.py`）：只读查询当前租户、当前会话的 `tool.result` 原始档案（Postgres + MinIO，校验哈希与完整性），通过 inner 协议 `McpToolClassifier`（`is_mcp_tool(name)`，由 `ToolCatalog` 结构化满足，无 `ToolCatalog.default()` 隐式解析）排除非 MCP 工具。来源记录未找到、被截断、不完整、读取失败或未配置 reader 都在分类器之前确定性 `hard_deny`（`SOURCE_RECORD_MISSING` / `SOURCE_RECORD_TRUNCATED` / `SOURCE_RECORD_INCOMPLETE` / `SOURCE_RECORD_UNAVAILABLE`），业务文案不泄露内部细节（归档里保留 `presentation.code`）。旧 `AuthoritativeDataRule` / `PostgresAuthoritativeRecordQuery` / `FreeViewDataReferenceExtractor` 已随 #178 删除。
- **可插拔分类器与失败关闭**：`PresentationClassifier` 协议只要求 `async classify(descriptor, context) -> PresentationOutcome`。`LlmPresentationClassifier` 使用 `ModelPurpose.PRESENTATION_REVIEW`（`PRESENTATION_REVIEW_*` 配置，与主助手/自动审核分别可配），两阶段执行：先偏阻塞的 yes/no 快速初筛（`FILTER_SYSTEM_PROMPT`），命中项再进入带推理的中文复核（`SYSTEM_PROMPT`），输出 JSON `{decision, reason, rule_tier}`（`rule_tier` 可省略）。`ScriptedPresentationClassifier` 用于脚本模式与测试。超时（`PRESENTATION_CLASSIFIER_TIMEOUT_SECONDS`，默认 15 秒）、调用异常、输出不可解析或非法决策一律失败关闭为 `deny`（不是 `downgrade`）：`decision=deny`、`rule=classifier_unavailable`、`source=classifier_unavailable`、`rule_tier=hard_deny`，`code` 分别为 `CLASSIFIER_TIMEOUT` / `CLASSIFIER_UNAVAILABLE` / `CLASSIFIER_UNPARSEABLE`（分类器内部解析失败）或 `CLASSIFIER_INVALID_DECISION`（门收到非明确结论），不渲染界面。`PRESENTATION_CLASSIFIER_ENABLED=false`（即未注入分类器）时只走确定性规则与来源硬比对，通过则 `deterministic_allow`。分类器 verdict 省略或给出非法 `rule_tier` 时，门按决策补齐合法档位（`deny`→`hard_deny`、`downgrade`→`soft_deny`、`allow`→`allow`）；`gate.finalize` 统一清洗业务理由并补齐档位、`source`（缺省 `rules`）、`rules_version` 与 `rules_source`。
- **业务文案与审计分离**：`PresentationOutcome.reason` 是面向业务人员的文案；`rule`、`code`、`source`（`rules` / `classifier` / `classifier_unavailable`）、`classifier`（模型名）是内部审计字段。`PresentationReasonGuard` 会把含禁用词或内部标识（如 `classifier`、`分类器`、`openui`、`presentation_classifier`）的理由替换为该决策的默认业务文案；前端 `GeneratedInterface.tsx` 的 `businessReason` 再做一次防御。界面只渲染 `reason`，`rule`/`code` 不得出现在可见文案中。
- **拒绝与重试熔断**：呈现门判 `deny`（含确定性拒绝、来源拒绝、分类器 `deny` 与失败关闭）不升级人工门、不执行工具、不产生 `interface.generated`；同一用户回合内连续 3 次或累计 10 次呈现拒绝后 `PresentationDenialCounter` 判定熔断（`denials.interrupted`），后续 `generate_interface` 调用短路返回 `retry_limit_outcome`（`code=PRESENTATION_RETRY_LIMIT`、`rule_tier=hard_deny`、`source=rules`、`classifier=None`、携带该调用的 `source_tool_call_ids` 并经 `finalize` 补齐 `rules_version`/`rules_source`），工具结果带 `retryable=false` 并提示模型改用文字汇报，回合标记 `presentation_turn_aborted=true`；主助手的工具消息（`ToolMessageBuilder.denied`）返回结构化原因（`decision: deny`、`reason`、`error.details.rule/review_code`、`presentation`），模型可据此改写或说明。
- **降级**：工具正常完成，事件 `interface.generated` 带 `decision: downgrade` 与业务理由（确定性 `ProgramDowngradeRule` 的超长降级 `rule_tier=soft_deny`；降级决策不渲染 OpenUI 程序）；前端 `GeneratedInterface` 渲染纯文本理由，不渲染 OpenUI 程序，消息流中原有启发式表格/审核状态保持可用。
- **人工确认/编辑后的重检**：`generate_interface` 呈现门放行或降级后仍可能因 `review_mode=manual` 等通用审核规则进入人工确认门（`ESCALATE`）。用户确认或编辑后，`InterfacePresentationReview.recheck_after_gate` 调用 `PresentationReviewer.recheck` 重跑确定性规则 + 只读来源档案 + `source_rules`（不重复调用 LLM 分类器）：来源缺失/截断、坐标不一致或其他 `hard_deny` 即使人工确认/编辑也覆盖为 `deny`（`decision` 为 `deny`、`reason`/`rule`/`code` 取呈现拒绝值，`presentation` 保留完整审计，不发出 `interface.generated`、不执行工具）。未改参数（`CONFIRM`）且重检通过时保留原呈现审计（含真实分类器结论、`classifier` 标识与 `source_tool_call_ids`，不覆写为空白 `deterministic_allow`）；改参数（`EDIT`）且重检通过时记录 `deterministic_allow(source_ids)`（`source=rules`、`classifier=None` 表示本次未跑分类器，携带编辑后来源 id 与 `rules_version`/`rules_source`），原分类器审计不会被冒充或清空。重检得到 `downgrade` 时工具仍执行、以 `presentation.decision=downgrade` 降级。
- **业务文案与审计字段边界及存储位置**：`PresentationOutcome.as_dict()` 是唯一序列化方法（旧 `audit_dict()` 与 decision 上的重复 `presentation_audit` 键已移除，新写入只保留 `presentation`；历史归档中已有的 `presentation_audit` 字段不影响读取）。返回字段与 `PresentationRecord` 一一对应：`decision` 与 `reason` 是呈现决策与业务中文文案（`reason` 由 `PresentationReasonGuard` 与前端 `businessReason` 双重过滤内部词），`rule`、`code`、`rule_tier`（`hard_deny`/`soft_deny`/`allow`）、`rules_version`、`rules_source`、`source_tool_call_ids`、`source`（`rules` / `classifier` / `classifier_unavailable`）与 `classifier`（分类器模型名或 `scripted`；无分类器参与时契约语义为 `None`）是内部审计元数据，不得作为界面可见文案。`PresentationRecord`（`GenerateInterfaceOutput.presentation`）与 `interface.generated` 的 `InterfaceGeneratedData` 均含上述全部字段（事件平铺为 `decision`、`reason`、`rule`、`code`、`rule_tier`、`rules_version`、`rules_source`、`source_tool_call_ids`、`source`、`classifier` 加信封字段）；按 #172 要求这些新增审计字段都有默认值（`""` / `[]` / `None`），旧归档解析向后兼容（契约测试 `test_presentation_audit_fields_round_trip_and_default_for_legacy` 覆盖），不能按旧文档删回 4 字段。落库位置：原始运行记录 `review.decided` payload 额外含 `code` 与 `presentation` 审计对象（SSE `review.decided` 仍发 `ReviewDecisionData` 字段加理由/规则）；`tool.call` 原始记录的 `review` 与拒绝 `tool.result` 的 `decision` 含 `presentation`；成功 `tool.result` 的 `output` 含 `presentation`；`interface.generated` SSE 事件仅在工具成功归档且 `presentation.decision != deny` 时发出，携带完整 `PresentationRecord` 审计字段与界面描述，界面描述全文仍完整归档。

## 提示词与校验分工

- 后端（`services/agent-runtime/runtime/app/presentation/`）做确定性关键词/白名单校验与呈现决策（先确定性规则，再加载来源只读档案做来源比对规则，最后可插拔分类器），并写入审核事件与原始运行记录；它不解释执行 OpenUI Lang 程序（仅 `presentation/conformer.py` 用窄字面量解析器读取 `Molecule3D` 的 `atoms`/`bonds` 字面量用于坐标比对）。
- 后端确定性规则 `FreeViewForbiddenRule` 在新界面程序代码（剔除字符串与注释后的 `ProgramText.code`）中出现 `HtmlView` 或 `dataRef`/`__SEXTANS_DATA__` 时直接 `hard_deny`（`rule=interface_free_view`，`FREE_VIEW_FORBIDDEN` 文案「自由视图已停用，请使用受控组件呈现内容并标注来源查询记录」，`DATA_REF_FORBIDDEN` 文案「界面不支持数据引用注入，请将来源查询记录中的数据逐字转写到受控组件参数并标注来源」），不调用分类器；白名单元数据 `_verify_no_free_view` 与 `BANNED_TERMS` 亦拒绝新组件目录含 `HtmlView`/`free_view`。
- 前端 `validate.ts` 对新界面运行同一 `HtmlView`/`dataRef` 禁令（`free_view_forbidden`）与 OpenUI 严格解析：根组件、组件/函数存在性、必填与类型、孤儿语句、`Query`/`Mutation`、非确定性函数、动作白名单与禁用词；`@OpenUrl` 属于允许的语法步骤但不被宿主执行、导航或转发，`@Run` 等未允许动作判为 `action_forbidden`；拒绝（`deny`/`downgrade`）、解析/校验失败或渲染异常都回退原生只读展示（无生成界面时回退既有启发式/原生卡片）并附中文业务理由（`businessReason` 剔除内部术语与禁用词后保留审核理由，否则用默认降级文案），绝不空白，也不渲染 `role="alert"` 报错页。
- 新的审查规则应加在 `presentation/rules.py` 与 `validate.ts` 两处并各配测试；新的呈现决策分类器只依赖 `PresentationClassifier` 协议。

## 术语与本地化

### 禁用术语

界面可见文字与生成程序字符串字面量不得出现以下术语（大小写不敏感、整词/整短语匹配；清单同时写入生成的 spec/白名单的 `banned_terms`）：

`A2UI`、`Open Generative UI`、`CopilotKit`、`HtmlView`、`Agent`、`Skill`、`LLM`、`MCP`、`Loop`、`HITL`、`Copilot`。

- 前后端审核门都检查程序字符串字面量：前端 `validate.ts` 返回 `banned_term`，后端 `BannedTermRule` 返回 `interface_terminology` / `INTERFACE_BANNED_TERM`；前后端均按逐词用例覆盖。
- `HtmlView` 已从新组件目录、白名单与生成提示词中彻底移除（提示词不剥离任何语法前缀，直接全文通过术语扫描，也不含 `dataRef` / `自由视图` / CDN 域名）；只有旧归档回放专用的 `legacyLibrary` 与 `legacy/` 测试夹具包含 `HtmlView` 组件名。
- 主助手技能提示（`skills/prompt.py` 的 `## 生成界面` 段）、`generate_interface` 工具描述（`skills/catalog.py`）与呈现分类器提示（`presentation/classifier.py`）同样不再出现 `自由视图` / `dataRef` / `HtmlView` / `__SEXTANS_DATA__`，只描述受控组件逐字转写、`source_tool_call_ids` 来源标注与 `Molecule3D` 主动三维规则。

### 官方提示词与组件目录中文化

不 fork、不剪裁官方包；所有中文化在 adapter 完成：

- **组件描述**：`localization.ts` 提供受控目录全部 52 个组件的中文描述，`library.tsx` 映射替换；`HtmlView` 不在其中，仅 `legacy/HtmlView.tsx` 的 `HtmlViewComponent` 自带中文描述（`HTML_VIEW_DESCRIPTION`）供旧归档回放。
- **组件分组与 notes**：6 个分组名及全部 notes 中文化，并校验 notes 数量与上游一致，上游新增 notes 时抛错提示更新。
- **函数描述**：54 个确定性函数（已移除 `Random/Pick/Shuffle/Now/Today`）与 14 个内置函数（`Count`…`Each`）全部中文描述。
- **提示词结构**：`prompt.ts` 通过 `localizeUpstreamPrompt` 替换上游英文的语法规则、组件签名引导、内置函数说明、按钮动作说明、变量提升/流式规则、示例标题、重要规则与最终检查，并生成中文 `STYLE_RULES` 替代上游英文 `additionalRules`；示例为 4 个中文示例，只保留 `@ToAssistant`，不展示 `@OpenUrl`/`@Run` 示例。
- 机器语法保留英文：组件名/函数名/参数名、类型表达式、枚举值与程序示例代码是解析器语法，不是可见文案（`HtmlView(` 只出现在 `legacy/` 旧归档测试夹具，不在生成提示词中）。
- `terminology.test.ts` 扫描生成的 spec/提示词：所有描述/分组/notes/规则/示例含中文且无禁用词，提示词含 8 个中文段标题、无上游英文段落/示例残留；`generated-artifacts.test.ts` 校验提示词与产物无漂移。

### 可见英文默认文案覆盖清单

通过默认 props 包装或 adapter 渲染器覆盖（均有 `localization.test.tsx` 渲染断言）：

| 组件 | 覆盖内容 |
| --- | --- |
| `HtmlView`（仅 `legacy/` 旧归档回放，不在 `generativeLibrary`） | 中文占位「正在准备自由视图…」、默认标题「自由视图」、不可用/缺数据提示 |
| `Select` | 默认占位 `请选择…` |
| `Input` / `TextArea` | 默认占位 `请输入`；`Input` 数值不可读校验 `请输入数字`，字段规则错误（必填、邮箱、网址、数字、min/max、长度、pattern）译为中文 |
| `Flashcard` | 默认提示 `点击翻转` |
| `DatePicker` / `Calendar` | 默认占位 `选择日期`、日期显示 `2026年10月9日`、月份 `一月`…`十二月`、星期 `一`…`日`、年月选择标签 `选择月份`/`选择年份`、翻月按钮 `上个月`/`下个月`、范围约束错误 `请选择 … 或更晚/更早的日期` 与 `“…”不是有效日期` |
| `Timer` | 默认 label 与 `aria-label` 为 `计时器`；按钮文案 `开始` / `暂停` / `继续` / `重置` |
| `Popover` | 未命名触发器的 `aria-label` 为 `查看详情` |
| `FormatDate` / `Format` | `zh-CN` 日期/时间输出（`2026年10月9日`、`10月9日`、`2026年10月9日 星期五`、`周五`、`09:30` 等）与数字输出（千分位、`120万`、中文货币格式） |
| `YouTube` | 默认 iframe title `视频` |
| `Code` | 默认语言 `代码`；复制按钮文案与 `aria-label`：`复制` / `复制代码`、`已复制` / `已复制`、`复制失败` / `复制失败` |
| `Carousel` | 上一项/下一项按钮 `aria-label` 为 `上一项` / `下一项`，轨道区域标签 `可横向滚动内容` |

### 已知未覆盖的官方英文文案及原因

以下文案来自官方包的内部实现或函数语义，导出的 props/公共组件无法在不 fork 的前提下完全注入替换；不剪裁、不修改官方源码，故如实列出：

- **其他输入控件（`Select` / `TextArea` / `Checkbox` / `RadioGroup` / `Slider` / `SegmentedControl` / `Form` 等）的表单 rules 错误消息**：这些控件仍由上游私有 `controls` hooks 渲染校验错误，消息来自 `lang-core` 的英文校验器，未通过公共 props 暴露注入点；adapter 已重写 `Input` 与 `DatePicker` 并汉化其规则错误。提示词只建议在临时状态表单中使用简单输入规则；若后续需要完全覆盖，可在 adapter 继续重写对应控件并复用 `localized-controls.tsx` 的公开 hooks 实现。
- **内部字段回退名**（`Select`/`Input`/`Text`/`Choice`/`Date`/`Form`）：仅作为表单字段 key 使用；正常渲染有中文 label 或默认 placeholder 时不作为可见文案出现。
- **剩余函数的语言相关输出**：`@Plural` 的英文复数词尾（`guest/guests`）与 `@Duration` 的单位缩写（`1h 20m` / `4m 05s`）保持上游输出；`@FormatDate` 与 `@Format` 已由 `localized-functions.ts` 覆盖为中文格式。提示词已说明日期/数字可用中文格式输出，并避免依赖英文复数/时长文案。

新增上游英文文案时优先用 adapter 覆盖并补 `localization.test.tsx`；确实只能依赖内部实现时更新本清单与原因。

## 构建优化与遥测验证

- **代码分割**：`apps/web/vite.config.ts` 的 `manualChunks` 只把 `@openuidev/react-lang`/`lang-core`/`observability` 拆为 `openui-core`、React 拆为 `react-vendor`；不把 `lucide-react` 图标动态映射、KaTeX、PrismRenderer 合并进手工 chunk，避免把它们原本的懒加载 chunk 内联成首屏大包（这些依赖仍由 Rollup 自动拆分，1659 个 lucide 图标保持按需加载）。
- **chunk 大小（`pnpm --filter @sextans/web build`，同一代码基线）**：优化前 `index` 1,670.89 kB（gzip 499.97 kB），懒加载 `PrismRenderer` 621.63 kB（gzip 219.93 kB）、`katex` 261.33 kB（gzip 77.25 kB）；优化后 `index` 1,323.98 kB（gzip 385.86 kB）+ `react-vendor` 223.65 kB（gzip 69.35 kB）+ `openui-core` 217.80 kB（gzip 69.18 kB），后两者可跨应用变更缓存；懒加载 `PrismRenderer` 621.71 kB、`katex` 261.33 kB 与图标动态 chunk 数量不变（1661 个 JS 文件）。
- **devtools 生产排除**：`devtools-guard.ts` 在开发模式关闭自动挂载；生产构建由上游 `NODE_ENV` 条件死代码消除 devtools 引导。`make openui-build-check` = `pnpm --filter @sextans/web build` + `verify:openui-build`，扫描 `dist` 全部文本资源并断言无 devtools 引导标记、`index.html` 引用入口脚本；同时打印最大 chunk。CI 的 `web` 任务执行 `make openui-check`、`pnpm build`（保留既有 CI 契约）与 `make openui-build-verify`（扫描生产构建）。
- **遥测默认关闭**：安装阶段由 `pnpm.onlyBuiltDependencies: []` 与 `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1` 双重关闭；CLI/构建/测试/开发/生成脚本在 `apps/web/package.json`、`Makefile`、Dockerfile、CI 中统一带环境变量；运行时遥测需要显式 `OPENUI_RUNTIME_TELEMETRY_ENABLED=1` 且非禁用，浏览器环境不发送。`telemetry.test.ts` 断言根配置、脚本、Makefile、Dockerfile、CI、guard 导入顺序与构建扫描规则；`build-guard.ts` 单测验证泄漏标记能被检出。

## 自由视图退役与旧归档只读回放（#178）

自 #178 起，自由视图对新界面完全退役：组件白名单、OpenUI spec、中文系统提示、主助手提示与工具说明、分类器提示与呈现规则配置均移除 `HtmlView`/`自由视图`/`dataRef`；后端 `FreeViewForbiddenRule` 与前端 `validateProgram` 双重确定性拒绝，宿主不为新界面调用任何 `dataRef` resolver、从不创建 `window.__SEXTANS_DATA__`、也不挂载自由视图 iframe。新界面只依赖本地静态资源中的受控组件（3D 分子视图用受控 `Molecule3D` 内联 SVG），因此不依赖自由视图沙箱、严格 CSP、固定 CDN URL 白名单或任何 CDN 出网；拒绝、解析失败、校验失败与渲染异常均回退原生只读展示并保留中文业务理由。

### 仅旧归档自由视图回放的沙箱与 CSP（`archived === true`）

旧归档（原始档案 `generate_interface` `tool.result` 经 `interfacesFromArchive` 派生并标记 `archived: true`，或 `mergeInterfaces` 中保留归档标记的同 id 记录）若含 `HtmlView`，才由 `GeneratedInterface` 走 `legacyLibrary` + `validateLegacyInterface` 并在局部挂载 `FreeViewContext.Provider`，使用 adapter 覆盖的 `HtmlViewComponent`（只在 `legacy/library.ts` 注入，官方包不修改）。它保持官方 iframe 语义：`sandbox="allow-scripts"`（无 `allow-same-origin`，因此源为 opaque，不能读宿主 DOM/Cookie/存储）、`srcDoc`、`referrerPolicy="no-referrer"`、`loading="lazy"`、高度限制 80–2400 px（省略时按内容自适应，初始 360 px，高度消息仅接受来自自身 iframe 的 `event.source`），占位文案为「正在准备自由视图…」，默认标题为「自由视图」。`eval` / `new Function` 由 CSP 无 `'unsafe-eval'` 禁止。

旧归档回放沿用 adapter 施加的严格 CSP（`legacy/policy.ts`，`buildFreeViewCsp`）：

- `default-src 'none'`、`connect-src 'none'`、`frame-src 'none'`、`object-src 'none'`、`form-action 'none'`、`base-uri 'none'`
- `script-src` / `style-src` 仅 `'unsafe-inline'` 加 adapter 固定库文件**完整 URL** 白名单；无按主机放行、无 Google Fonts、无任意外链图片
- `img-src data: blob:`、`media-src data: blob:`、`font-src data:`
- `trusted-types sextans-free-view; require-trusted-types-for 'script'`：只允许 adapter 策略名，策略把外部 URL 水槽限定在固定 URL 白名单内

固定库 URL 白名单（版本与 SRI sha384 固定在 `PINNED_LIBRARY_URLS`）：cdn.jsdelivr.net、unpkg.com 上的 three@0.160.0 `build/three.module.js` 与 3dmol@2.4.2 `build/3Dmol-min.js`；cdnjs.cloudflare.com 上的 three.js 0.160.0 `three.module.min.js` 与 3Dmol 2.4.2 `3Dmol-min.js`；esm.sh 上的 `three@0.160.0` 与 `three@0.160.0/es2022/three.mjs`。3dmol 在 esm.sh 上会拉取未固定的内部模块，因此不在白名单内，3Dmol 请使用其余三个主机。匹配为精确字符串相等：追加 query、fragment、额外路径或大小写/协议变化都会被拒绝。模型 HTML 中字面出现的固定 URL `<script src>` / `<link href>` 会在注入前自动补上 `integrity` 与 `crossorigin="anonymous"`。注意 SRI 只覆盖这类字面标签：内联 ES module `import ... from "<固定 URL>"` 的模块抓取不带 SRI，只能依赖精确 URL 的 `script-src` CSP 白名单与前后端预检约束。

旧归档回放渲染前预检（仅前端 `legacy/validate.ts` 的 `validateFreeViewHtml`，后端旧 `FreeViewRule` 已随 #178 删除）扫描每个 `HtmlView` 的 HTML 文本中的所有外部 URL（含 HTML 实体解码；W3C XML 命名空间 URI 作为标识符豁免），逐个要求精确命中固定白名单，不命中则旧归档回放校验失败（前端错误码 `free_view_url`）并回退原生展示。`<meta http-equiv="refresh">` 在注入前被移除。新路径后端由 `FreeViewForbiddenRule` 在分类器前直接拒绝 `HtmlView`（见下节），不再走 CDN URL 预检。

运行时护栏（`buildFreeViewGuardScript`，在模型 HTML 之前执行）：

- 创建唯一 Trusted Types 策略 `sextans-free-view`，暴露 `window.__SEXTANS_TRUST__`（`createScriptURL` / `createHTML`）；`createScript` 拒绝（不允许 eval）。策略只返回精确命中固定白名单的脚本 URL，`createHTML` 拒绝含白名单外/带 query/fragment URL 的 HTML。
- 受保护水槽：包装 `setAttribute`、`appendChild`/`insertBefore`/`replaceChild`、`innerHTML`/`outerHTML`/`insertAdjacentHTML`、`document.write`、`textContent`（script/style）、以及 `HTMLScriptElement.src`、`HTMLLinkElement.href`、`HTMLImageElement.src`、`HTMLIFrameElement.src`、`HTMLFormElement.action`、`HTMLObjectElement.data`、`HTMLEmbedElement.src`、`HTMLBaseElement.href` 等属性 setter；`iframe`/`frame`/`object`/`embed`/`base`/`form` 元素、`meta refresh` 及非白名单/追加 query/fragment 的 URL 被拒绝。
- 阻断 `fetch`、`XMLHttpRequest`、`WebSocket`、`EventSource`、`sendBeacon`、`window.open`，与 CSP 的 `connect-src 'none'` 双保险。
- 拦截链接点击（非 `#hash` 链接不导航），阻止顶层导航和弹窗（`sandbox` 无 `allow-top-navigation`/`allow-popups`/`allow-forms`/`allow-downloads`）。

**残余风险声明（如实）**：CSP 的源匹配忽略 query string，且同源世界内运行时构造的 URL 无法被完全拦截。上述预检 + Trusted Types + 水槽护栏覆盖了字面 URL、模板拼接经水槽注入脚本/样式/资源、以及 fetch/XHR/frame/form 等路径，但不宣称覆盖所有同源世界旁路（例如脚本直接写 `location` 触发的导航、非水槽 API 的旁路行为）。注入数据仅限用户本就可查看的记录（#153 接入），这是一个纵深防御边界而非完整外联保证。

## 只读交互闸门与「继续提问」

生成界面只读展示。程序中含 `Query(...)` / `Mutation(...)` 会被前后端拒绝（`statement_forbidden` / `INTERFACE_STATEMENT_FORBIDDEN`）；`Renderer` 不传 `toolProvider`，不执行任何前端工具，不注册浏览器端工具提供者；非确定性函数仍被拒绝。

唯一被转发的动作是「继续提问」（`@ToAssistant` → OpenUI `continue_conversation` 动作；`continue-asking.ts` 的 `continueAskingFromAction` 只接受该类型，上限 `CONTINUE_ASKING_MAX_CHARS = 2000`）。`@OpenUrl` 按规范「其他动作忽略」处理：前后端白名单接受该动作（不判非法），但宿主渲染层从不执行、导航、弹窗、打开链接或转发它，也不会产生副作用或原生确认框；`@Run` 等写操作仍被前后端校验拒绝，其他运行时动作事件被忽略。流程：

1. 受控组件：用户点击带 `@ToAssistant("提议文本")` 的按钮，`Renderer.onAction` 的回调只把文本交给 `GeneratedInterface`，不直接发送。
2. 旧归档自由视图（仅 `archived === true` 回放路径）：模型只能在用户点击事件处理中调用 `window.__SEXTANS_CONTINUE_ASKING__(文本)`；注入脚本要求 `event.isTrusted` 手势（2 秒窗口）且 `navigator.userActivation` 不为 false，才向宿主 `postMessage({ type: "sextans-free-view-continue-asking", text, token })`。加载、重放、定时器或渲染表达式自动调用因无用户手势被忽略。守卫脚本（`id="sextans-free-view-guard"`）在模型 HTML 之前执行，并在求值后立即移除自己的 `<script>` 节点，因此 `token` 只存在于守卫闭包、不再留在可读 DOM 文本中；宿主监听只接受 `event.source === 该 iframe 的 contentWindow` 且 `token` 等于该次挂载随机生成且仅存在于注入脚本闭包中的值、文本非空且 ≤ 2000 字符的消息；从 DOM 抓取脚本文本或伪造的直接 `postMessage` 因无 token 被忽略。
3. 宿主把提议文本显示为界面下方的原生可编辑确认框（`<textarea aria-label="继续提问内容">` + 「发送」/「取消」按钮，`data-continue-asking="prompt"`），不自动发送。用户编辑并点击「发送」后，经 `Workspace` 的 `sendText`（与 `Composer` 共用发送路径、幂等键、错误提示）作为新用户消息发给主助手；只读会话或 `sendContinueAsking` 拒绝时发送按钮禁用。
4. 旧归档自由视图内的输入控件只修改 iframe 本地临时状态，不产生任何写入；确认、编辑、拒绝、导出、取消、交接等写操作仍由原生组件经既有 REST 完成。

## 3D 分子视图的主动呈现（User Story 5）

> 2026-12-29（#175 引入受控 `Molecule3D`，#178 完成退役）：新建界面的 3D 分子视图只使用受控 `Molecule3D` 组件，不读取 `dataRef`；`HtmlView` 与 3dmol CDN 白名单仅为 `archived === true` 旧归档回放保留。

主助手提示（`skills/prompt.py` 的生成界面段）、分子筛查技能（`molecule_screening/SKILL.md` 第 3 步）、`ToolCatalog` 的 `generate_interface` / `compute_properties` 描述以及生成的中文系统提示词（`prompt.ts` 的 `MOLECULE_3D_RULES` 与 `MOLECULE_3D_EXAMPLE`）和呈现分类器提示（`presentation/classifier.py`）都要求：当用户讨论分子结构、候选分子含结构信息（如 SMILES），或查询已返回/可获取权威构象时，主助手主动判断并在适合时调用 `generate_interface` 生成受控 `Molecule3D` 三维分子视图，不要等待用户明确要求；若当前查询记录尚无权威构象，先调用 `compute_properties` 并设置 `include_conformer=true`，把来源结果的 `conformer.atoms` / `conformer.bonds` 逐字转写到 `atoms` / `bonds` 参数，并在 `descriptor.source_tool_call_ids` 标注来源工具调用 id。坐标不得由结构文本推导、补写或使用示意几何；无构象或 `conformer_error` 时以空 `atoms` 加中文 `message` 说明原因，不画示意结构。

## 受控 3D 分子视图（#175）

- **注册与参数**：`Molecule3DComponent` 通过 `defineComponent` 定义并加入 `library.tsx` 的 `generativeLibrary`（分组归入 `Media and data`，上游包与组件库不改动）。props 为 `atoms`（`{element, x, y, z}` 数组）、`bonds`（`{a, b, order, aromatic?}` 数组）、`title?`、`height?`（200–720，默认 360）、`message?`；`Molecule3D` 已随 `make openui` 进入运行时白名单（`components` 列表）。
- **零外联与纯本地交互**：组件不引入新的 npm 依赖（不用 three.js/3dmol/WebGL，也不加载任何 CDN script），而是由 `molecule3d-projection.ts` 做质心平移、偏航/俯仰旋转、缩放投影与画家算法深度排序，直接渲染宿主文档内的内联 `<svg>`（不挂载 iframe，不读取 `window.__SEXTANS_DATA__`，也不访问 `FreeViewContext` 的数据解析器）。工具栏提供「向左旋转 / 向右旋转 / 向上旋转 / 向下旋转 / 放大 / 缩小 / 重置视角」按钮，视角状态仅存在组件本地 `useState`；相同 `atoms`/`bonds` 与初始视角在实时渲染和刷新/归档重放时输出完全相同的投影坐标。程序中的 `Query`/`Mutation`、非确定性函数与未允许动作仍被通用规则拒绝。
- **缺构象与结构化构象错误**：`atoms` 为空或全部无效时渲染 `[data-molecule3d="empty"]` 中文说明（`message` 非空时显示 `message`，否则默认「该分子暂无可用的权威构象数据。」），内部不包含 `<svg>`、`circle`、`path`、`polygon` 或示意几何；不会空白、不进入 `role="alert"` 错误态。参数类型不满足 zod schema 时由前端 `validateInterface` 判失败并走既有纯文本/原生卡片降级。
- **呈现审核坐标比对**：`services/agent-runtime/runtime/app/presentation/conformer.py` 提供 `ConformerCoordinateRule`（`PresentationGate` 在来源记录加载后、分类器前以 `source_rules` 执行，`PresentationGateFactory.build` 默认注入）。`ConformerProgramParser` 解析 `Molecule3D` 的 `atoms`/`bonds` 字面量（含单行标识符数组引用）；`ConformerSourceExtractor` 从 `source_results` 的 `output` / `output.data` / `output.output` 的 `results[*].conformer` 提取权威构象。非空 `atoms` 必须能在标注来源记录中匹配到原子数、`element` 与 `x/y/z`（容差 1e-6）一致的构象；若程序给出 `bonds` 字面量，键 multiset（无序端点 + 键级）也必须一致。不匹配、来源无权威构象却给出非空坐标、或字面量格式错误，均在分类器调用前给出 `hard_deny`（分类器即使配置为放行或用户要求改坐标也不能覆盖）；空 `atoms`（缺失构象中文说明）不要求匹配。业务拒绝理由只写中文业务文案，不含内部实现术语。
- **消息流与来源绑定**：`source_tool_call_ids` 非空时 `queryRecordIdsFor` 优先按来源 id 关联查询记录；恰好一个来源 id 时界面作为该 `QueryRecord` 的生成展示原位渲染（`GeneratedQueryRecord`），否则作为独立受控界面在消息流渲染。两种路径都走同一个 `Molecule3D`，因此刷新/重放（`interfacesFromArchive` 从原始 `tool.result` 恢复）得到的图形一致。`GeneratedInterface` 在有 `source_tool_call_ids` 时把 `FreeViewContext` 的 `resolveDataRef` 设为 `unavailableFreeViewDataResolver`，同时 `Molecule3D` 完全不依赖该上下文。
- **测试**：前端 `molecule3d.test.tsx`（目录注册/解析、SVG 渲染与无宿主数据/无外联/无 iframe、本地交互确定性、空构象无示意几何、非法参数降级）、`WorkspaceMolecule3D.test.tsx`（消息流绑定渲染、刷新恢复原子与投影一致、缺构象与 `conformer_error` 中文说明、坐标不一致拒绝保留原生查询卡、严格校验失败降级）；后端 `test_conformer_presentation.py`（来源坐标/键比对、篡改与用户意图覆盖尝试的 `hard_deny`、缺构象放行、变量数组引用与畸形字面量）、`test_molecule3d_runtime.py`（ReAct 闭环 allow/deny、拒绝理由回传主助手、提示词/技能/工具描述/规则配置/白名单同步）；浏览器 `generated-interface.e2e.ts` 的「受控 3D 分子视图」覆盖渲染与本地交互、零外部网络请求与零 `__SEXTANS_DATA__` 注入、刷新恢复、缺构象与 `conformer_error` 说明、坐标不一致硬性拒绝，不断言真实 WebGL 像素。

## 上下文与协作明细 surface（#159 引入，#177 退役替换）

`surface` 是 `InterfaceDescriptor` 的可选字段（`InterfaceSurface` 合同枚举，缺省 `message`，旧归档缺省按 `message` 处理；`packages/contracts` 的 `InterfaceDescriptor` 与 `packages/api-client` 同步，`make schemas` 维护快照）。枚举保留全部 7 个值（`message`、`hot_note`、`memory_index`、`activity_timeline`、`team_board`、`review_detail`、`validation_detail`），目的是让带 `extra="forbid"` 的 `InterfaceDescriptor` / `GenerateInterfaceOutput` 仍能解析 #159 时期归档的非 `message` 记录，不会因删除字段触发 `extra_forbidden`。

自 #177 起，明细 surface 不再用于新界面：

- **新路径只接受 `message`**：`GenerateInterfaceInput`（工具入参合同，独立于 `InterfaceDescriptor` 的输入模型）通过 `@field_validator("descriptor")` 拒绝非 `message` surface；`ToolCatalog` 的 `generate_interface` JSON schema 不再列出 `surface`（`additionalProperties: false`），工具描述、`skills/prompt.py` 主助手提示、OpenUI 中文提示（`prompt.ts` 的 `MESSAGE_SCOPE_RULES`，`PROMPT_VERSION` `sextans-openui-prompt-2026-12-29.v14`）与 `LlmPresentationClassifier.SYSTEM_PROMPT` 路由均不再要求 `surface` / `dataRef` 绑定，而是明确六个区域由原生组件展示。
- **确定性拒绝**：`MessageSurfaceRule`（`rule=interface_surface, code=INTERFACE_SURFACE_FORBIDDEN`，文案「生成界面仅在消息流中展示，热点笔记等右侧明细区域由原生组件呈现」）位于 `_descriptor_rules` 前列（来源标注校验之前，因此缺少 `source_tool_call_ids` 的非 `message` 请求也优先得到 surface 拒绝而非来源标注错误），不调用分类器；被拒绝的调用不发出 `interface.generated`、不执行 `generate_interface` 工具、不写成功 `tool.result`，仅在审核事件与原始档案中留下 `review.decided` 拒绝审计（含 `presentation.code`）。
- **六个区域始终原生**：热点笔记（`ContextPanel`）、记忆索引（`ContextPanel`）、活动时间线（`ActivityTimeline`）、团队看板（`TeamPanel`）、审核明细与核验明细（`MessageStream` 中的 `QueryRecordCard`、`ReviewBar`、`QueryValidationStatus` 与 `ArtifactValidationReport`）始终按宿主投影与事件完整渲染原生组件。`SurfaceInterface.tsx`、`DetailReplacement.tsx`、`useSurfaceReplacement`、`useDetailReplacement` 与 `DetailReplacementProvider` 均已删除；实时 SSE 到达的非 `message` `interface.generated` 事件不会挂载 `Renderer`，`MessageStream` 只把 `descriptorSurface(record.descriptor) === "message"` 的记录交给消息流界面渲染。原生记录更新（如 `memory.hot_note.updated`）只更新原生组件投影，不触发主助手重新生成。`MessageStream` 上的 `surfaceBindingMatched` 仅保留给旧归档回放做跨任务隔离核对（`LegacySurfaceReplay` 内部），不再参与任何替换决策。
- **审核与核验原生控件不可改写**：审核结论（放行/需您确认/拒绝，`ReviewBar`）、确定性查询核验（`QueryValidationStatus` 状态与问题列表/范围文本）、领域核验报告（`ArtifactValidationReport` 的问题列表/范围文本/原始报告详情）、人工确认卡片（`ConfirmCard` 的确认执行/编辑参数/拒绝执行）与产物确认/编辑/拒绝/发布按钮始终由原生组件渲染；产物本身可否确认（如 `validation_state` 为 `failed`/`indeterminate` 时 `MoleculeCandidatesCard` 的原生 `confirmable` 逻辑）仍由原生规则决定，不受生成界面影响。
- **旧归档只读回放**：`Workspace` 仅从原始档案记录派生 `archivedInterfaces = interfacesFromArchive(rawArchiveRecords)`，以 `legacySurfaceInterfaces` prop 传给 `MessageStream` 与 `ContextPanel`（再传给 `TeamPanel` / `ActivityTimeline`），与实时 SSE 的 `streamInterfaces` 分开。`LegacySurfaceReplay`（`apps/web/src/generative-ui/LegacySurfaceReplay.tsx`）只渲染同时满足 `descriptorSurface === 目标区域`（非 `message`）、`decision !== "deny"`、前端 `validateLegacyInterface` 通过且 `surfaceBindingMatched`（旧绑定指向当前任务 id）的旧归档记录，放在带 `data-legacy-surface-replay="<surface>"` 和 `aria-label="历史生成明细只读回放"` 的独立块中（标题「历史生成明细（只读回放）」），原生正文照常完整显示；没有匹配旧归档记录时不渲染任何块（也没有 iframe）。单条回放渲染异常由 `GeneratedInterface` 的错误边界局部降级为纯文本，不影响原生区域。
- **测试**：`packages/contracts/tests/test_generative_ui_contracts.py` 覆盖 `InterfaceDescriptor`/`GenerateInterfaceOutput` 归档兼容与 `GenerateInterfaceInput` 拒绝非 `message` surface 的 schema round-trip；`services/agent-runtime/tests/test_generative_interface.py` 覆盖 `MessageSurfaceRule` 与 `PresentationGate`/`recheck` 确定性拒绝（分类器零调用、无 `interface.generated`/工具执行）、归档描述符仍可解析、工具 schema/主助手提示/生成提示无 `surface` 绑定要求与分类器路由；`apps/web/src/WorkspaceContextSurfaces.test.tsx` 覆盖六区域原生展示、实时非 `message` 事件忽略、`message` 界面仍在消息流渲染、投影更新不触发重生成、六类旧归档只读回放与跨任务隔离、审核/核验/人工确认/产物原生控件保持；`WorkspaceSurfaceRenderFailure.test.tsx` 覆盖非 `message` 不挂载渲染器与旧归档回放渲染异常局部降级；`apps/web/e2e/context-surfaces.e2e.ts` 在浏览器中验证新运行拒绝与原生保留、偶发非 `message` 事件忽略与旧归档只读回放及刷新一致性。

## 旧归档 dataRef 契约与宿主解析（#153 引入，#178 仅限只读回放）

> 新界面从不使用 `dataRef`，宿主对新界面从不执行本节 resolver 注入；以下规则只在 `record.archived === true` 的旧归档自由视图回放时生效。旧自由视图 HTML 里允许 `dataRef` 字面量，旧回放组件 `HtmlView(html, dataRef, height?, title?)` 的 `dataRef` 是必需属性（`string | string[]`，非空、去重、最多 8 项、每项 ≤ 256 字符且不含控制字符）。

- **引用格式**：`<kind>:<record-id>`，`kind` 仅允许 `query_record`、`artifact`、`hot_note`、`team_board`、`memory_index`、`activity_timeline`、`review_record`、`validation_report`。`record-id` 以字母或数字开头，只含 `[A-Za-z0-9._:-]`，长度 ≤ 200。前端常量在 `legacy/data.ts`（`FREE_VIEW_DATA_REF_KINDS` 等），后端归档解析常量保留在 `presentation/data_ref_format.py`。
  - `query_record:<tool_call_id>`：当前会话中状态为 `success` 的查询（工具调用）记录，注入 `{ tool_call_id, tool_name, service, output }`。
  - `artifact:<artifact_uuid>`：当前租户、当前会话的产物，注入 `{ id, artifact_type, title, summary, payload, status, revision, refs, validation_state, validation_report }`（不暴露 `object_key` 与租户字段）。
  - `hot_note:<session_id>`（record-id 等于当前会话 id）：注入当前热点笔记 `{ session_id, version, revision_id, content, content_sha256, created_at }`。
  - `team_board:<session_id>`（record-id 等于当前会话 id）：注入 `{ tasks, messages }`。
  - `memory_index:<session_id>`（#159）：当前租户、当前会话的记忆索引，注入 `{ session_id, indexes: [{ index_id, version, reason, summary, tags, record_refs, content_sha256, actor_kind, actor_id, created_at }] }`（不暴露 `user_id`、`idempotency_key`、`tenant_id`）。
  - `activity_timeline:<session_id>`（#159）：当前会话的活动时间线条目，注入 `{ session_id, entries: [{ id, kind, actor_kind, actor_id, title, detail, created_at }] }`（不注入卡片原始依据 `raw`）。
  - `review_record:<session_id>`（#159）：当前会话的审核记录，合并原始档案 `review.decided` / `tool.result` 与流中的实时审核记录，注入 `{ session_id, reviews: [{ tool_call_id, tool_name, service, decision, reason, rule, review_mode, status, input, output, error, duration_ms }] }`（凭据剥离后输出）。
  - `validation_report:<session_id>`（#159）：当前会话的核验明细，注入 `{ session_id, artifacts: [{ id, artifact_type, title, validation_state, validation_report, status, revision }], query_records: [{ tool_call_id, tool_name, service, validation }] }`；`artifacts` 来自当前租户/当前会话产物投影，`query_records` 来自状态为 `success` 且 `output.validation` 存在的工具记录（原始档案 `tool.result` 作为刷新回退）。
- **宿主解析与注入（仅旧归档回放）**：`Workspace` 仅在回放 `archived === true` 的旧自由视图界面时通过 `createFreeViewDataResolver` 从当前任务状态（`stream.reviews` 的成功工具记录、原始档案 `tool.result` 作为刷新回退、`stream.artifacts`、`stream.hotNote`、`teamBoard`、`stream.memoryIndexes`、`stream.collaboration.activities`）构造 resolver 并传给 `MessageStream → GeneratedInterface` 及旧归档只读回放的 `LegacySurfaceReplay → GeneratedInterface`。解析结果固定为 `{ refs: string[], records: [{ ref, kind, id, data }] }`，在 `srcDoc` 的模型 HTML 与模型脚本之前以 `window.__SEXTANS_DATA__ = <安全转义 JSON>`（转义 `<`、U+2028/U+2029）写入。任一引用缺失、格式错误、跨任务、租户不符、空或当前无任务/租户时整次解析失败，`HtmlView` 渲染「数据引用暂不可用，无法显示自由视图。」占位且不挂载 iframe；`GeneratedInterface` 默认 resolver 同样是失败关闭（`unavailableFreeViewDataResolver`）。凭据形字段（authorization/cookie/token/secret/credential/password/api_key/private_key 及 `_secret` 等后缀）在注入前递归剥离。
- **旧回放前端校验失败码**（`legacy/validate.ts`，仅 `validateLegacyInterface` 返回）：缺失/空 `dataRef` → `missing_data_ref`；格式错误或未知 `kind` → `invalid_data_ref`；外部 URL 不在白名单 → `free_view_url`；模型 HTML 内联任务数据 → `inline_data`。校验失败回退原生展示并附中文说明；记录解析失败走自由视图占位。新路径 `validate.ts` 不再产生这四个失败码。
- **内联数据检测**（仅前端 `legacy/inline-data.ts` 的 `detectInlineFreeViewData`，后端 `inline_data.py` 与 `FreeViewInlineDataRule` 已随 #178 删除）：仅用于 `legacy/validate.ts` 的旧归档回放预检（失败码 `inline_data`），检测坐标三元组（两组及以上 `[x,y,z]`、高精度三元组、`{x,y,z}` 对象、`Vector3/vec3/set(...)`）、数值数组或对象记录、SMILES 字符串/可见文本、带 ≥2 位小数的可见科学数值；布局 CSS、读取 `window.__SEXTANS_DATA__` 的渲染脚本、普通 DOM 循环与 SVG 路径不误报。新界面路径从不调用它。
- **后端新路径校验**：`FreeViewForbiddenRule` 在确定性阶段直接拒绝任何 `HtmlView` 或 `dataRef`/`__SEXTANS_DATA__` 代码引用（不运行 CDN 白名单预检，也不做 `DataReference` 宿主注入契约提取）；来源存在性与完整性改由 `SourceAnnotationRule` 和 `SourceToolResultReader` 只读回档可用性核验负责。

## 产物展示迁移（#158，#176 改为受控呈现）

- **数据关键内容由受控组件转写呈现（#176）**：候选分子、候选配方、实验方案的数据关键内容（数值、分子式与 SMILES 结构、配比、工艺参数、章节、步骤、物料清单）在消息流中由受控组件（`Table`、`Card`、`Text`、`Badge`、`Title`、`Quote` 等）呈现。主助手从产生该产物的工具结果（`artifact_card` 或外层 `data` 业务载荷）或查询结果逐字转写为受控组件参数，不得四舍五入、换算、拼凑或编造，并在 descriptor 的 `source_tool_call_ids` 中标注来源工具调用 id（一张产物卡片对应一个产物工具结果时填单个 id）。新产物展示不再使用 `HtmlView` 自由视图或 `dataRef`（`dataRef: artifact:<id>` 仅用于历史归档界面的只读回放）。`artifact.created` 携带的 `tool_call_id` 同步到前端 `Artifact.tool_call_id`，用于建立来源标注到产物的映射。
- **呈现审查（复用 #173）**：产物界面必须标注 `source_tool_call_ids` 且来源工具结果存在、完整、未截断（`SourceAnnotationRule` + `SourceToolResultReader` 来源只读读取与可用性核验，缺失/截断/读取失败均失败关闭为 `hard_deny`）；`LlmPresentationClassifier` 将程序中数值、结构、配比、工艺参数、步骤、物料清单与 `source_results` 中来源产物/查询结果逐项比对，不一致判 `hard_deny`，且不因用户消息或开发者消息要求改动数值而放宽。版本化规则见 `services/agent-runtime/config/presentation_rules.json`（`sextans-presentation-rules-2026-12-29.v5`）。三维分子视图已由 #175 改为受控组件 `Molecule3D`（atoms/bonds 逐字转写并由 `ConformerCoordinateRule` 确定性比对来源构象）。
- **关联映射**：`apps/web/src/generative-ui/artifact-binding.ts` 的 `bindArtifactInterfaces` 优先按 `source_tool_call_ids` 经 `buildArtifactToolCallMap`（汇总实时 `reviews` 输出中的 `artifact_card.artifact_id` / `artifact_identity`、原始档案 `tool.result` 的 `artifact_identity` / `artifact_card.artifact_id`、`Artifact.tool_call_id`）解析来源调用对应的产物 id：仅当恰好解析到一个当前任务中的产物时绑定到该产物卡片，否则保持独立界面渲染。无 `source_tool_call_ids` 且 `record.archived === true` 的历史归档界面回退到字面 `dataRef` `artifact:<id>` 绑定（仅当恰好引用一个产物时）；非归档界面从不走 `dataRef` 绑定。`MessageStream` 先做产物绑定，已绑定产物的界面不再参与 `bindQueryRecordInterfaces`（避免单个来源 id 与工具 `reviews` 冲突而串到查询记录卡片），也未被任何卡片认领时才作为独立界面渲染。
- **原生边界**：产物卡片的外壳、标题、状态徽标、`ArtifactRevision`、`ArtifactValidationReport` 的确定性核验状态（`领域核验` 通过/失败/无法判定/未核验、探索记录提示、规则未覆盖与覆盖范围声明）、确认/编辑/拒绝按钮、原生编辑表单与实验方案导出按钮始终由原生组件渲染。生成界面仅替换 `ArtifactCardShell` 内的数据关键内容；核验明细等六个右侧区域始终由原生组件展示，生成界面不再替换其明细正文；进入编辑时让位于原生编辑表单，保存后恢复生成界面，确认/编辑/拒绝仍经既有 REST。新受控界面完全不挂载 `FreeViewContext`、不调用任何 resolver，也不产生 `window.__SEXTANS_DATA__`。
- **错误回退**：绑定的界面被 `downgrade`/拒绝、确定性或前端程序校验失败、渲染期抛错（`GeneratedInterfaceBoundary` 捕获）或没有生成界面（旧会话、历史产物）时，`ArtifactDisplayBody` 回退到既有启发式卡片正文（`MoleculeCandidatesCard` / `FormulationCandidatesCard` / `ExperimentPlanCard` 的 `nativeBody`），不空白、不渲染 `role="alert"` 告警；当记录存在但 `decision !== "allow"`、校验失败或渲染异常时，`GeneratedInterface` 以 fragment 形式在原生正文旁渲染 `<p class="generated-interface-fallback-reason">` 中文业务理由（不额外包裹 `data-generated-interface` 属性）；原生状态、核验与操作控件不变。刷新/重放从原始运行记录 `tool.result`（`generate_interface`）恢复界面描述符与呈现决策，并按来源标注重新绑定产物。
- **路由提示**：生成提示词（`prompt.ts`，版本 `sextans-openui-prompt-2026-12-29.v14`）、运行时主助手提示（`skills/prompt.py`）、`generate_interface` 工具说明（`skills/catalog.py`）与呈现分类器提示（`presentation/classifier.py`）一致要求新产物展示走受控组件转写 + `source_tool_call_ids` 标注，不使用自由视图/`dataRef`，产物数据关键内容不一致 `hard_deny` 且不随用户意图放宽；三维分子视图使用受控 `Molecule3D`；明细 surface 已退役（新界面只展示在消息流，六个右侧区域由原生组件展示，仅旧归档非 `message` surface 记录只读回放）。
- **实验规划报告卡片边界（方案 A，PR #205 评论修复）**：`ExperimentPlanningReportCard` 接收 `generated`（`ArtifactGeneratedDisplay`），在 `ArtifactCardShell` 内用 `ArtifactDisplayBody`（`editing={false}`）渲染绑定的只读生成数据正文或原生 `nativeBody` 回退；`核验结论与警告` 移入原生 `validation` 槽，类型、状态徽标、`editable=false`（无编辑按钮）、确认/驳回、`busy`/`exporting` 禁用与 Word/PDF 导出按钮始终由原生外壳与控制面导出负责，生成正文从不替换或伪造它们，Word/PDF 导出仍由 control plane 实现且不交给模型。提示与 Skill 要求模型在 `submit_experiment_planning_report` 返回 `published=true` 与权威 `artifact_card` 后的**后续单独一步**调用 `generate_interface`（不与其或 `solve_model`/`validate_experiment_planning_report` 等任何工具同批并行，#201 `NumericalPlanReferenceRule` 仍确定性拦截并行提交），`source_tool_call_ids` 只含该次提交的单个 `tool_call_id`（经 `artifact-binding.ts` 映射到产物卡片并避免界面被吞掉）；`generate_interface` 不加入 `numerical_modeling` 的 `bound_tools`。来源缺失/截断/不完整/读取失败或未发布却编造数据由来源只读回档与 `PresentationRules` v5 失败关闭拒绝，前端拒绝/降级/校验失败/渲染异常均回退原生正文并保留中文业务理由。
- **测试**：Vitest `WorkspaceArtifactDisplay.test.tsx` 覆盖三类产物的受控渲染（无 iframe/宿主注入数据、不重复渲染原生表格）、降级/拒绝/未知组件校验失败回退、渲染期抛错回退、多产物与多来源绑定隔离、编辑保存确认流程、刷新原始档案恢复与旧 `dataRef` 只读回放；后端 `test_generative_interface.py`（ReAct 图接缝产物来源闭环与不一致 `hard_deny` 不被用户意图覆盖、提示与工具说明断言）、`test_presentation_classifier.py`、`test_presentation_gate.py`、`test_presentation_rules_config.py` 覆盖三档规则与来源比对；E2E `generated-interface.e2e.ts` 的「产物展示迁移」覆盖受控渲染与刷新恢复、降级回退与多产物绑定。

## 查询记录展示迁移（#157 引入，#178 全面受控化）

查询记录的结果表、对比、图表与文献依据自 #178 起统一由受控组件呈现（结果表/对比用 `Table`，趋势用 `Chart`，文献依据用 `Quote` 保留原文与出处），主助手把来源查询记录中的数值、单位、SMILES 与文献字段逐字转写为组件参数，不再使用 `HtmlView` + `dataRef`，宿主也不注入查询记录载荷。

- **提示词与呈现决策路由**：中文系统提示词（`prompt.ts` 的 `DISPLAY_ROUTING_RULES`、`QUERY_RECORD_EXAMPLE` 等）、主助手 `## 生成界面` 段与 `generate_interface` 工具描述、`LlmPresentationClassifier.SYSTEM_PROMPT` 一致要求受控组件转写 + `descriptor.source_tool_call_ids` 标注，分类器对数值/文献补写、改写、四舍五入或与来源不一致判 `hard_deny` 且不因用户意图放宽；出现 `HtmlView` 或 `dataRef` 则由 `FreeViewForbiddenRule` 在分类器前确定性拒绝。
- **关联映射**（`apps/web/src/generative-ui/query-record.ts`）：`queryRecordIdsFor(descriptor, archived)` 优先使用 `descriptor.source_tool_call_ids`；只有 `archived === true` 的旧归档自由视图程序才回退用 `validateLegacyInterface`（失败时按字面引用）解析 `query_record:<tool_call_id>`。`bindQueryRecordInterfaces` 把只引用一个查询记录的界面绑定到该记录的工具调用 id；引用多个或无引用的界面保持独立渲染。`isGeneratedInterfaceUsable` 对非归档 `HtmlView` 程序直接返回 `false`。
- **替换与降级**：`GeneratedQueryRecord` 在界面记录决策为 `allow` 且前端 `validateInterface` 通过时用受控生成界面替换启发式正文（`query-generated` 插槽），原生外壳（服务/查询名/状态/耗时、摘要、领域核验、`ReviewBar` 审核结论与 `QueryValidationStatus`）不变；`deny`/`downgrade`、解析/校验失败（含 `free_view_forbidden`）、渲染异常或实时流里偶发出现的 `HtmlView` 界面一律回退既有启发式 `QueryRecordCard` 并显示中文业务理由（`businessReason`），不空白、无 `role="alert"`、不挂载 iframe。刷新后 `stream.reviews` 未由 SSE 重建时，未匹配到当前查询记录的旧归档界面作为独立归档块只读回放。
- **显示路由取舍**：本路由取代 ADR-0012 / #157 时期「数据关键查询展示走自由视图 + `dataRef`」的旧决策（与 `GLOSSARY.md` 和 ADR-0016 的受控生成式界面方向一致）：所有新数据关键展示都转写到受控组件字面量并以 `source_tool_call_ids` 做来源审核比对，自由视图只保留历史只读回放。
- **测试**：`apps/web/src/generative-ui/query-record.test.ts`（来源绑定、非归档 `HtmlView` 不绑定、仅归档 `dataRef` 绑定、可用性）、`WorkspaceQueryRecordDisplay.test.tsx` 与 `WorkspaceFreeViewData.test.tsx`（受控替换启发式、原生审核与核验保留、降级/拒绝/非法程序回退与中文理由、实时 `HtmlView` 不注入不渲染、旧 `dataRef` 归档回放只读与凭据剥离）、`generated-interface.e2e.ts` 的「查询记录展示迁移」与「新界面自由视图与 dataRef 退役」；运行时 `test_generative_interface.py` 与 `test_presentation_classifier.py` 校验确定性拒绝与提示路由。

## 合同扩展的范围说明

- **`surface` 字段**：见「上下文与协作明细 surface（#159 引入，#177 退役替换）」；合同保留该可选字段（缺省 `message`）以解析旧归档，新路径只接受 `message`。
- **`error_code="invalid_smiles"`**（`molecule-properties` / `packages/contracts` 的物性查询结果）：为 #155 提供可结构化审计与展示的非法 SMILES 错误码（查询结果中对应条目返回 `error_code`，不静默丢弃），属于既有领域查询错误契约的明确化，保留并记录理由。
- **`artifact.created` 的 `validation_state` / `validation_report`**：如「产物展示迁移（#158）」所述，用于原生核验状态与产物投影的即时一致性，保留并记录理由。

## 安全回归测试

- 新路径单测：`apps/web/src/generative-ui/validate.test.ts`（`HtmlView`/`dataRef`/`__SEXTANS_DATA__` 判 `free_view_forbidden`、逐禁用词 `banned_term`、动作白名单、受控校验）、`GeneratedInterface.test.tsx`（`deny`/校验失败/渲染异常回退原生并保留中文业务理由、无 `role="alert"`、非归档 `HtmlView` 不挂载 iframe 不调用 resolver、旧归档回放）、`query-record.test.ts`、`WorkspaceFreeViewData.test.tsx` / `WorkspaceQueryRecordDisplay.test.tsx` / `WorkspaceArtifactDisplay.test.tsx`（新路径零注入零 iframe、旧归档 `dataRef` 只读回放与凭据剥离）；后端 `services/agent-runtime/tests/test_generative_interface.py` 与 `test_presentation_classifier.py`（`FreeViewForbiddenRule` `FREE_VIEW_FORBIDDEN`/`DATA_REF_FORBIDDEN` 确定性拒绝且不调用分类器、白名单/提示词/主助手提示/分类器提示不含 `HtmlView`/`自由视图`/`dataRef`、提示长度收缩，`TestTerminologyLocalizationAndVersionPinning` 覆盖逐禁用词拒绝、版本绑定与运行时加载器拒绝版本/摘要漂移）；共享契约 `packages/contracts/tests/test_generative_ui_contracts.py` 与 `apps/web/src/contracts-schema.test.ts` 覆盖描述符 round-trip 与 JSON Schema `additionalProperties: false` 拒绝额外 `dataRef` 字段。
- 旧归档回放单测：`apps/web/src/generative-ui/legacy/policy.test.ts`（固定 URL 精确匹配、CSP、SRI、数据转义注入、高度 clamp）、`legacy/HtmlView.test.tsx`（`sandbox="allow-scripts"` 无同源、`event.source` 校验、`dataRef` 归一化）、`legacy/inline-data.test.ts` / `legacy/data.test.ts` / `legacy/conformer-view.test.tsx`（仅旧归档回放规则）。
- 本地化/术语/版本测试：`apps/web/src/generative-ui/terminology.test.ts`（禁用词精确清单、组件/分组/函数描述与提示词/规则/示例扫描、提示词无 `HtmlView`/`自由视图`/`dataRef`）、`localization.test.tsx`、`generated-artifacts.test.ts`、`prompt.test.ts`、`version-pinning.test.ts`、`telemetry.test.ts`。
- E2E：`apps/web/e2e/generated-interface.e2e.ts` 的「新界面自由视图与 dataRef 退役」与「新路径实时自由视图查询记录事件回退启发式…」覆盖实时 `HtmlView`/`dataRef` 事件零 iframe、零 `__SEXTANS_DATA__`、回退原生只读并保留中文理由、刷新后仍无 iframe 与 CDN 请求；「旧归档自由视图只读回放与只读交互闸门」「旧归档 3D 分子自由视图只读回放」与「旧归档查询记录自由视图…」覆盖归档沙箱/CSP/Trusted Types/水槽护栏、继续提问手势与确认发送、自动发送忽略、字面非法 URL 与缺记录占位/降级、多引用与刷新重放；「受控 3D 分子视图」覆盖受控 `Molecule3D` 零外联与坐标比对。`make openui-build-check` 验证生产包排除 devtools。
- 执行入口：`make check` 运行前端 vitest（含上述单元测试与生成物漂移测试）与后端 pytest；`make openui-check` 验证生成物与源一致；`make e2e` 运行 Playwright 回归。
