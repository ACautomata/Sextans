from __future__ import annotations

from uuid import UUID

from application.artifact.model import Artifact
from django.db import IntegrityError

from adapter.db.session.models import Artifact as ArtifactRow


class DjangoArtifactRepository:
    @staticmethod
    def _from_row(row: ArtifactRow) -> Artifact:
        return Artifact(
            id=row.id,
            tenant_id=row.tenant_id,
            session_id=row.session_id,
            artifact_type=row.artifact_type,
            title=row.title,
            summary=row.summary,
            payload=row.payload or {},
            object_key=row.object_key,
            status=row.status,
            created_at=row.created_at,
            updated_at=row.updated_at,
            refs=row.refs or [],
            revision=row.revision,
            supersedes_artifact_id=row.supersedes_artifact_id,
            validation_state=row.validation_state,
            validation_report=row.validation_report,
        )

    def add(self, artifact: Artifact) -> Artifact:
        try:
            row, _created = ArtifactRow.objects.using("session").get_or_create(
                id=artifact.id,
                defaults={
                    "tenant_id": artifact.tenant_id,
                    "session_id": artifact.session_id,
                    "artifact_type": artifact.artifact_type,
                    "title": artifact.title,
                    "summary": artifact.summary,
                    "payload": artifact.payload,
                    "object_key": artifact.object_key,
                    "status": artifact.status,
                    "created_at": artifact.created_at,
                    "updated_at": artifact.updated_at,
                    "refs": artifact.refs or [],
                    "revision": artifact.revision,
                    "supersedes_artifact_id": artifact.supersedes_artifact_id,
                    "validation_state": artifact.validation_state,
                    "validation_report": artifact.validation_report,
                },
            )
        except IntegrityError:
            row = ArtifactRow.objects.using("session").get(id=artifact.id)
        return self._from_row(row)

    def get(self, tenant_id: UUID, session_id: UUID, artifact_id: UUID) -> Artifact | None:
        row = (
            ArtifactRow.objects.using("session")
            .filter(tenant_id=tenant_id, session_id=session_id, id=artifact_id)
            .first()
        )
        return self._from_row(row) if row else None

    def list_for_session(self, tenant_id: UUID, session_id: UUID) -> list[Artifact]:
        rows = (
            ArtifactRow.objects.using("session")
            .filter(tenant_id=tenant_id, session_id=session_id)
            .order_by("created_at", "id")
        )
        return [self._from_row(row) for row in rows]

    def update(self, artifact: Artifact) -> Artifact:
        ArtifactRow.objects.using("session").filter(
            tenant_id=artifact.tenant_id, id=artifact.id
        ).update(
            title=artifact.title,
            status=artifact.status,
            payload=artifact.payload,
            object_key=artifact.object_key,
            updated_at=artifact.updated_at,
            validation_state=artifact.validation_state,
            validation_report=artifact.validation_report,
        )
        row = ArtifactRow.objects.using("session").get(id=artifact.id)
        return self._from_row(row)

    def add_revision(self, artifact: Artifact) -> Artifact:
        return self.add(artifact)
