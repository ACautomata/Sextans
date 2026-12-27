from __future__ import annotations

from collections.abc import Sequence

from sextans.llm.provider import EmbeddingModel


class ProviderEmbedder:
    """Embeds text through the shared llm-provider embedding abstraction (default bge-m3)."""

    def __init__(self, model: EmbeddingModel) -> None:
        self._model = model

    @property
    def model_name(self) -> str:
        return self._model.model_name

    async def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        response = await self._model.embed(list(texts))
        return [tuple(float(value) for value in vector) for vector in response.vectors]
