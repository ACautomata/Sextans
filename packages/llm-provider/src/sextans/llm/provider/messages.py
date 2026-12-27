from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import uuid4


class ToolCallId:
    """Identity of one tool call, preserved across provider and runtime conversion.

    Provider-supplied ids are kept verbatim. Missing ids receive a generated fallback that
    is unique across calls and turns.
    """

    _FALLBACK_PREFIX = "call-"

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("tool call id must be a non-empty string")
        self._value = value

    @property
    def value(self) -> str:
        return self._value

    @classmethod
    def parse(cls, value: object) -> ToolCallId | None:
        if isinstance(value, str) and value:
            return cls(value)
        return None

    @classmethod
    def for_value(cls, value: object) -> ToolCallId:
        return cls.parse(value) or cls.generate()

    @classmethod
    def generate(cls) -> ToolCallId:
        return cls(f"{cls._FALLBACK_PREFIX}{uuid4().hex}")


@dataclass(frozen=True)
class ToolCall:
    """One tool invocation requested by the model, with JSON-encoded arguments."""

    id: str
    name: str
    arguments: str = "{}"


@dataclass(frozen=True)
class ToolSpec:
    """Vendor-neutral schema of one tool offered to the model."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolChoice:
    """How a chat model must choose among the offered tools.

    Supported choices are the provider modes ``auto``, ``none`` and ``required``, the
    LangChain alias ``any`` for ``required``, and a specific offered tool name.
    """

    mode: Literal["auto", "none", "required", "named"]
    name: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("auto", "none", "required", "named"):
            raise ValueError(
                f"unsupported tool_choice mode {self.mode!r}; "
                "expected 'auto', 'none', 'required' or 'named'"
            )
        if self.mode == "named":
            if not isinstance(self.name, str) or not self.name.strip():
                raise ValueError("named tool_choice requires a non-empty tool name")
        elif self.name is not None:
            raise ValueError(f"tool_choice mode {self.mode!r} does not accept a tool name")

    @classmethod
    def from_value(cls, value: Any) -> ToolChoice:
        """Parses a declared ``bind_tools(tool_choice=...)`` value into a validated choice."""
        if isinstance(value, cls):
            return value
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                "tool_choice must be 'auto', 'none', 'required' (or 'any') or an offered "
                f"tool name; got {value!r}"
            )
        choice = value.strip()
        if choice == "any":
            return cls(mode="required")
        if choice in ("auto", "none", "required"):
            return cls(mode=choice)
        return cls(mode="named", name=choice)

    def validate_for(self, tools: Sequence[ToolSpec]) -> ToolChoice:
        """Verifies this choice can be honored with the given offered tools."""
        offered = {tool.name for tool in tools}
        if not offered:
            raise ValueError(
                f"tool_choice {self.describe()!r} requires at least one offered tool"
            )
        if self.mode == "named" and self.name not in offered:
            available = ", ".join(sorted(offered))
            raise ValueError(
                f"tool_choice names unknown tool {self.name!r}; "
                "supported choices are 'auto', 'none', 'required' (or 'any') "
                f"or an offered tool name (offered: {available})"
            )
        return self

    def describe(self) -> str:
        return self.name if self.mode == "named" and self.name is not None else self.mode


@dataclass(frozen=True)
class ChatMessage:
    """One chat turn in the vendor-neutral provider format."""

    role: str
    content: str
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


@dataclass(frozen=True)
class ChatChunk:
    """One streamed delta from a chat completion."""

    delta: str
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class ChatResponse:
    """A complete (non-streamed) chat completion."""

    content: str
    model: str
    usage: TokenUsage | None = None
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class EmbeddingResponse:
    """Vectors returned for a batch of input texts."""

    vectors: tuple[tuple[float, ...], ...]
    model: str
    prompt_tokens: int | None = None
