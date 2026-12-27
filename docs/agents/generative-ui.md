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

- `apps/web/src/generative-ui/library.tsx`：加固后的组件库——移除非确定性函数 `Random/Pick/Shuffle/Now/Today`；#149 移除 `HtmlView`（自由视图在 #152 接入）；通过同 props 包装覆盖可见英文默认文案（`Select`/`Input`/`TextArea`/`Flashcard`/`Timer`）。
- `apps/web/src/generative-ui/prompt.ts`：中文系统提示词（受控组件模式，静态只读，绑定与 Query/Mutation 关闭）。
- `apps/web/src/generative-ui/validate.ts`：渲染前的严格校验与降级判定。
- `apps/web/src/generative-ui/GeneratedInterface.tsx`：`ThemeProvider` + `Renderer` 渲染与纯文本降级（错误边界兜底）。
- `apps/web/src/generative-ui/archive.ts`：从原始运行记录的 `tool.result` 派生界面，用于刷新恢复。
- `apps/web/src/generative-ui/generate-openui.node.ts`：构建期生成脚本。

## 生成产物（已提交）

`make openui`（等价于 `pnpm --filter @sextans/web generate:openui`）从适配层重新生成并写出四个文件：

- `apps/web/src/generative-ui/generated/openui-spec.json`：静态 spec 与白名单元数据。
- `apps/web/src/generative-ui/generated/system-prompt.zh.txt`：中文系统提示词。
- `services/agent-runtime/runtime/app/presentation/generated/openui-library.json`：运行时确定性校验使用的白名单（组件、函数、内建函数、允许/拒绝动作、非确定性函数、禁用词、长度上限与降级软上限 `program_downgrade_chars`）。
- `services/agent-runtime/runtime/app/presentation/generated/system-prompt.zh.txt`：运行时注入主助手系统提示词的同一份中文提示词。

`make openui-check` 与 `apps/web/src/generative-ui/generated-artifacts.test.ts` 校验提交产物与适配层一致（含 spec 摘要和提示词摘要）；运行时 `InterfaceLibrary` 还会校验白名单与合同的库名/版本/信封版本及提示词摘要。

## 升级 OpenUI 的流程

1. 在 `apps/web/package.json` 修改三个 `@openuidev/*` 包与 `zod` 的精确版本，并同步 `apps/web/src/generative-ui/library.tsx` 中的版本常量（`LIBRARY_VERSION`、`REACT_LANG_VERSION`、`LANG_CORE_VERSION`）以及 `packages/contracts/src/sextans/contracts/generative_ui.py` 的 `INTERFACE_LIBRARY_VERSION`。
2. `OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1 pnpm install` 更新锁文件。
3. 检查上游新增/移除的组件与函数：在 `library.tsx` 更新 `REMOVED_COMPONENTS`、`BUILTIN_FUNCTIONS`、`ALLOWED_ACTIONS`/`DENIED_ACTIONS` 与默认文案覆盖；必要时更新 `prompt.ts`。
4. `make openui` 重新生成 spec、白名单与提示词；`make schemas` 重新导出合同快照（若信封版本变更）。
5. 运行 `pnpm --filter @sextans/web test`（含 spec/提示词漂移与严格解析回归）、`uv run pytest`（合同与运行时校验）与 `make check`，并确认 `pnpm build` 产物不含 `data-openui-devtools-auto-mount`。
6. 版本变化记入 PR 描述；若仓库内有可靠性样本（`evals/` 或 issue #147 结果），重跑一次确认合法率不回退。

## 呈现决策审核门

`generate_interface` 工具调用与其它工具一样进入 `ReviewCoordinator.auto_review`，由 `PresentationGate` 给出 `allow` / `downgrade` / `deny`：

