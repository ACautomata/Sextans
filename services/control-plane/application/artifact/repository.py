from __future__ import annotations

from typing import Protocol
from uuid import UUID

from application.artifact.model import Artifact


class ArtifactRepository(Protocol):
    def add(self, artifact: Artifact) -> Artifact: ...

    def get(self, tenant_id: UUID, session_id: UUID, artifact_id: UUID) -> Artifact | None: ...

    def list_for_session(self, tenant_id: UUID, session_id: UUID) -> list[Artifact]: ...

    def update(self, artifact: Artifact) -> Artifact: ...

    def add_revision(self, artifact: Artifact) -> Artifact: ...
