from __future__ import annotations

from application.identity.model import User
from application.session.model import Message, Session


def serialize_user(user: User) -> dict:
    return {
        "id": str(user.id),
        "tenant_id": str(user.tenant_id),
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
    }


def serialize_session(session: Session) -> dict:
    return {
        "id": str(session.id),
        "tenant_id": str(session.tenant_id),
        "user_id": str(session.user_id),
        "loop": session.loop,
        "title": session.title,
        "status": session.status,
        "depth": session.depth,
        "parent_session_id": str(session.parent_session_id) if session.parent_session_id else None,
        "created_at": session.created_at.isoformat(),
        "updated_at": session.updated_at.isoformat(),
        "last_message_at": session.last_message_at.isoformat() if session.last_message_at else None,
    }


def serialize_message(message: Message) -> dict:
    return {
        "id": str(message.id),
        "session_id": str(message.session_id),
        "seq": message.seq,
        "role": message.role,
        "content": message.content,
        "artifact_refs": message.artifact_refs or [],
        "skill_activations": message.skill_activations or [],
        "created_at": message.created_at.isoformat(),
    }
