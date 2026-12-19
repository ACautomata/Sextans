from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChatMessage:
    """One chat turn in the vendor-neutral provider format."""

    role: str
    content: str
    name: str | None = None
    tool_call_id: str | None = None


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


@dataclass(frozen=True)
class ChatResponse:
    """A complete (non-streamed) chat completion."""

    content: str
    model: str
    usage: TokenUsage | None = None


@dataclass(frozen=True)
class EmbeddingResponse:
    """Vectors returned for a batch of input texts."""

    vectors: tuple[tuple[float, ...], ...]
    model: str
    prompt_tokens: int | None = None
