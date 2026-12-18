from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from templates.application.template.model import ExperimentTemplate


class TemplateRepository(Protocol):
    async def list_templates(self, tenant_id: UUID) -> list[ExperimentTemplate]: ...

    async def get_active_template(
        self, tenant_id: UUID, name: str, version: int
    ) -> ExperimentTemplate | None: ...

    async def get_latest_active_template(
        self, tenant_id: UUID, name: str
    ) -> ExperimentTemplate | None: ...

    async def upsert_templates(
        self, tenant_id: UUID, templates: Sequence[ExperimentTemplate]
    ) -> int: ...

    async def ping(self) -> bool: ...


class RepositoryHandle:
    """Late-bound repository so the MCP server can be built before the DB pool opens."""

    def __init__(self, repository: TemplateRepository | None = None) -> None:
        self._repository = repository

    def set(self, repository: TemplateRepository) -> None:
        self._repository = repository

    def clear(self) -> None:
        self._repository = None

    @property
    def initialized(self) -> bool:
        return self._repository is not None

    @property
    def current(self) -> TemplateRepository:
        if self._repository is None:
            raise RuntimeError("template repository is not initialized")
        return self._repository

    async def list_templates(self, tenant_id: UUID) -> list[ExperimentTemplate]:
        return await self.current.list_templates(tenant_id)

    async def get_active_template(
        self, tenant_id: UUID, name: str, version: int
    ) -> ExperimentTemplate | None:
        return await self.current.get_active_template(tenant_id, name, version)

    async def get_latest_active_template(
        self, tenant_id: UUID, name: str
    ) -> ExperimentTemplate | None:
        return await self.current.get_latest_active_template(tenant_id, name)

    async def upsert_templates(
        self, tenant_id: UUID, templates: Sequence[ExperimentTemplate]
    ) -> int:
        return await self.current.upsert_templates(tenant_id, templates)

    async def ping(self) -> bool:
        return await self.current.ping()
