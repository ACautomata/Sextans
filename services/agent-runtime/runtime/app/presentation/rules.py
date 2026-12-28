from __future__ import annotations

import re
from collections.abc import Sequence

from sextans.contracts import (
    InterfaceDescriptor,
    InterfaceSurface,
    PresentationDecision,
)

from runtime.app.presentation.library import InterfaceSpec
from runtime.app.presentation.model import (
    PresentationRule,
    PresentationRuleContext,
    PresentationViolation,
    TermMatcher,
)
from runtime.app.presentation.program import ProgramText

AT_SYMBOL = re.compile(r"@([A-Za-z_][A-Za-z0-9_]*)")
COMPONENT_CALL = re.compile(r"(?<![A-Za-z0-9_@.$])([A-Z][A-Za-z0-9_]*)\s*\(")
FORBIDDEN_STATEMENT = re.compile(r"\b(?:Query|Mutation)\s*\(")
ROOT_ASSIGNMENT = re.compile(r"(?m)^\s*root\s*=")



class InterfaceEnvelopeRule:
    """Descriptor envelope must carry the supported schema, kind, library and version."""

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        spec = context.spec
        if (
            descriptor.schema_version != spec.interface_schema_version
            or descriptor.kind != spec.interface_kind
            or descriptor.library != spec.library
            or descriptor.library_version != spec.library_version
        ):
            return PresentationViolation(
                rule="interface_envelope",
                code="UNSUPPORTED_INTERFACE_VERSION",
                message="界面描述版本与当前受支持的版本不一致",
            )
        return None


class SourceAnnotationRule:
    """New interfaces must annotate source query-record tool_call_ids."""

    MAX_IDS = 16
    ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        ids = descriptor.source_tool_call_ids
        if not ids:
            return PresentationViolation(
                rule="interface_source_annotation",
                code="SOURCE_ANNOTATION_MISSING",
                message="界面描述缺少来源标注，请标注来源查询记录的工具调用编号",
            )
        if len(ids) > self.MAX_IDS or any(
            not isinstance(item, str) or self.ID_PATTERN.fullmatch(item) is None for item in ids
        ):
            return PresentationViolation(
                rule="interface_source_annotation",
                code="SOURCE_ANNOTATION_INVALID",
                message="来源标注格式无效，请填写来源查询记录的工具调用编号",
            )
        return None


class ReadOnlyStatementRule:
    """Generated interfaces are read-only: Query/Mutation statements are rejected."""

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        if FORBIDDEN_STATEMENT.search(ProgramText(descriptor.program).code):
            return PresentationViolation(
                rule="interface_read_only",
                code="INTERFACE_STATEMENT_FORBIDDEN",
                message="界面程序包含不允许的查询或写入语句",
            )
        return None


class NonDeterministicFunctionRule:
    """Controlled components reject random and clock functions for deterministic replay."""

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        spec = context.spec
        if not spec.non_deterministic_functions:
            return None
        names = "|".join(sorted(spec.non_deterministic_functions))
        pattern = re.compile(rf"@?({names})\s*\(")
        if pattern.search(ProgramText(descriptor.program).code) is None:
            return None
        return PresentationViolation(
            rule="interface_determinism",
            code="NON_DETERMINISTIC_FUNCTION",
            message="界面程序使用了不确定的随机或时间功能",
        )


class SymbolWhitelistRule:
    """Every @function/@action and every component call must be in the build-time whitelist."""

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        spec = context.spec
        program = ProgramText(descriptor.program)
        for match in AT_SYMBOL.finditer(program.code):
            name = match.group(1)
            if name in spec.allowed_actions:
                continue
            if name in spec.denied_actions:
                return PresentationViolation(
                    rule="interface_actions",
                    code="ACTION_NOT_ALLOWED",
                    message="界面程序使用了不允许的操作",
                )
            if name in spec.functions or name in spec.builtin_functions:
                continue
            return PresentationViolation(
                rule="interface_whitelist",
                code="UNKNOWN_FUNCTION",
                message="界面程序使用了不支持的功能",
            )
        for match in COMPONENT_CALL.finditer(program.code):
            name = match.group(1)
            if name not in spec.components:
                return PresentationViolation(
                    rule="interface_whitelist",
                    code="UNKNOWN_COMPONENT",
                    message="界面程序使用了不支持的展示组件",
                )
        return None