- **确定性规则先执行**（`presentation/rules.py`）：信封版本与参数 schema（`GenerateInterfaceInput`）、`Query`/`Mutation` 拒绝、受控组件非确定性函数拒绝、构建期白名单内的组件/函数/动作、禁用词、根组件、程序长度上限（超过 12000 字符拒绝；超过 8000 字符且未超上限降级为文字说明），以及权威数据引用检查。确定性规则给出 `deny` 或 `downgrade` 时不再调用分类器。
- **权威数据引用端口**：`PresentationGate(data_rule=AuthoritativeDataRule(extractor, records))` 是可注入接缝。`DataReferenceExtractor` 从界面描述提取 `DataReference(kind, record_id)`；`AuthoritativeRecordQuery.exists(reference, context)` 按当前租户/研发任务返回引用是否存在。缺失、格式错误或未配置核验端口都拒绝；默认无提取器时规则不生效，待自由视图 `dataRef`（#153）接入时注入实现。
- **可插拔分类器**：`PresentationClassifier` 协议只要求 `async classify(descriptor, context) -> PresentationOutcome`。`LlmPresentationClassifier` 使用 `ModelPurpose.PRESENTATION_REVIEW`（`PRESENTATION_REVIEW_*` 配置，与主助手/自动审核分别可配），中文提示词、只输出 JSON `{decision, reason}`。`ScriptedPresentationClassifier` 用于脚本模式与测试。超时（`PRESENTATION_CLASSIFIER_TIMEOUT_SECONDS`，默认 15 秒）、调用异常、输出不可解析或非法决策都降级为 `downgrade`（`CLASSIFIER_TIMEOUT` / `CLASSIFIER_UNAVAILABLE` / `CLASSIFIER_UNPARSEABLE`），不渲染界面。`PRESENTATION_CLASSIFIER_ENABLED=false` 时只走确定性规则。
- **业务文案与审计分离**：`PresentationOutcome.reason` 是面向业务人员的文案；`rule`、`code`、`source`（`rules` / `classifier` / `classifier_unavailable`）、`classifier`（模型名）是内部审计字段。`PresentationReasonGuard` 会把含禁用词或内部标识（如 `classifier`、`分类器`、`openui`、`presentation_classifier`）的理由替换为该决策的默认业务文案；前端 `GeneratedInterface.tsx` 的 `businessReason` 再做一次防御。界面只渲染 `reason`，`rule`/`code` 不得出现在可见文案中。
- **拒绝**：`review.decided` 事件与原始运行记录给出 `deny` 与理由；不执行工具、不产生 `interface.generated`；主助手的工具消息（`ToolMessageBuilder.denied`）返回结构化原因（`decision: deny`、`reason`、`error.details.rule/review_code`、`presentation`），模型可据此改写或说明。
- **降级**：工具正常完成，事件 `interface.generated` 带 `decision: downgrade` 与业务理由；前端 `GeneratedInterface` 渲染纯文本理由，不渲染 OpenUI 程序，消息流中原有启发式表格/审核状态保持可用。
- **审计**：原始运行记录 `review.decided` 的 payload 额外包含 `code` 与 `presentation` 审计对象（`decision`、`reason`、`rule`、`code`、`source`、`classifier`）；`tool.call` 的 `review` 决策与拒绝的 `tool.result` 的 `decision` 保留 `presentation` 与 `presentation_audit`，成功的 `tool.result` 在 `output` 中保留 `presentation`，界面描述全文仍完整归档。`interface.generated` SSE 事件与 `PresentationRecord` 契约字段不变（`decision`、`reason`、`rule`、`code`），其中 `reason` 是业务文案。

## 提示词与校验分工

- 后端（`services/agent-runtime/runtime/app/presentation/`）做确定性关键词/白名单校验与呈现决策（先确定性规则，再可插拔分类器），并写入审核事件与原始运行记录；它不解析 OpenUI Lang。
- 前端 `validate.ts` 运行 OpenUI 严格解析：根组件、组件/函数存在性、必填与类型、孤儿语句、`Query`/`Mutation`、非确定性函数、动作白名单与禁用词；失败或 `downgrade` 决策都降级为纯文本，不展示空白或报错页。
- 新的审查规则应加在 `presentation/rules.py` 与 `validate.ts` 两处并各配测试；新的呈现决策分类器只依赖 `PresentationClassifier` 协议。
