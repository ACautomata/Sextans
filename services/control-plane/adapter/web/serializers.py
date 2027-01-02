from __future__ import annotations

from application.admin_identity.model import AdminAccount
from application.archive.model import RawArchiveAnomaly, RawArchiveRecord, RawArchiveStatus
from application.artifact.export import ArtifactExport
from application.artifact.model import Artifact
from application.audit.model import AuditEntry
from application.compaction.model import (
    DEFAULT_TAIL_FRACTION,
    DEFAULT_TRIGGER_FRACTION,
    CompactionSetting,
    ContextBudget,
)
from application.identity.model import Tenant, User
from application.ingestion.model import (
    ArchiveSkip,
    ArchiveSummary,
    CorpusSummary,
    DocumentSummary,
    RegisteredDocument,
)
from application.session.model import Message, Session


class ApiPayloadSerializer:
    """Converts domain models into the JSON payloads served by the API."""

    def user(self, user: User) -> dict:
        return {
            "id": str(user.id),
            "tenant_id": str(user.tenant_id),
            "username": user.username,
            "display_name": user.display_name,
            "role": user.role,
        }

    def admin(self, admin: AdminAccount) -> dict:
        return {
            "id": str(admin.id),
            "username": admin.username,
            "email": admin.email,
            "display_name": admin.display_name,
        }

    def admin_tenant(self, tenant: Tenant) -> dict:
        return {"id": str(tenant.id), "name": tenant.name, "slug": tenant.slug}

    def corpus_summary(self, corpus: CorpusSummary) -> dict:
        return {
            "corpus_id": str(corpus.corpus_id),
            "name": corpus.name,
            "source_type": corpus.source_type,
            "visibility": corpus.visibility,
            "allowed_roles": list(corpus.allowed_roles),
            "document_count": corpus.document_count,
        }

    def document_summary(self, document: DocumentSummary) -> dict:
        return {
            "document_id": str(document.document_id),
            "corpus_id": str(document.corpus_id),
            "title": document.title,
            "filename": document.filename,
            "archive_path": document.archive_path,
            "archive_filename": document.archive_filename,
            "status": document.status,
            "error": document.error,
            "version": document.version,
            "created_at": document.created_at.isoformat() if document.created_at else None,
            "updated_at": document.updated_at.isoformat() if document.updated_at else None,
        }

    def registered_document(self, document: RegisteredDocument) -> dict:
        return {
            "document_id": str(document.document_id),
            "title": document.title,
            "filename": document.filename,
            "status": document.status,
            "reason": document.reason,
            "version": document.version,
        }

    def archive_skip(self, skip: ArchiveSkip) -> dict:
        return {
            "path": skip.path,
            "filename": skip.filename,
            "reason": skip.reason,
        }

    def archive_summary(self, archive: ArchiveSummary) -> dict:
        return {"filename": archive.filename, "kind": archive.kind}

    def session(self, session: Session) -> dict:
        return {
            "id": str(session.id),
            "tenant_id": str(session.tenant_id),
            "user_id": str(session.user_id),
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
            "read_only": session.read_only,
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "last_message_at": (
                session.last_message_at.isoformat() if session.last_message_at else None
            ),
        }

    def raw_archive_record(self, record: RawArchiveRecord) -> dict:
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

    def raw_archive_status(self, status: RawArchiveStatus) -> dict:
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

    def raw_archive_anomaly(self, anomaly: RawArchiveAnomaly) -> dict:
        return {
            "kind": anomaly.kind,
            "object_key": anomaly.object_key,
            "record_id": str(anomaly.record_id) if anomaly.record_id else None,
            "detail": anomaly.detail,
        }

    def message(self, message: Message) -> dict:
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

    def artifact(self, artifact: Artifact) -> dict:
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

    def artifact_export(self, export: ArtifactExport) -> dict:
        return {
            "artifact_id": str(export.artifact_id),
            "format": export.format.value,
            "object_key": export.object_key,
            "filename": export.filename,
            "content_type": export.content_type,
            "size": export.size,
        }

    def lineage(self, sessions: list[Session]) -> list[dict]:
        nodes: dict[str, dict] = {
            str(session.id): {**self.session(session), "children": []}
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

    def compaction_settings(self, setting: CompactionSetting, budget: ContextBudget) -> dict:
        return {
            "trigger_fraction": setting.trigger_fraction,
            "tail_fraction": setting.tail_fraction,
            "default_trigger_fraction": DEFAULT_TRIGGER_FRACTION,
            "default_tail_fraction": DEFAULT_TAIL_FRACTION,
            "output_reserve_tokens": budget.output_reserve_tokens,
            "input_budget_tokens": budget.input_budget_tokens,
            "context_window_tokens": budget.context_window_tokens,
            "updated_at": setting.updated_at.isoformat() if setting.updated_at else None,
        }

    def audit_entry(self, entry: AuditEntry) -> dict:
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


ApiSerializer = ApiPayloadSerializer()
