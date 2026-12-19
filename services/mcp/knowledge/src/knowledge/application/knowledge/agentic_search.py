from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID

from knowledge.application.knowledge.model import ScoredPassage, SearchCriteria
from knowledge.application.knowledge.repository import KnowledgeRepository
from knowledge.application.knowledge.tokenizer import SearchTokenizer

AGENTIC_SEARCH_FALLBACK = "agentic_search"
DEFAULT_MAX_ROUNDS = 3
DEFAULT_BUDGET_SECONDS = 30.0
DEFAULT_LOW_CONFIDENCE_THRESHOLD = 0.35
DEFAULT_DEEP_READ_LIMIT = 5
DEFAULT_DEEP_READ_BOOST = 0.25

logger = logging.getLogger(__name__)


class QueryRewriter(Protocol):
    """Query rewriting seam for the internal agentic-search fallback."""

    async def rewrite(self, query: str, round_index: int) -> list[str]: ...


class NoOpQueryRewriter:
    async def rewrite(self, query: str, round_index: int) -> list[str]:
        return []


class ExternalSearchTool(Protocol):
    """Seam for external search tools; the first version ships a no-op implementation."""

    async def search(
        self, tenant_id: UUID, role: str | None, criteria: SearchCriteria, query: str
    ) -> list[ScoredPassage]: ...


class NoOpExternalSearchTool:
    async def search(
        self, tenant_id: UUID, role: str | None, criteria: SearchCriteria, query: str
    ) -> list[ScoredPassage]:
        return []


class PassageRetriever(Protocol):
    """Single-query retrieval step used by the agentic-search loop."""

    async def retrieve(
        self, tenant_id: UUID, role: str | None, criteria: SearchCriteria, query: str
    ) -> list[ScoredPassage]: ...


@dataclass(frozen=True)
class AgenticSearchOptions:
    max_rounds: int = DEFAULT_MAX_ROUNDS
    budget_seconds: float = DEFAULT_BUDGET_SECONDS
    low_confidence_threshold: float = DEFAULT_LOW_CONFIDENCE_THRESHOLD
    deep_read_limit: int = DEFAULT_DEEP_READ_LIMIT
    deep_read_boost: float = DEFAULT_DEEP_READ_BOOST


@dataclass(frozen=True)
class AgenticSearchResult:
    passages: list[ScoredPassage]
    timed_out: bool = False
    low_confidence: bool = False


class PassageDeepReader:
    """Reads full passages (fetch_passage) and boosts candidates matching the queries."""

    def __init__(self, repository: KnowledgeRepository, limit: int, boost: float) -> None:
        self._repository = repository
        self._limit = limit
        self._boost = boost

    async def read(
        self,
        tenant_id: UUID,
        role: str | None,
        passages: Sequence[ScoredPassage],
        queries: Sequence[str],
    ) -> list[ScoredPassage]:
        tokens = self._query_tokens(queries)
        ranked = sorted(passages, key=lambda item: (-item.score, str(item.chunk.id)))
        read: list[ScoredPassage] = []
        for index, passage in enumerate(ranked):
            if index >= self._limit or not tokens:
                read.append(passage)
                continue
            detail = await self._repository.get_passage(tenant_id, role, passage.chunk.id)
            if detail is None:
                read.append(passage)
                continue
            coverage = self._coverage(tokens, detail.chunk.content)
            boosted = min(1.0, passage.score * (1.0 + self._boost * coverage))
            read.append(replace(passage, score=boosted))
        return read

    @staticmethod
    def _query_tokens(queries: Sequence[str]) -> list[str]:
        tokens: list[str] = []
        seen: set[str] = set()
        for query in queries:
            for token in SearchTokenizer.tokenize(query):
                if token not in seen:
                    seen.add(token)
                    tokens.append(token)
        return tokens

    @staticmethod
    def _coverage(tokens: Sequence[str], content: str) -> float:
        available = set(SearchTokenizer.index_tokens(content))
        matched = sum(1 for token in tokens if token in available)
        return matched / len(tokens)


