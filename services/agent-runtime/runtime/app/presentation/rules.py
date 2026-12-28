from __future__ import annotations

import logging
import re
from collections.abc import Sequence

from sextans.contracts import (
    InterfaceDescriptor,
    InterfaceSurface,
    PresentationDecision,
)

from runtime.app.presentation.inline_data import FreeViewInlineDataDetector
from runtime.app.presentation.library import InterfaceSpec
from runtime.app.presentation.model import (
    AuthoritativeRecordQuery,
    DataReferenceExtractor,
    PresentationRule,
    PresentationRuleContext,
    PresentationViolation,
    TermMatcher,
)
from runtime.app.presentation.program import ProgramCalls, ProgramText

AT_SYMBOL = re.compile(r"@([A-Za-z_][A-Za-z0-9_]*)")
COMPONENT_CALL = re.compile(r"(?<![A-Za-z0-9_@.$])([A-Z][A-Za-z0-9_]*)\s*\(")
FORBIDDEN_STATEMENT = re.compile(r"\b(?:Query|Mutation)\s*\(")
ROOT_ASSIGNMENT = re.compile(r"(?m)^\s*root\s*=")

logger = logging.getLogger(__name__)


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


class FreeViewRule:
    """Free views need a dataRef and may only load pinned library URLs."""

    URL_PATTERN = re.compile(r"(?:https?:)?//[^\s\"'`<>()\\]+", re.IGNORECASE)
    NULL_LITERALS = frozenset({"null", "true", "false"})
    NUMBER_PATTERN = re.compile(r"-?\d+(?:\.\d+)?")

    def __init__(self) -> None:
        self._calls = ProgramCalls()

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        spec = context.spec
        for arguments in self._calls.calls(descriptor.program, spec.free_view_component):
            if not self._has_data_ref(arguments):
                return PresentationViolation(
                    rule="interface_free_view",
                    code="FREE_VIEW_DATA_REF_MISSING",
                    message="自由视图必须通过 dataRef 引用当前任务中的权威记录",
                )
            if not arguments:
                continue
            html = self._calls.string_literal(arguments[0])
            if html is None:
                continue
            offending = self._first_disallowed_url(
                html, spec.free_view_pinned_urls, spec.free_view_namespace_urls
            )
            if offending is not None:
                return PresentationViolation(
                    rule="interface_free_view",
                    code="FREE_VIEW_URL_NOT_ALLOWED",
                    message="自由视图使用了白名单之外的模块地址",
                )
        return None

    def _has_data_ref(self, arguments: tuple[str, ...]) -> bool:
        if len(arguments) < 2:
            return False
        value = arguments[1].strip()
        if not value:
            return False
        literal = self._calls.string_literal(value)
        if literal is not None:
            return bool(literal.strip())
        if value.startswith("["):
            if not value.endswith("]"):
                return False
            inner = value[1:-1].strip()
            if not inner:
                return False
            parts = self._calls.split_array_items(inner)
            if not parts:
                return False
            for part in parts:
                item = part.strip()
                if not item or item in self.NULL_LITERALS:
                    return False
                item_literal = self._calls.string_literal(item)
                if item_literal is not None and not item_literal.strip():
                    return False
                if item_literal is None and (
                    item.startswith("{") or self.NUMBER_PATTERN.fullmatch(item)
                ):
                    return False
            return True
        if value in self.NULL_LITERALS or value.startswith("{"):
            return False
        return self.NUMBER_PATTERN.fullmatch(value) is None

    def _first_disallowed_url(
        self,
        html: str,
        pinned_urls: frozenset[str],
        namespace_urls: frozenset[str],
    ) -> str | None:
        for match in self.URL_PATTERN.finditer(html):
            url = match.group(0)
            if url in namespace_urls:
                continue
            if url not in pinned_urls:
                return url
        return None


