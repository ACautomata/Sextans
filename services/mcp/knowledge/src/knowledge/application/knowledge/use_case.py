from __future__ import annotations

import time
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from sextans_common import Uuid7
from sextans_contracts import (
    FetchPassageInput,
    FetchPassageOutput,
    ListCorporaOutput,
    SearchKnowledgeOutput,
)

from knowledge.application.knowledge.model import (
    InvalidKnowledgeQuery,
    PassageNotFound,
    RetrievalLogEntry,
    ScoredPassage,
    SearchCriteria,
)
from knowledge.application.knowledge.repository import KnowledgeRepository
from knowledge.application.knowledge.retriever import RetrievalEngine


class ListCorpora:
    def __init__(self, repository: KnowledgeRepository) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID, role: str | None) -> ListCorporaOutput:
        corpora = await self._repository.list_corpora(tenant_id, role)
        records = [corpus.to_record() for corpus in corpora]
        summary = (
            f"共 {len(records)} 个可用语料库" if records else "当前没有可用的语料库"
        )
        return ListCorporaOutput(corpora=records, total=len(records), summary=summary)


class SearchKnowledge:
    def __init__(self, repository: KnowledgeRepository, engine: RetrievalEngine) -> None:
        self._repository = repository
        self._engine = engine

    async def execute(
        self,
        tenant_id: UUID,
        role: str | None,
        query: object,
        corpus_ids: object = None,
        source_types: object = None,
        filters: object = None,
        top_k: object = 8,
    ) -> SearchKnowledgeOutput:
        criteria = SearchCriteria.from_request(
            query, corpus_ids, source_types, filters, top_k
        )
        started = time.monotonic()
        result = await self._engine.search(tenant_id, role, criteria)
        duration_ms = int((time.monotonic() - started) * 1000)
        cards = [passage.to_evidence_card() for passage in result.passages]
        await self._repository.record_retrieval(
            RetrievalLogEntry(
                id=Uuid7.new(),
                tenant_id=tenant_id,
                query=criteria.query,
                filters=self._log_filters(criteria),
                top_k=criteria.top_k,
                scores=[
                    {"passage_id": card.passage_id, "score": card.score} for card in cards
                ],
                fallback=result.fallback,
                duration_ms=duration_ms,
                created_at=datetime.now(UTC),
            )
        )
        return SearchKnowledgeOutput(
            query=criteria.query,
            passages=cards,
            total=len(cards),
            fallback=result.fallback,
            low_confidence=result.low_confidence,
            summary=self._summary(criteria.query, len(cards), result.low_confidence),
        )

    @staticmethod
    def _log_filters(criteria: SearchCriteria) -> dict[str, object]:
        filters: dict[str, object] = {}
        if criteria.corpus_ids:
            filters["corpus_ids"] = [str(item) for item in criteria.corpus_ids]
        if criteria.source_types:
            filters["source_types"] = [item.value for item in criteria.source_types]
        if criteria.filters is not None:
            filters["filters"] = criteria.filters.model_dump(exclude_none=True)
        return filters

    @staticmethod
    def _summary(query: str, count: int, low_confidence: bool) -> str:
        if count == 0:
            return f"未找到与「{query}」相关的文献依据"
        base = f"检索「{query}」共命中 {count} 条文献依据"
        return f"{base}，置信度较低" if low_confidence else base


class FetchPassage:
    def __init__(self, repository: KnowledgeRepository) -> None:
        self._repository = repository

    async def execute(
        self, tenant_id: UUID, role: str | None, passage_id: object
    ) -> FetchPassageOutput:
        try:
            parsed = FetchPassageInput.model_validate({"passage_id": passage_id})
        except ValidationError as exc:
            raise InvalidKnowledgeQuery("文献片段编号不能为空") from exc
        stripped = parsed.passage_id.strip()
        if not stripped:
            raise InvalidKnowledgeQuery("文献片段编号不能为空")
        try:
            chunk_id = UUID(stripped)
        except ValueError as exc:
            raise PassageNotFound(str(passage_id)) from exc
        retrieved = await self._repository.get_passage(tenant_id, role, chunk_id)
        if retrieved is None:
            raise PassageNotFound(str(passage_id))
        passage = ScoredPassage(
            chunk=retrieved.chunk,
            document=retrieved.document,
            corpus=retrieved.corpus,
            score=0.0,
        ).to_detail()
        location = retrieved.chunk.locator.describe()
        summary = (
            f"{retrieved.document.title} · {location}"
            if location
            else retrieved.document.title
        )
        return FetchPassageOutput(passage=passage, summary=summary)