class AgenticSearch:
    """Bounded multi-round fallback: rewrite -> retrieve -> deep read within a time budget."""

    def __init__(
        self,
        repository: KnowledgeRepository,
        retriever: PassageRetriever,
        rewriter: QueryRewriter | None = None,
        external_search: ExternalSearchTool | None = None,
        options: AgenticSearchOptions | None = None,
    ) -> None:
        self._retriever = retriever
        self._rewriter = rewriter or NoOpQueryRewriter()
        self._external_search = external_search or NoOpExternalSearchTool()
        self._options = options or AgenticSearchOptions()
        self._deep_reader = PassageDeepReader(
            repository,
            limit=self._options.deep_read_limit,
            boost=self._options.deep_read_boost,
        )

    async def run(
        self,
        tenant_id: UUID,
        role: str | None,
        criteria: SearchCriteria,
        initial: Sequence[ScoredPassage],
        started: float,
    ) -> AgenticSearchResult:
        merged: dict[str, ScoredPassage] = {str(item.chunk.id): item for item in initial}
        raw_scores: dict[str, float] = {str(item.chunk.id): item.score for item in initial}
        deadline = started + self._options.budget_seconds
        timed_out = False
        degraded = False
        for round_index in range(self._options.max_rounds):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                rewrites = await asyncio.wait_for(
                    self._rewriter.rewrite(criteria.query, round_index), timeout=remaining
                )
            except TimeoutError:
                timed_out = True
                break
            except Exception:
                logger.warning(
                    "query rewriter failed; returning partial results", exc_info=True
                )
                degraded = True
                break
            if not rewrites:
                break
            for alternative in rewrites:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    found = await asyncio.wait_for(
                        self._retriever.retrieve(tenant_id, role, criteria, alternative),
                        timeout=remaining,
                    )
                except TimeoutError:
                    timed_out = True
                    break
                self._merge(merged, raw_scores, found)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    external = await asyncio.wait_for(
                        self._external_search.search(tenant_id, role, criteria, alternative),
                        timeout=remaining,
                    )
                except TimeoutError:
                    timed_out = True
                    break
                self._merge(merged, raw_scores, external)
            if timed_out:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                ranked = await asyncio.wait_for(
                    self._deep_reader.read(
                        tenant_id,
                        role,
                        self._rank(merged.values(), criteria.top_k),
                        [criteria.query, *rewrites],
                    ),
                    timeout=remaining,
                )
            except TimeoutError:
                timed_out = True
                break
            merged = {str(item.chunk.id): item for item in ranked}
            if ranked and not self._is_low_confidence(ranked, raw_scores):
                break
        final = self._rank(merged.values(), criteria.top_k)
        low_confidence = (
            timed_out or degraded or self._is_low_confidence(final, raw_scores)
        )
        return AgenticSearchResult(
            passages=final, timed_out=timed_out, low_confidence=low_confidence
        )

    @staticmethod
    def _merge(
        merged: dict[str, ScoredPassage],
        raw_scores: dict[str, float],
        passages: Sequence[ScoredPassage],
    ) -> None:
        for passage in passages:
            key = str(passage.chunk.id)
            existing_raw = raw_scores.get(key)
            if existing_raw is None or passage.score > existing_raw:
                raw_scores[key] = passage.score
            existing = merged.get(key)
            if existing is None or passage.score > existing.score:
                merged[key] = passage

    @staticmethod
    def _rank(passages: Sequence[ScoredPassage], top_k: int) -> list[ScoredPassage]:
        ordered = sorted(passages, key=lambda item: (-item.score, str(item.chunk.id)))
        return ordered[:top_k]

    def _is_low_confidence(
        self,
        passages: Sequence[ScoredPassage],
        raw_scores: dict[str, float],
    ) -> bool:
        if not passages:
            return True
        return all(
            raw_scores.get(str(passage.chunk.id), passage.score)
            < self._options.low_confidence_threshold
            for passage in passages
        )
