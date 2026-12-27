from __future__ import annotations

import re
from collections.abc import Sequence

from sextans.contracts import InterfaceDescriptor, PresentationDecision

from runtime.app.presentation.library import InterfaceSpec
from runtime.app.presentation.model import (
    AuthoritativeRecordQuery,
    DataReferenceExtractor,
    PresentationContext,
    PresentationRule,
    PresentationViolation,
    TermMatcher,
)

AT_SYMBOL = re.compile(r"@([A-Za-z_][A-Za-z0-9_]*)")
COMPONENT_CALL = re.compile(r"(?<![A-Za-z0-9_@.$])([A-Z][A-Za-z0-9_]*)\s*\(")
FORBIDDEN_STATEMENT = re.compile(r"\b(?:Query|Mutation)\s*\(")
ROOT_ASSIGNMENT = re.compile(r"(?m)^\s*root\s*=")
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class ProgramText:
    """Separates executable code from visible string literals without a full parser."""

    def __init__(self, source: str) -> None:
        code_parts: list[str] = []
        literals: list[str] = []
        index = 0
        length = len(source)
        while index < length:
            char = source[index]
            if char != '"':
                code_parts.append(char)
                index += 1
                continue
            index += 1
            buffer: list[str] = []
            while index < length:
                current = source[index]
                if current == "\\" and index + 1 < length:
                    escaped = source[index + 1]
                    if escaped in {"n", "t", "r"}:
                        buffer.append(" ")
                        index += 2
                    elif escaped == "u" and index + 5 < length:
                        digits = source[index + 2 : index + 6]
                        if len(digits) == 4 and set(digits) <= HEX_DIGITS:
                            buffer.append(chr(int(digits, 16)))
                            index += 6
                        else:
                            buffer.append(escaped)
                            index += 2
                    else:
                        buffer.append(escaped)
                        index += 2
                    continue
                if current == '"':
                    index += 1
                    break
                buffer.append(current)
                index += 1
            literals.append("".join(buffer))
            code_parts.append('""')
        self.code = "".join(code_parts)
        self.literals = literals


class InterfaceEnvelopeRule:
    """Descriptor envelope must carry the supported schema, kind, library and version."""

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
    ) -> PresentationViolation | None:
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


class ReadOnlyStatementRule:
    """Generated interfaces are read-only: Query/Mutation statements are rejected."""

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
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

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
    ) -> PresentationViolation | None:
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

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
    ) -> PresentationViolation | None:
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


class BannedTermRule:
    """Visible interface text must not expose internal or banned terminology."""

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
    ) -> PresentationViolation | None:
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

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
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

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
    ) -> PresentationViolation | None:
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
        self, descriptor: InterfaceDescriptor, context: PresentationContext
    ) -> PresentationViolation | None:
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
            if not await self._records.exists(reference, context):
                return PresentationViolation(
                    rule="authoritative_data",
                    code="AUTHORITATIVE_DATA_NOT_FOUND",
                    message="界面引用的数据不存在于当前研发任务",
                )
        return None


class DeterministicPresentationRules:
    """Runs the deterministic presentation rules in order and returns the first violation."""

    def __init__(
        self, spec: InterfaceSpec, rules: Sequence[PresentationRule] | None = None
    ) -> None:
        self._spec = spec
        self._rules = (
            tuple(rules)
            if rules is not None
            else (
                InterfaceEnvelopeRule(),
                ReadOnlyStatementRule(),
                NonDeterministicFunctionRule(),
                SymbolWhitelistRule(),
                BannedTermRule(),
                RootComponentRule(),
                ProgramDowngradeRule(),
            )
        )

    @property
    def spec(self) -> InterfaceSpec:
        return self._spec

    def first_violation(self, descriptor: InterfaceDescriptor) -> PresentationViolation | None:
        for rule in self._rules:
            violation = rule.check(descriptor, self._spec)
            if violation is not None:
                return violation
        return None
