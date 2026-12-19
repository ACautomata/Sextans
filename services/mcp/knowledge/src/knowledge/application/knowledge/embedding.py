from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol


class TextEmbedder(Protocol):
    """Vendor-neutral embedding seam backed by the shared llm-provider abstraction."""

    @property
    def model_name(self) -> str: ...

    async def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]: ...
