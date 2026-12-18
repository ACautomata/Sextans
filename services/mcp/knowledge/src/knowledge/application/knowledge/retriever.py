from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from knowledge.application.knowledge.embedding import TextEmbedder
from knowledge.application.knowledge.model import (
    RetrievedChunk,
    ScoredPassage,
    SearchCriteria,
)
from knowledge.application.knowledge.repository import KnowledgeRepository

DEFAULT_RRF_K = 60
DEFAULT_LOW_CONFIDENCE_THRESHOLD = 0.35
DEFAULT_CANDIDATE_LIMIT = 50
DEFAULT_VECTOR_MIN_SIMILARITY = 0.2
DEFAULT_MAX_FALLBACK_ROUNDS = 3
DEFAULT_FALLBACK_BUDGET_SECONDS = 30.0
AGENTIC_SEARCH_FALLBACK = "agentic_search"


class Reranker(Protocol):
    """Pluggable reranking step; disabled by default in the first version."""

    async def rerank(
        self, query: str, passages: Sequence[ScoredPassage]
    ) -> list[ScoredPassage]: ...


class NoOpReranker:
    async def rerank(
        self, query: str, passages: Sequence[ScoredPassage]
    ) -> list[ScoredPassage]:
        return list(passages)


class QueryRewriter(Protocol):
    """Query rewriting seam for the internal agentic-search fallback."""

    async def rewrite(self, query: str, round_index: int) -> list[str]: ...


class NoOpQueryRewriter:
    async def rewrite(self, query: str, round_index: int) -> list[str]:
        return []


@dataclass(frozen=True)
class RetrievalOptions:
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD
    candidate_limit: int = DEFAULT_CANDIDATE_LIMIT
    vector_min_similarity: float = DEFAULT_VECTOR_MIN_SIMILARITY
    max_fallback_rounds: int = DEFAULT_MAX_FALLBACK_ROUNDS
    fallback_budget_seconds: float = DEFAULT_FALLBACK_BUDGET_SECONDS
    fallback_enabled: bool = True


@dataclass(frozen=True)
class RetrievalResult:
    passages: list[ScoredPassage]
    fallback: str | None = None
    low_confidence: bool = False


class RRFFusion:
    """Reciprocal Rank Fusion (k=60) over vector and lexical candidate lists."""

    def __init__(self, k: int = DEFAULT_RRF_K) -> None:
        self._k = k

    @property
    def k(self) -> int:
        return self._k

    def normalize(self, raw_score: float) -> float:
        best_possible = 2.0 / (self._k + 1)
        return min(1.0, raw_score / best_possible)

    def fuse(
        self, candidates: Sequence[RetrievedChunk], top_k: int
    ) -> list[ScoredPassage]:
        scored: list[ScoredPassage] = []
        for candidate in candidates:
            raw = 0.0
            if candidate.vector_rank is not None:
                raw += 1.0 / (self._k + candidate.vector_rank)
            if candidate.lexical_rank is not None:
                raw += 1.0 / (self._k + candidate.lexical_rank)
            if raw <= 0.0:
                continue
            scored.append(
                ScoredPassage(
                    chunk=candidate.chunk,
                    document=candidate.document,
                    corpus=candidate.corpus,
                    score=self.normalize(raw),
                )
            )
        scored.sort(key=lambda item: (-item.score, str(item.chunk.id)))
        return scored[:top_k]


class RetrievalEngine:
    """Hybrid retrieval with RRF fusion, optional reranker and agentic-search fallback."""

    def __init__(
        self,
        repository: KnowledgeRepository,
        embedder: TextEmbedder,
        fusion: RRFFusion | None = None,
        reranker: Reranker | None = None,
        rewriter: QueryRewriter | None = None,
        options: RetrievalOptions | None = None,
    ) -> None:
        self._repository = repository
        self._embedder = embedder
        self._fusion = fusion or RRFFusion()
        self._reranker = reranker or NoOpReranker()
        self._rewriter = rewriter or NoOpQueryRewriter()
        self._options = options or RetrievalOptions()

    async def search(
        self, tenant_id: UUID, role: str | None, criteria: SearchCriteria
    ) -> RetrievalResult:
        started = time.monotonic()
        passages = await self._retrieve(tenant_id, role, criteria, criteria.query)
        passages = await self._reranker.rerank(criteria.query, passages)
        fallback: str | None = None
        low_confidence = self._is_low_confidence(passages)
        if self._options.fallback_enabled and (not passages or low_confidence):
            fallback = AGENTIC_SEARCH_FALLBACK
            passages = await self._agentic_search(
                tenant_id, role, criteria, passages, started
            )
            low_confidence = self._is_low_confidence(passages)
        return RetrievalResult(
            passages=passages, fallback=fallback, low_confidence=low_confidence
        )

    async def _retrieve(
        self, tenant_id: UUID, role: str | None, criteria: SearchCriteria, query: str
    ) -> list[ScoredPassage]:
        vectors = await self._embedder.embed([query])
        candidates = await self._repository.search(
            tenant_id,
            role,
            criteria,
            vectors[0],
            self._options.candidate_limit,
            self._options.vector_min_similarity,
        )
        return self._fusion.fuse(candidates, criteria.top_k)

    async def _agentic_search(
        self,
        tenant_id: UUID,
        role: str | None,
        criteria: SearchCriteria,
        initial: Sequence[ScoredPassage],
        started: float,
    ) -> list[ScoredPassage]:
        merged: dict[str, ScoredPassage] = {str(item.chunk.id): item for item in initial}
        for round_index in range(self._options.max_fallback_rounds):
            if time.monotonic() - started > self._options.fallback_budget_seconds:
                break
            rewrites = await self._rewriter.rewrite(criteria.query, round_index)
            if not rewrites:
                break
            for alternative in rewrites:
                if time.monotonic() - started > self._options.fallback_budget_seconds:
                    break
                for passage in await self._retrieve(tenant_id, role, criteria, alternative):
                    key = str(passage.chunk.id)
                    existing = merged.get(key)
                    if existing is None or passage.score > existing.score:
                        merged[key] = passage
            best = self._rank(merged.values(), criteria.top_k)
            if best and not self._is_low_confidence(best):
                break
        return self._rank(merged.values(), criteria.top_k)

    @staticmethod
    def _rank(passages: Sequence[ScoredPassage], top_k: int) -> list[ScoredPassage]:
        ordered = sorted(passages, key=lambda item: (-item.score, str(item.chunk.id)))
        return ordered[:top_k]

    def _is_low_confidence(self, passages: Sequence[ScoredPassage]) -> bool:
        if not passages:
            return True
        return passages[0].score < self._options.low_confidence_threshold
