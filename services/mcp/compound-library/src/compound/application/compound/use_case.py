from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sextans_contracts import (
    GetCompoundOutput,
    ImportCompoundsOutput,
    SearchCompoundsOutput,
)

from compound.application.compound.model import (
    Compound,
    CompoundNotFound,
    CompoundSearchCriteria,
    InvalidCompoundQuery,
)
from compound.application.compound.repository import CompoundRepository
from compound.application.compound.source import (
    CompoundRow,
    CompoundSourceReader,
    InvalidCompoundRow,
)


class SearchCompounds:
    def __init__(self, repository: CompoundRepository) -> None:
        self._repository = repository

    async def execute(
        self, tenant_id: UUID, query: object, filters: object = None, top_k: object = 10
    ) -> SearchCompoundsOutput:
        criteria = CompoundSearchCriteria.from_request(query, filters, top_k)
        candidates = await self._repository.search(tenant_id, criteria)
        matched = [
            compound
            for compound in candidates
            if compound.satisfies(criteria.filters)
            and compound.match_score(criteria.query) > 0
        ]
        ranked = sorted(
            matched, key=lambda compound: (-compound.match_score(criteria.query), compound.name)
        )
        items = [compound.to_record() for compound in ranked[: criteria.top_k]]
        total = len(ranked)
        return SearchCompoundsOutput(
            query=criteria.query,
            items=items,
            total=total,
            summary=self._summary(criteria.query, total, len(items)),
        )

    @staticmethod
    def _summary(query: str, total: int, shown: int) -> str:
        if total == 0:
            return f"未找到与「{query}」匹配的化合物"
        if shown < total:
            return f"检索「{query}」共命中 {total} 个化合物，显示前 {shown} 个"
        return f"检索「{query}」共命中 {total} 个化合物"


class GetCompound:
    def __init__(self, repository: CompoundRepository) -> None:
        self._repository = repository

    async def execute(self, tenant_id: UUID, compound_id: object) -> GetCompoundOutput:
        if not isinstance(compound_id, str) or not compound_id.strip():
            raise InvalidCompoundQuery("化合物编号不能为空")
        try:
            parsed_id = UUID(compound_id.strip())
        except ValueError as exc:
            raise CompoundNotFound(str(compound_id)) from exc
        compound = await self._repository.get(tenant_id, parsed_id)
        if compound is None:
            raise CompoundNotFound(str(compound_id))
        summary = compound.name
        if compound.cas_number:
            summary = f"{compound.name}（CAS {compound.cas_number}）"
        return GetCompoundOutput(compound=compound.to_record(), summary=summary)


class ImportCompounds:
    def __init__(self, repository: CompoundRepository, reader: CompoundSourceReader) -> None:
        self._repository = repository
        self._reader = reader

    async def execute(
        self, tenant_id: UUID, source: object, format: object = None
    ) -> ImportCompoundsOutput:
        if not isinstance(source, str) or not source.strip():
            raise InvalidCompoundQuery("导入来源不能为空")
        if format is not None and not isinstance(format, str):
            raise InvalidCompoundQuery("导入格式必须是 csv 或 xlsx")
        rows = self._reader.read(source.strip(), format)
        now = datetime.now(UTC)
        compounds: list[Compound] = []
        skipped = 0
        for row in rows:
            try:
                compounds.append(self._to_compound(row, tenant_id, now))
            except InvalidCompoundRow:
                skipped += 1
        imported = await self._repository.upsert_many(tenant_id, compounds) if compounds else 0
        total = len(rows)
        return ImportCompoundsOutput(
            imported=imported,
            skipped=skipped,
            total=total,
            summary=f"共读取 {total} 行，导入 {imported} 个化合物，跳过 {skipped} 行",
        )

    @staticmethod
    def _to_compound(row: CompoundRow, tenant_id: UUID, now: datetime) -> Compound:
        return row.to_compound(tenant_id, now)
