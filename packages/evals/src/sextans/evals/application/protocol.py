from __future__ import annotations

from enum import StrEnum


class ToolProtocol(StrEnum):
    """Tool-calling protocol used to drive the model under evaluation.

    ``legacy_json`` keeps the historical text JSON protocol for longitudinal
    comparison; ``native`` binds the production tool schema and parses native
    tool calls through the runtime adapter.
    """

    LEGACY_JSON = "legacy_json"
    NATIVE = "native"

    @classmethod
    def choices(cls) -> tuple[str, ...]:
        return tuple(item.value for item in cls)

    @classmethod
    def parse(cls, value: ToolProtocol | str) -> ToolProtocol:
        if isinstance(value, cls):
            return value
        try:
            return cls(value)
        except ValueError as exc:
            raise ValueError(
                f"unknown tool protocol {value!r}; expected one of {', '.join(cls.choices())}"
            ) from exc
