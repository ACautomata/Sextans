from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sextans.contracts import ActorKind

from application.archive.exceptions import RawArchiveActorForbidden
from application.archive.model import RawArchiveRecord
from application.identity.model import User
from application.session.model import Session


@dataclass(frozen=True)
class RuntimeActor:
    """Signed runtime actor identity attached to an internal raw-archive request."""

    kind: str
    id: str
    teammate_id: UUID | None = None


class RawArchiveAccessPolicy:
    """Authorizes internal raw reads by real task access plus runtime actor scope.

    Main assistants act for the authenticated user and may read their task's
    teammate facts; a teammate may only read its own actor's facts. Task/user
    ownership and tenant checks are always bound to the authoritative session.
    """

    def authorize(
        self,
        actor: RuntimeActor,
        user: User,
        session: Session,
        record: RawArchiveRecord,
    ) -> None:
        if user.role not in ("admin", "member"):
            raise RawArchiveActorForbidden("role cannot read runtime memory")
        if record.tenant_id != session.tenant_id or record.session_id != session.id:
            raise RawArchiveActorForbidden("record is outside the research task")
        if record.user_id != session.user_id:
            raise RawArchiveActorForbidden("record is outside the task user scope")
        if ActorKind.is_main_assistant(actor.kind):
            if actor.id != "main":
                raise RawArchiveActorForbidden("main assistant actor id is invalid")
            if not ActorKind.is_runtime_actor(record.actor_kind) or not record.actor_id:
                raise RawArchiveActorForbidden("record actor is not an authorized runtime actor")
            return
        if ActorKind.is_teammate(actor.kind):
            expected_id = (
                ActorKind.teammate_actor_id(actor.teammate_id)
                if actor.teammate_id is not None
                else None
            )
            if actor.teammate_id is None or actor.id != expected_id:
                raise RawArchiveActorForbidden("teammate actor id is invalid")
            if user.id != session.user_id:
                raise RawArchiveActorForbidden("teammate is outside the task user scope")
            if not ActorKind.is_teammate(record.actor_kind) or record.actor_id != actor.id:
                raise RawArchiveActorForbidden("raw record is outside the teammate actor scope")
            return
        raise RawArchiveActorForbidden("unknown runtime actor kind")
