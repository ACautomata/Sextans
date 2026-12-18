from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from application.artifact.model import (
    Artifact,
    ArtifactNotFound,
    ExportNotFound,
    InvalidArtifactInput,
    UnsupportedArtifactType,
)
from application.artifact.repository import ArtifactRepository
from application.artifact.storage import ArtifactObjectStore
from application.audit.model import AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import User
from application.session.model import SessionForbidden
from application.session.repository import SessionRepository
from application.session.use_case import GetSession

EXPERIMENT_PLAN_TYPE = "experiment_plan"


class ExportFormat(StrEnum):
    """Supported experiment plan export formats."""

    DOCX = "docx"
    PDF = "pdf"

    @classmethod
    def parse(cls, value: Any) -> ExportFormat:
        if not isinstance(value, str):
            raise InvalidArtifactInput("export format is required")
        try:
            return cls(value.strip().lower())
        except ValueError as exc:
            raise InvalidArtifactInput(f"unsupported export format: {value}") from exc

    @property
    def content_type(self) -> str:
        if self is ExportFormat.DOCX:
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        return "application/pdf"

    @staticmethod
    def object_key(
        tenant_id: UUID, session_id: UUID, artifact_id: UUID, fmt: ExportFormat
    ) -> str:
        return (
            f"artifacts/{tenant_id}/{session_id}/{artifact_id}/experiment_plan.{fmt.value}"
        )

    @staticmethod
    def filename(artifact_id: UUID, fmt: ExportFormat) -> str:
        return f"experiment-plan-{artifact_id}.{fmt.value}"


@dataclass(frozen=True)
class PlanSection:
    title: str
    content: str


@dataclass(frozen=True)
class PlanStep:
    order: int
    title: str
    description: str
    duration_min: int | None = None


@dataclass(frozen=True)
class PlanMaterial:
    name: str
    role: str = ""
    ratio: float | None = None
    amount: float | None = None
    unit: str = "g"
    note: str = ""


@dataclass(frozen=True)
class ExperimentPlanDocument:
    """Format-independent view of an experiment_plan artifact used by exporters."""

    title: str
    summary: str
    template_name: str
    template_version: int | None
    objective: str
    sections: tuple[PlanSection, ...]
    steps: tuple[PlanStep, ...]
    materials: tuple[PlanMaterial, ...]
    evidence_refs: tuple[str, ...]
    created_at: datetime

    @classmethod
    def from_artifact(cls, artifact: Artifact) -> ExperimentPlanDocument:
        payload = artifact.payload if isinstance(artifact.payload, dict) else {}
        return cls(
            title=artifact.title,
            summary=artifact.summary,
            template_name=cls._text(payload.get("template_name")),
            template_version=cls._int(payload.get("template_version")),
            objective=cls._text(payload.get("objective")),
            sections=tuple(cls._sections(payload.get("sections"))),
            steps=tuple(cls._steps(payload.get("steps"))),
            materials=tuple(cls._materials(payload.get("bill_of_materials"))),
            evidence_refs=tuple(cls._texts(payload.get("evidence_refs"))),
            created_at=artifact.created_at,
        )

    @staticmethod
    def _text(value: Any) -> str:
        return value if isinstance(value, str) else ""

    @staticmethod
    def _int(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    @staticmethod
    def _number(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value)

    @staticmethod
    def _records(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict)]

    @classmethod
    def _sections(cls, value: Any) -> list[PlanSection]:
        return [
            PlanSection(
                title=cls._text(item.get("title")),
                content=cls._text(item.get("content")),
            )
            for item in cls._records(value)
        ]

    @classmethod
    def _steps(cls, value: Any) -> list[PlanStep]:
        steps: list[PlanStep] = []
        for index, item in enumerate(cls._records(value), start=1):
            order = cls._int(item.get("order")) or index
            steps.append(
                PlanStep(
                    order=order,
                    title=cls._text(item.get("title")),
                    description=cls._text(item.get("description")),
                    duration_min=cls._int(item.get("duration_min")),
                )
            )
        return steps

    @classmethod
    def _materials(cls, value: Any) -> list[PlanMaterial]:
        return [
            PlanMaterial(
                name=cls._text(item.get("name")),
                role=cls._text(item.get("role")),
                ratio=cls._number(item.get("ratio")),
                amount=cls._number(item.get("amount")),
                unit=cls._text(item.get("unit")) or "g",
                note=cls._text(item.get("note")),
            )
            for item in cls._records(value)
        ]

    @classmethod
    def _texts(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(item) for item in value if str(item).strip()]


class PlanDocumentRenderer(Protocol):
    def render(self, document: ExperimentPlanDocument) -> bytes: ...


