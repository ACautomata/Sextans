from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class FormalSolveEvidence:
    confirmed_runs: tuple[Mapping[str, Any], ...] = ()
    in_flight_tool_call_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TeamTaskReviewEvidence:
    team_tasks: tuple[Mapping[str, Any], ...] = ()
    verified_report_ids: frozenset[str] = frozenset()


class FormalSolveRecordSource(Protocol):
    async def fetch_solve_records(self, tenant_id: str, session_id: str) -> FormalSolveEvidence: ...


class TeamTaskReviewSource(Protocol):
    async def fetch_team_task_evidence(
        self, tenant_id: str, session_id: str
    ) -> TeamTaskReviewEvidence: ...
