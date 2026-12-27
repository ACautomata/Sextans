from __future__ import annotations

import re
from collections.abc import Sequence

from sextans.contracts import InterfaceDescriptor

from runtime.app.presentation.library import InterfaceSpec
from runtime.app.presentation.model import PresentationRule, PresentationViolation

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
        match = pattern.search(ProgramText(descriptor.program).code)
        if match is None:
            return None
        return PresentationViolation(
            rule="interface_determinism",
            code="NON_DETERMINISTIC_FUNCTION",
            message=f"界面程序使用了不确定的随机或时间函数：@{match.group(1)}",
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
                    message=f"界面程序使用了不允许的动作：@{name}",
                )
            if name in spec.functions or name in spec.builtin_functions:
                continue
            return PresentationViolation(
                rule="interface_whitelist",
                code="UNKNOWN_FUNCTION",
                message=f"界面程序使用了不支持的函数或动作：@{name}",
            )
        for match in COMPONENT_CALL.finditer(program.code):
            name = match.group(1)
            if name not in spec.components:
                return PresentationViolation(
                    rule="interface_whitelist",
                    code="UNKNOWN_COMPONENT",
                    message=f"界面程序使用了不支持的组件：{name}",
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
            pattern = self._pattern(term)
            if any(pattern.search(literal) for literal in literals):
                return PresentationViolation(
                    rule="interface_terminology",
                    code="INTERFACE_BANNED_TERM",
                    message=f"界面程序包含不允许的术语：{term}",
                )
        return None

    def _pattern(self, term: str) -> re.Pattern[str]:
        body = r"\s+".join(re.escape(part) for part in term.split())
        return re.compile(rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_])", re.IGNORECASE)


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
                message=f"界面程序缺少根组件：root = {spec.root}([...])",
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