class FreeViewInlineDataRule:
    """Free views must read authoritative data from injected data, never inline it."""

    MESSAGES = {
        "coordinates": "自由视图不得内联分子坐标，3D 分子视图必须读取查询记录中的权威构象数据",
        "atom_literal": "自由视图不得自行拼凑分子几何，3D 分子视图必须读取查询记录中的权威构象数据",
        "smiles_geometry": (
            "自由视图不得由结构文本在页面内生成分子几何，"
            "3D 分子视图必须读取查询记录中的权威构象数据"
        ),
        "smiles": "自由视图不得内联分子结构文本，只能读取宿主注入的权威记录",
        "inline_data": "自由视图不得内联任务数据，只能读取宿主注入的权威记录",
        "scientific_value": "自由视图不得内联科学数值，只能读取宿主注入的权威记录",
    }
    DEFAULT_MESSAGE = "自由视图不得内联任务数据，只能读取宿主注入的权威记录"

    def __init__(self) -> None:
        self._calls = ProgramCalls()
        self._detector = FreeViewInlineDataDetector()

    async def check(
        self,
        descriptor: InterfaceDescriptor,
        context: PresentationRuleContext,
    ) -> PresentationViolation | None:
        spec = context.spec
        for arguments in self._calls.calls(descriptor.program, spec.free_view_component):
            if not arguments:
                continue
            html = self._calls.string_literal(arguments[0])
            if html is None:
                continue
            finding = self._detector.detect(html)
            if finding is not None:
                return PresentationViolation(
                    rule="interface_free_view",
                    code="FREE_VIEW_INLINE_DATA",
                    message=self.MESSAGES.get(finding.kind, self.DEFAULT_MESSAGE),
                )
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


class AuthoritativeDataRule:
    """Every referenced authoritative record must exist in the current research task."""

    def __init__(
        self,
        extractor: DataReferenceExtractor,
        records: AuthoritativeRecordQuery | None = None,
    ) -> None:
        self._extractor = extractor
        self._records = records

    async def check(
        self, descriptor: InterfaceDescriptor, context: PresentationRuleContext
    ) -> PresentationViolation | None:
        caller = context.presentation
        for reference in self._extractor.extract(descriptor):
            if not reference.is_valid:
                return PresentationViolation(
                    rule="authoritative_data",
                    code="INVALID_DATA_REFERENCE",
                    message="界面引用的数据格式无效",
                )
            if self._records is None:
                return PresentationViolation(
                    rule="authoritative_data",
                    code="AUTHORITATIVE_DATA_UNAVAILABLE",
                    message="暂无法核实界面引用的数据是否属于当前研发任务",
                )
            try:
                found = await self._records.exists(reference, caller)
            except Exception:
                logger.exception("authoritative record lookup failed for %s", reference.canonical)
                return PresentationViolation(
                    rule="authoritative_data",
                    code="AUTHORITATIVE_DATA_UNAVAILABLE",
                    message="暂无法核实界面引用的数据是否属于当前研发任务",
                )
            if not found:
                return PresentationViolation(
                    rule="authoritative_data",
                    code="AUTHORITATIVE_DATA_NOT_FOUND",
                    message="界面引用的数据不存在于当前研发任务",
                )
        return None


SURFACE_REFERENCE_KINDS: dict[str, str] = {
    InterfaceSurface.HOT_NOTE.value: "hot_note",
    InterfaceSurface.MEMORY_INDEX.value: "memory_index",
    InterfaceSurface.ACTIVITY_TIMELINE.value: "activity_timeline",
    InterfaceSurface.TEAM_BOARD.value: "team_board",
    InterfaceSurface.REVIEW_DETAIL.value: "review_record",
    InterfaceSurface.VALIDATION_DETAIL.value: "validation_report",
}


class SurfaceBindingRule:
    """A detail-interface surface must reference its authoritative task record."""

    def __init__(self, extractor: DataReferenceExtractor) -> None:
        self._extractor = extractor

    async def check(
        self, descriptor: InterfaceDescriptor, context: PresentationRuleContext
    ) -> PresentationViolation | None:
        caller = context.presentation
        raw_surface = descriptor.surface
        surface = raw_surface.value if hasattr(raw_surface, "value") else str(raw_surface)
        kind = SURFACE_REFERENCE_KINDS.get(surface)
        if kind is None:
            return None
        for reference in self._extractor.extract(descriptor):
            if (
                reference.is_valid
                and reference.kind == kind
                and reference.record_id == caller.session_id
            ):
                return None
        return PresentationViolation(
            rule="interface_surface",
            code="SURFACE_DATA_REFERENCE_MISMATCH",
            message="界面缺少对应当前研发任务权威记录的引用",
        )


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