class PlanRendererRegistry:
    """Maps export formats to their document renderers."""

    def __init__(self, renderers: dict[ExportFormat, PlanDocumentRenderer]) -> None:
        self._renderers = dict(renderers)

    def renderer_for(self, fmt: ExportFormat) -> PlanDocumentRenderer:
        renderer = self._renderers.get(fmt)
        if renderer is None:
            raise InvalidArtifactInput(f"unsupported export format: {fmt.value}")
        return renderer


@dataclass(frozen=True)
class ArtifactExport:
    artifact_id: UUID
    format: ExportFormat
    object_key: str
    filename: str
    content_type: str
    size: int


class ExportArtifact:
    """Render an experiment_plan artifact to Word/PDF, store it in object storage and record it."""

    def __init__(
        self,
        sessions: SessionRepository,
        artifacts: ArtifactRepository,
        store: ArtifactObjectStore,
        renderers: PlanRendererRegistry,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._artifacts = artifacts
        self._store = store
        self._renderers = renderers
        self._audit = audit

    def execute(
        self, user: User, session_id: UUID, artifact_id: UUID, fmt: Any
    ) -> tuple[Artifact, ArtifactExport]:
        export_format = ExportFormat.parse(fmt)
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        if not user.can_write_session(session.user_id, session.tenant_id):
            if self._audit is not None:
                self._audit.record(
                    tenant_id=user.tenant_id,
                    actor_id=user.id,
                    action=AuditAction.PERMISSION_DENIED,
                    outcome=AuditOutcome.DENIED,
                    resource_type="artifact",
                    resource_id=artifact_id,
                    detail={"reason": "read_only_role", "role": user.role},
                )
            raise SessionForbidden(str(session_id))
        artifact = self._artifacts.get(session.tenant_id, session.id, artifact_id)
        if artifact is None:
            raise ArtifactNotFound(str(artifact_id))
        if artifact.artifact_type != EXPERIMENT_PLAN_TYPE:
            raise UnsupportedArtifactType(
                f"artifact type {artifact.artifact_type} cannot be exported"
            )
        document = ExperimentPlanDocument.from_artifact(artifact)
        data = self._renderers.renderer_for(export_format).render(document)
        object_key = ExportFormat.object_key(
            session.tenant_id, session.id, artifact.id, export_format
        )
        self._store.put(object_key, data, export_format.content_type)
        updated = self._artifacts.update(
            artifact.with_export(object_key, datetime.now(UTC))
        )
        export = ArtifactExport(
            artifact_id=artifact.id,
            format=export_format,
            object_key=object_key,
            filename=ExportFormat.filename(artifact.id, export_format),
            content_type=export_format.content_type,
            size=len(data),
        )
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.ARTIFACT_EXPORTED,
                resource_type="artifact",
                resource_id=artifact.id,
                detail={
                    "session_id": str(session.id),
                    "format": export_format.value,
                    "object_key": object_key,
                    "size": len(data),
                },
            )
        return updated, export


class DownloadArtifactExport:
    """Fetch a previously exported experiment plan file from object storage."""

    def __init__(
        self,
        sessions: SessionRepository,
        artifacts: ArtifactRepository,
        store: ArtifactObjectStore,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._artifacts = artifacts
        self._store = store
        self._audit = audit

    def execute(
        self, user: User, session_id: UUID, artifact_id: UUID, fmt: Any
    ) -> tuple[ArtifactExport, bytes]:
        export_format = ExportFormat.parse(fmt)
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        artifact = self._artifacts.get(session.tenant_id, session.id, artifact_id)
        if artifact is None:
            raise ArtifactNotFound(str(artifact_id))
        if artifact.artifact_type != EXPERIMENT_PLAN_TYPE:
            raise UnsupportedArtifactType(
                f"artifact type {artifact.artifact_type} cannot be exported"
            )
        object_key = ExportFormat.object_key(
            session.tenant_id, session.id, artifact.id, export_format
        )
        if not self._store.exists(object_key):
            raise ExportNotFound(f"{artifact_id}:{export_format.value}")
        data = self._store.get(object_key)
        export = ArtifactExport(
            artifact_id=artifact.id,
            format=export_format,
            object_key=object_key,
            filename=ExportFormat.filename(artifact.id, export_format),
            content_type=export_format.content_type,
            size=len(data),
        )
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.ARTIFACT_DOWNLOADED,
                resource_type="artifact",
                resource_id=artifact.id,
                detail={
                    "session_id": str(session.id),
                    "format": export_format.value,
                    "object_key": object_key,
                    "size": len(data),
                },
            )
        return export, data
