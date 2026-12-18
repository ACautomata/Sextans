from __future__ import annotations

from application.artifact.model import Artifact
from application.audit.model import AuditEntry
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
            "title": session.title,
            "status": session.status,
            "review_mode": session.review_mode,
            "run_state": session.run_state,
            "active_run_id": session.active_run_id,
            "last_event_id": session.last_event_id,
            "depth": session.depth,
            "parent_session_id": (
                str(session.parent_session_id) if session.parent_session_id else None
            ),
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "last_message_at": (
                session.last_message_at.isoformat() if session.last_message_at else None
            ),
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
            "created_at": artifact.created_at.isoformat(),
            "updated_at": artifact.updated_at.isoformat() if artifact.updated_at else None,
        }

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
