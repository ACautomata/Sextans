from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from runtime.app.memory.errors import MemoryInvalidInput


class MemoryArguments:
    """Typed reader for runtime memory tool arguments with bounded validation."""

    def __init__(self, args: Mapping[str, Any]) -> None:
        if not isinstance(args, Mapping):
            raise MemoryInvalidInput("工具参数必须是对象")
        self._args: dict[str, Any] = dict(args)

    def reject_unknown(self, allowed: frozenset[str]) -> None:
        unknown = sorted(set(self._args) - allowed)
        if unknown:
            raise MemoryInvalidInput(
                "包含未定义的参数", details={"unknown": unknown}
            )

    def raw(self, name: str, default: Any = None) -> Any:
        return self._args.get(name, default)

    def present(self, name: str) -> bool:
        return name in self._args and self._args[name] is not None

    def integer(
        self,
        name: str,
        *,
        default: int | None = None,
        minimum: int | None = None,
        maximum: int | None = None,
        required: bool = False,
    ) -> int | None:
        value = self._args.get(name)
        if value is None:
            if required:
                raise MemoryInvalidInput(f"{name} 必填")
            return default
        if isinstance(value, bool) or not isinstance(value, int):
            raise MemoryInvalidInput(f"{name} 必须是整数")
        if minimum is not None and value < minimum:
            raise MemoryInvalidInput(f"{name} 不能小于 {minimum}")
        if maximum is not None and value > maximum:
            raise MemoryInvalidInput(f"{name} 不能大于 {maximum}")
        return value

    def text(
        self,
        name: str,
        *,
        default: str | None = None,
        min_length: int = 1,
        max_length: int,
        required: bool = False,
    ) -> str | None:
        value = self._args.get(name)
        if value is None:
            if required:
                raise MemoryInvalidInput(f"{name} 必填")
            return default
        if not isinstance(value, str):
            raise MemoryInvalidInput(f"{name} 必须是字符串")
        if len(value) < min_length:
            raise MemoryInvalidInput(f"{name} 不能为空")
        if len(value) > max_length:
            raise MemoryInvalidInput(f"{name} 长度不能超过 {max_length} 个字符")
        return value

    def boolean(self, name: str, *, default: bool = False) -> bool:
        value = self._args.get(name)
        if value is None:
            return default
        if not isinstance(value, bool):
            raise MemoryInvalidInput(f"{name} 必须是布尔值")
        return value

    def uuid(self, name: str, *, required: bool = False) -> UUID | None:
        value = self._args.get(name)
        if value is None:
            if required:
                raise MemoryInvalidInput(f"{name} 必填")
            return None
        if not isinstance(value, str):
            raise MemoryInvalidInput(f"{name} 必须是 UUID 字符串")
        try:
            return UUID(value)
        except ValueError as exc:
            raise MemoryInvalidInput(f"{name} 必须是有效的 UUID") from exc
