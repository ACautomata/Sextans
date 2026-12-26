from __future__ import annotations

from application.archive.model import RawArchiveAnomaly, RawArchiveRecord, RawArchiveStatus
from application.artifact.export import ArtifactExport
from application.artifact.model import Artifact
from application.audit.model import AuditEntry
from application.handoff.model import HandoffDocument
from application.identity.model import User
from application.session.model import Message, Session


class ApiSerializer:
    """Converts domain models into the JSON payloads served by the API."""

    @staticmethod
    def user(user: User) -> dict:
        return {
            "id": str(user.id),
            "tenant_id": str(user.tenant_id),
            "username": user.username,
            "display_name": user.display_name,
            "role": user.role,
        }

    @staticmethod
    def session(session: Session) -> dict:
        return {
            "id": str(session.id),
            "tenant_id": str(session.tenant_id),
            "user_id": str(session.user_id),
            "stage": session.stage,
            "kind": session.kind,
            "history_completeness": session.history_completeness,
            "title": session.title,
            "status": session.status,
            "review_mode": session.review_mode,
            "run_state": session.run_state,
            "active_run_id": session.active_run_id,
            "waiting_for": session.waiting_for or [],
            "last_event_id": session.last_event_id,
            "depth": session.depth,
            "parent_session_id": (
                str(session.parent_session_id) if session.parent_session_id else None
            ),
            "handoff_id": str(session.handoff_id) if session.handoff_id else None,
            "read_only": session.read_only,
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "last_message_at": (
                session.last_message_at.isoformat() if session.last_message_at else None
            ),
        }

    @staticmethod
    def raw_archive_record(record: RawArchiveRecord) -> dict:
        return {
            "id": str(record.id),
            "tenant_id": str(record.tenant_id),
            "session_id": str(record.session_id),
            "user_id": str(record.user_id),
            "run_id": record.run_id,
            "sequence": record.sequence,
            "actor_kind": record.actor_kind,
            "actor_id": record.actor_id,
            "role": record.role,
            "kind": record.kind,
            "payload": record.payload,
            "payload_text": record.payload_text,
            "sha256": record.sha256,
            "source": record.source,
            "integrity": record.integrity,
            "integrity_verified": record.integrity_verified,
            "history_completeness": record.history_completeness,
            "correlation_id": record.correlation_id,
            "causation_id": record.causation_id,
            "references": [str(ref) for ref in record.references],
            "created_at": record.created_at.isoformat(),
        }

    @staticmethod
    def raw_archive_status(status: RawArchiveStatus) -> dict:
        return {
            "record_count": status.record_count,
            "archive": status.archive,
            "prompt_trimmed": status.prompt_trimmed,
            "raw_missing": status.raw_missing,
            "last_sequence": status.last_sequence,
            "anomaly_count": status.anomaly_count,
            "pending_count": status.pending_count,
            "limited_count": status.limited_count,
            "object_incomplete": status.object_incomplete,
            "historical_limited": status.historical_limited,
        }

    @staticmethod
    def raw_archive_anomaly(anomaly: RawArchiveAnomaly) -> dict:
        return {
            "kind": anomaly.kind,
            "object_key": anomaly.object_key,
            "record_id": str(anomaly.record_id) if anomaly.record_id else None,
            "detail": anomaly.detail,
        }

    @staticmethod
    def message(message: Message) -> dict:
        return {
            "id": str(message.id),
            "session_id": str(message.session_id),
            "seq": message.seq,
            "role": message.role,
            "content": message.content,
            "artifact_refs": message.artifact_refs or [],
            "skill_activations": message.skill_activations or [],
            "status": message.status,
            "event_id": message.event_id,
            "created_at": message.created_at.isoformat(),
        }

    @staticmethod
    def artifact(artifact: Artifact) -> dict:
        return {
            "id": str(artifact.id),
            "tenant_id": str(artifact.tenant_id),
            "session_id": str(artifact.session_id),
            "artifact_type": artifact.artifact_type,
            "title": artifact.title,
            "summary": artifact.summary,
            "payload": artifact.payload,
            "object_key": artifact.object_key,
            "status": artifact.status,
            "validation_state": artifact.validation_state,
            "validation_report": artifact.validation_report,
            "created_at": artifact.created_at.isoformat(),
            "updated_at": artifact.updated_at.isoformat() if artifact.updated_at else None,
            "refs": artifact.refs or [],
            "revision": artifact.revision,
            "supersedes_artifact_id": (
                str(artifact.supersedes_artifact_id) if artifact.supersedes_artifact_id else None
            ),
        }

    @staticmethod
    def artifact_export(export: ArtifactExport) -> dict:
        return {
            "artifact_id": str(export.artifact_id),
            "format": export.format.value,
            "object_key": export.object_key,
            "filename": export.filename,
            "content_type": export.content_type,
            "size": export.size,
        }

    @staticmethod
    def handoff(document: HandoffDocument) -> dict:
        return {
            "id": str(document.id),
            "handoff_id": str(document.id),
            "schema_version": document.schema_version,
            "tenant_id": str(document.tenant_id),
            "from_session_id": str(document.from_session_id),
            "to_session_id": (str(document.to_session_id) if document.to_session_id else None),
            "from_stage": document.from_stage,
            "to_stage": document.to_stage,
            "instruction": document.instruction,
            "prompt": document.prompt,
            "payload": document.payload,
            "artifact_refs": document.artifact_refs,
            "suggested_skills": document.suggested_skills,
            "redaction_notes": document.redaction_notes,
            "status": document.status,
            "created_by": str(document.created_by) if document.created_by else None,
            "created_at": document.created_at.isoformat(),
            "confirmed_at": (document.confirmed_at.isoformat() if document.confirmed_at else None),
            "idempotency_key": document.idempotency_key,
        }

    @staticmethod
    def lineage(sessions: list[Session]) -> list[dict]:
        nodes: dict[str, dict] = {
            str(session.id): {**ApiSerializer.session(session), "children": []}
            for session in sessions
        }
        roots: list[dict] = []
        for session in sessions:
            node = nodes[str(session.id)]
            parent = (
                nodes.get(str(session.parent_session_id)) if session.parent_session_id else None
            )
            if parent is not None:
                parent["children"].append(node)
            else:
                roots.append(node)
        return roots

    @staticmethod
    def audit_entry(entry: AuditEntry) -> dict:
        return {
            "id": str(entry.id),
            "tenant_id": str(entry.tenant_id),
            "actor_id": str(entry.actor_id) if entry.actor_id else None,
            "action": entry.action,
            "resource_type": entry.resource_type,
            "resource_id": str(entry.resource_id) if entry.resource_id else None,
            "outcome": entry.outcome,
            "request_id": entry.request_id,
            "ip": entry.ip,
            "user_agent": entry.user_agent,
            "detail": entry.detail,
            "created_at": entry.created_at.isoformat(),
        }
