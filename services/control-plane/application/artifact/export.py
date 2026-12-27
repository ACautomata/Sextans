from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from pydantic import ValidationError
from sextans.contracts import ArtifactPayloadRules as SharedArtifactPayloadRules
from sextans.contracts import (
    ArtifactPayloadViolation,
    BillOfMaterialsItem,
    ExperimentPlanPayload,
    ExperimentPlanSection,
    ExperimentStep,
)

from application.artifact.model import (
    Artifact,
    ArtifactNotFound,
    ArtifactPayloadRules,
    ExportNotFound,
    InvalidArtifactInput,
    UnsupportedArtifactType,
)
from application.artifact.repository import ArtifactRepository
from application.artifact.storage import ArtifactObjectStore
from application.audit.model import AuditAction
from application.audit.repository import AuditSink
from application.identity.model import User
from application.session.access import SessionAccessGuard
from application.session.repository import SessionRepository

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
class ExperimentPlanDocument:
    """Format-independent view of an experiment_plan artifact used by exporters."""

    title: str
    summary: str
    template_name: str
    template_version: int | None
    objective: str
    sections: tuple[ExperimentPlanSection, ...]
    steps: tuple[ExperimentStep, ...]
    materials: tuple[BillOfMaterialsItem, ...]
    evidence_refs: tuple[str, ...]
    created_at: datetime

    def __post_init__(self) -> None:
        for name in ("sections", "steps", "materials", "evidence_refs"):
            value = getattr(self, name)
            if not isinstance(value, tuple):
                object.__setattr__(self, name, tuple(value))

    @classmethod
    def from_artifact(cls, artifact: Artifact) -> ExperimentPlanDocument:
        raw = artifact.payload if isinstance(artifact.payload, dict) else {}
        ArtifactPayloadRules().validate(EXPERIMENT_PLAN_TYPE, raw)
        try:
            payload = ExperimentPlanPayload.model_validate(
                cls._normalized_payload(artifact, raw)
            )
        except ValidationError as exc:
            raise cls._validation_error("experiment plan payload", exc, "") from exc
        version = cls._int(raw.get("template_version"))
        return cls(
            title=artifact.title,
            summary=artifact.summary,
            template_name=payload.template_name,
            template_version=version if version is not None and version >= 1 else None,
            objective=payload.objective,
            sections=tuple(payload.sections),
            steps=tuple(payload.steps),
            materials=tuple(payload.bill_of_materials),
            evidence_refs=tuple(payload.evidence_refs),
            created_at=artifact.created_at,
        )

    @classmethod
    def _normalized_payload(
        cls, artifact: Artifact, raw: dict[str, Any]
    ) -> dict[str, Any]:
        version = cls._int(raw.get("template_version"))
        params = raw.get("params")
        return {
            "template_id": cls._text(raw.get("template_id")),
            "template_name": cls._text(raw.get("template_name")),
            "template_version": version if version is not None and version >= 1 else 1,
            "title": artifact.title,
            "objective": cls._text(raw.get("objective")),
            "sections": cls._sections(raw.get("sections")),
            "steps": cls._steps(raw.get("steps")),
            "bill_of_materials": cls._materials(raw.get("bill_of_materials")),
            "params": params if isinstance(params, dict) else {},
            "evidence_refs": cls._texts(raw.get("evidence_refs")),
        }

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

    @classmethod
    def _sections(cls, value: Any) -> list[dict[str, Any]]:
        sections: list[dict[str, Any]] = []
        for item in SharedArtifactPayloadRules.object_items(value):
            try:
                section = ExperimentPlanSection.model_validate(
                    {
                        "title": cls._text(item.get("title")),
                        "content": cls._text(item.get("content")),
                    }
                )
            except ValidationError:
                continue
            sections.append(section.model_dump())
        return sections

    @classmethod
    def _steps(cls, value: Any) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        records = ArtifactPayloadRules.records_of(value, "steps")
        for index, item in enumerate(records):
            order = item.get("order")
            try:
                step = ExperimentStep.model_validate(
                    {
                        "order": (index + 1) if order is None else order,
                        "title": item.get("title"),
                        "description": item.get("description"),
                        "duration_min": item.get("duration_min"),
                    }
                )
            except ValidationError as exc:
                raise cls._validation_error(
                    f"experiment step {index + 1}", exc, f"steps[{index}]"
                ) from exc
            steps.append(step.model_dump())
        return steps

    @classmethod
    def _materials(cls, value: Any) -> list[dict[str, Any]]:
        materials: list[dict[str, Any]] = []
        for index, item in enumerate(
            ArtifactPayloadRules.records_of(value, "bill_of_materials")
        ):
            try:
                material = BillOfMaterialsItem.model_validate(
                    {
                        "name": item.get("name"),
                        "role": cls._text(item.get("role")),
                        "ratio": cls._number(item.get("ratio")),
                        "amount": cls._number(item.get("amount")),
                        "unit": cls._text(item.get("unit")) or "g",
                        "note": cls._text(item.get("note")),
                    }
                )
            except ValidationError as exc:
                raise cls._validation_error(
                    f"bill_of_materials item {index + 1}",
                    exc,
                    f"bill_of_materials[{index}]",
                ) from exc
            materials.append(material.model_dump())
        return materials

    @classmethod
    def _validation_error(
        cls, label: str, exc: ValidationError, path_prefix: str
    ) -> InvalidArtifactInput:
        first = exc.errors()[0]
        message = str(first.get("msg") or "invalid value")
        path = cls._location_path(tuple(first.get("loc") or ()), path_prefix)
        return InvalidArtifactInput(
            f"invalid {label}: {message}",
            (
                ArtifactPayloadViolation(
                    artifact_type=EXPERIMENT_PLAN_TYPE,
                    path=path,
                    rule=str(first.get("type") or "invalid"),
                    message=message,
                ),
            ),
        )

    @staticmethod
    def _location_path(location: tuple[object, ...], path_prefix: str) -> str:
        segments: list[str] = []
        for part in location:
            if isinstance(part, int):
                if segments:
                    segments[-1] = f"{segments[-1]}[{part}]"
                else:
                    segments.append(f"[{part}]")
            else:
                segments.append(str(part))
        suffix = ".".join(segments)
        if path_prefix and suffix:
            return f"{path_prefix}.{suffix}"
        return path_prefix or suffix or "payload"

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
        self._access = SessionAccessGuard(sessions, audit)

    def execute(
        self, user: User, session_id: UUID, artifact_id: UUID, fmt: Any
    ) -> tuple[Artifact, ArtifactExport]:
        export_format = ExportFormat.parse(fmt)
        session = self._access.load(user, session_id)
        self._access.require_write(
            user, session, resource_type="artifact", resource_id=artifact_id
        )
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
        self._access = SessionAccessGuard(sessions, audit)

    def execute(
        self, user: User, session_id: UUID, artifact_id: UUID, fmt: Any
    ) -> tuple[ArtifactExport, bytes]:
        export_format = ExportFormat.parse(fmt)
        session = self._access.load(user, session_id)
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