class FreeViewForbiddenRule:
    """New interfaces never use the retired HtmlView free view or dataRef injection."""

    RULE = "interface_free_view"
    FREE_VIEW_PATTERN = re.compile(r"(?<![A-Za-z0-9_@.$])HtmlView\b")
    DATA_REF_PATTERN = re.compile(r"\bdataRef\b|\b__SEXTANS_DATA__\b")

    @classmethod
    def free_view_violation(cls) -> PresentationViolation:
        return PresentationViolation(
            rule=cls.RULE,
            code="FREE_VIEW_FORBIDDEN",
            message="自由视图已停用，请使用受控组件呈现内容并标注来源查询记录",
        )

    @classmethod
    def data_ref_violation(cls) -> PresentationViolation:
        return PresentationViolation(
            rule=cls.RULE,
            code="DATA_REF_FORBIDDEN",
            message="界面不支持数据引用注入，请将来源查询记录中的数据逐字转写到受控组件参数并标注来源",
        )

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        del context
        code = ProgramText(descriptor.program).code
        if self.FREE_VIEW_PATTERN.search(code) is not None:
            return self.free_view_violation()
        if self.DATA_REF_PATTERN.search(code) is not None:
            return self.data_ref_violation()
        return None


class BannedTermRule:
    """Visible interface text must not expose internal or banned terminology."""

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        spec = context.spec
        literals = ProgramText(descriptor.program).literals
        for term in spec.banned_terms:
            if any(TermMatcher(term).matches(literal) for literal in literals):
                return PresentationViolation(
                    rule="interface_terminology",
                    code="INTERFACE_BANNED_TERM",
                    message="界面程序包含不允许的术语，已拒绝",
                )
        return None


class RootComponentRule:
    """A program must define the root component that the renderer mounts."""

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        if ROOT_ASSIGNMENT.search(ProgramText(descriptor.program).code) is None:
            return PresentationViolation(
                rule="interface_structure",
                code="MISSING_ROOT",
                message="界面程序缺少可展示的根组件",
            )
        return None


class ProgramDowngradeRule:
    """A long but valid program is downgraded to keep rendering reliable."""

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        spec = context.spec
        if spec.program_downgrade_chars < len(descriptor.program) <= spec.program_max_chars:
            return PresentationViolation(
                rule="interface_size",
                code="INTERFACE_LONG_PROGRAM",
                message="界面内容较长，已降级为文字说明",
                decision=PresentationDecision.DOWNGRADE,
            )
        return None


class MessageSurfaceRule:
    """New interfaces render only in the message stream; detail surfaces are retired."""

    RULE = "interface_surface"
    CODE = "INTERFACE_SURFACE_FORBIDDEN"
    MESSAGE = "生成界面仅在消息流中展示，热点笔记等右侧明细区域由原生组件呈现"

    @classmethod
    def violation(cls) -> PresentationViolation:
        return PresentationViolation(rule=cls.RULE, code=cls.CODE, message=cls.MESSAGE)

    @classmethod
    def is_forbidden_surface(cls, value: object) -> bool:
        return isinstance(value, str) and value != InterfaceSurface.MESSAGE.value

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        del context
        raw_surface = descriptor.surface
        value = raw_surface.value if isinstance(raw_surface, InterfaceSurface) else str(raw_surface)
        if value != InterfaceSurface.MESSAGE.value:
            return self.violation()
        return None


class DeterministicPresentationRules:
    """Runs the deterministic presentation rules in order and returns the first violation."""

    def __init__(self, spec: InterfaceSpec, rules: Sequence[PresentationRule]) -> None:
        self._spec = spec
        self._rules = tuple(rules)

    @property
    def spec(self) -> InterfaceSpec:
        return self._spec

    async def first_violation(
        self, descriptor: InterfaceDescriptor, context: PresentationRuleContext
    ) -> PresentationViolation | None:
        for rule in self._rules:
            violation = await rule.check(descriptor, context)
            if violation is not None:
                return violation
        return None
