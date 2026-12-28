from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from planning.application.reporting.model import (
    ReportPublicationRecord,
    ReportSubmissionRecord,
    RunLogRecord,
    SearchCriteria,
    SearchPage,
)


class RunLogRepository(Protocol):
    async def find_by_tool_call_ids(
        self, tenant_id: str, tool_call_ids: Sequence[str]
    ) -> list[RunLogRecord]: ...


class ReportTransaction(Protocol):
    async def find_submission_by_operation(
        self, tenant_id: str, operation_id: str | None
    ) -> ReportSubmissionRecord | None: ...

    async def find_publication_by_submission(
        self, submission_id: str
    ) -> ReportPublicationRecord | None: ...

    async def insert_submission(self, submission: ReportSubmissionRecord) -> None: ...

    async def insert_publication(self, publication: ReportPublicationRecord) -> None: ...


class ReportRepository(Protocol):
    def transaction(
        self, tenant_id: str, lock_key: str
    ) -> AbstractAsyncContextManager[ReportTransaction]: ...

    async def find_publication_by_validation(
        self, tenant_id: str, validation_id: str
    ) -> ReportPublicationRecord | None: ...

    async def search_publications(self, tenant_id: str, criteria: SearchCriteria) -> SearchPage: ...
