from __future__ import annotations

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


class ProgramCalls:
    """String-aware locator for component call argument lists in OpenUI Lang text.

    ``ProgramText`` is not a parser; it is the shared scanning primitive for the
    deterministic presentation rules that inspect component arguments without a
    full offline OpenUI parser.
    """

    def calls(self, program: str, component: str) -> list[tuple[str, ...]]:
        calls: list[tuple[str, ...]] = []
        index = 0
        length = len(program)
        while index < length:
            char = program[index]
            if char == '"':
                index = self._skip_string(program, index)
                continue
            if program.startswith(component, index) and self._is_identifier_char(
                program[index]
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

    def string_literal(self, fragment: str) -> str | None:
        text = ProgramText(fragment.strip())
        if text.code == '""' and len(text.literals) == 1:
            return text.literals[0]
        return None

    def split_array_items(self, inner: str) -> list[str]:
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
