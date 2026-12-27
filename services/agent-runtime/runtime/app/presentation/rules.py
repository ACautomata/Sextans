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


class FreeViewRule:
    """Free views need a dataRef and may only load pinned library URLs."""

    URL_PATTERN = re.compile(r"(?:https?:)?//[^\s\"'`<>()\\]+", re.IGNORECASE)
    NULL_LITERALS = frozenset({"null", "true", "false"})
    NUMBER_PATTERN = re.compile(r"-?\d+(?:\.\d+)?")

    def check(
        self,
        descriptor: InterfaceDescriptor,
        spec: InterfaceSpec,
    ) -> PresentationViolation | None:
        for arguments in self._component_calls(descriptor.program, spec.free_view_component):
            if not self._has_data_ref(arguments):
                return PresentationViolation(
                    rule="interface_free_view",
                    code="FREE_VIEW_DATA_REF_MISSING",
                    message="自由视图必须通过 dataRef 引用当前任务中的权威记录",
                )
            if not arguments:
                continue
            html = self._string_literal(arguments[0])
            if html is None:
                continue
            offending = self._first_disallowed_url(
                html, spec.free_view_pinned_urls, spec.free_view_namespace_urls
            )
            if offending is not None:
                return PresentationViolation(
                    rule="interface_free_view",
                    code="FREE_VIEW_URL_NOT_ALLOWED",
                    message=f"自由视图使用了白名单之外的模块地址：{offending}",
                )
        return None

    def _component_calls(self, program: str, component: str) -> list[tuple[str, ...]]:
        calls: list[tuple[str, ...]] = []
        index = 0
        length = len(program)
        while index < length:
            char = program[index]
            if char == '"':
                index = self._skip_string(program, index)
                continue
            if program.startswith(component, index) and self._is_identifier_start(
                program, index, length
            ):
                previous = program[index - 1] if index > 0 else ""
                after = index + len(component)
                following = program[after] if after < length else ""
                if not self._is_identifier_char(previous) and not self._is_identifier_char(
                    following
                ):
                    cursor = after
                    while cursor < length and program[cursor].isspace():
                        cursor += 1
                    if cursor < length and program[cursor] == "(":
                        arguments, cursor = self._parse_arguments(program, cursor + 1)
                        calls.append(tuple(arguments))
                        index = cursor
                        continue
                index = after
                continue
            index += 1
        return calls

    def _is_identifier_start(self, program: str, index: int, length: int) -> bool:
        if index >= length:
            return False
        return self._is_identifier_char(program[index])

    def _is_identifier_char(self, char: str) -> bool:
        return char.isalnum() or char in {"_", "@", "$", "."}

    def _skip_string(self, program: str, index: int) -> int:
        index += 1
        length = len(program)
        while index < length:
            char = program[index]
            if char == "\\" and index + 1 < length:
                index += 2
                continue
            if char == '"':
                return index + 1
            index += 1
        return index

    def _parse_arguments(self, program: str, index: int) -> tuple[list[str], int]:
        arguments: list[str] = []
        start = index
        depth = 0
        length = len(program)
        while index < length:
            char = program[index]
            if char == '"':
                index = self._skip_string(program, index)
                continue
            if char in "([{":
                depth += 1
                index += 1
                continue
            if char in ")]}":
                if depth == 0 and char == ")":
                    arguments.append(program[start:index].strip())
                    return arguments, index + 1
                depth = max(0, depth - 1)
                index += 1
                continue
            if char == "," and depth == 0:
                arguments.append(program[start:index].strip())
                start = index + 1
            index += 1
        arguments.append(program[start:].strip())
        return arguments, index

    def _string_literal(self, fragment: str) -> str | None:
        text = ProgramText(fragment.strip())
        if text.code == '""' and len(text.literals) == 1:
            return text.literals[0]
        return None

    def _has_data_ref(self, arguments: tuple[str, ...]) -> bool:
        if len(arguments) < 2:
            return False
        value = arguments[1].strip()
        if not value:
            return False
        literal = self._string_literal(value)
        if literal is not None:
            return bool(literal.strip())
        if value.startswith("["):
            if not value.endswith("]"):
                return False
            inner = value[1:-1].strip()
            if not inner:
                return False
            parts = self._split_array_items(inner)
            if not parts:
                return False
            for part in parts:
                item = part.strip()
                if not item or item in self.NULL_LITERALS:
                    return False
                item_literal = self._string_literal(item)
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

    def _split_array_items(self, inner: str) -> list[str]:
        parts: list[str] = []
        start = 0
        depth = 0
        index = 0
        length = len(inner)
        while index < length:
            char = inner[index]
            if char == '"':
                index = self._skip_string(inner, index)
                continue
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth = max(0, depth - 1)
            elif char == "," and depth == 0:
                parts.append(inner[start:index])
                start = index + 1
            index += 1
        parts.append(inner[start:])
        return parts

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
                FreeViewRule(),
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
