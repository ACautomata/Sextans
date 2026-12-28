from __future__ import annotations

from uuid import UUID

from sextans.contracts import ActorKind

from memory.application.hotnote.model import ActorIdentity, TaskAccess
from memory.application.index.model import (
    MemoryIndexConflict,
    MemoryIndexForbidden,
    RawRecordReference,
)


class MemoryAuthorization:
    """Authorizes the signed #118 actor and its main-assistant-assigned tools.

    Task-level access comes from the authoritative identity/control-plane rows;
    this policy adds actor scope: a main assistant acts for the authorized real
    user and may reference that user's teammate records in the same task, while
    a teammate remains restricted to its own assigned tools, task and actor.
    """

    TOOL_CAPABILITIES = {
        "memory_index_create": "memory_index.write",
        "memory_index_revise": "memory_index.write",
        "memory_index_query": "memory_index.read",
        "memory_raw_record_read": "memory_index.read",
        "memory_archive_search": "memory_index.read",
        "memory_archive_read": "memory_index.read",
        "memory_archive_window": "memory_index.read",
        "memory_archive_query": "memory_index.read",
    }

    def has_grant(self, identity: ActorIdentity, task: TaskAccess, *, write: bool) -> bool:
        if identity.role not in ("member", "admin") or identity.tenant_id != task.tenant_id:
            return False
        if identity.is_main_actor:
            return identity.role == "admin" or identity.user_id == task.owner_id
        if not identity.is_teammate or identity.teammate_id is None:
            return False
        if identity.actor_id != ActorKind.teammate_actor_id(identity.teammate_id):
            return False
        if identity.user_id != task.owner_id or identity.allowed_tools is None:
            return False
        required = "memory_index.write" if write else "memory_index.read"
        return any(
            tool in identity.allowed_tools and capability == required
            for tool, capability in self.TOOL_CAPABILITIES.items()
        )

    def require(self, identity: ActorIdentity, task: TaskAccess, *, write: bool) -> None:
        if not self.has_grant(identity, task, write=write):
            raise MemoryIndexForbidden("no assigned memory capability for this actor and role")
        if write and identity.user_id != task.owner_id:
            raise MemoryIndexForbidden("index writes must remain in the user's own task")

    def read_scope(self, identity: ActorIdentity, task: TaskAccess) -> ActorIdentity:
        self.require(identity, task, write=False)
        # The signed #118 actor is retained; a grant never impersonates the main assistant.
        return identity

    def authorize_reference(
        self,
        identity: ActorIdentity,
        reference: RawRecordReference,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        write: bool,
    ) -> None:
        if identity.role not in ("member", "admin"):
            raise MemoryIndexForbidden("only interactive member or admin actors may use memory")
        if identity.tenant_id != tenant_id or identity.session_id != session_id:
            raise MemoryIndexForbidden("record is outside the authenticated task")
        if write and identity.user_id != owner_id:
            raise MemoryIndexForbidden("index writes must remain in the user's own task")
        if (
            reference.tenant_id != tenant_id
            or reference.session_id != session_id
            or reference.user_id != owner_id
        ):
            raise MemoryIndexForbidden("record is outside the task's user scope")
        if not reference.complete:
            raise MemoryIndexConflict("raw record is not complete")
        if reference.kind.startswith("tool_call") and not reference.kind.endswith(".completed"):
            raise MemoryIndexConflict("tool call must be completed")
        if identity.is_main_actor:
            if not ActorKind.is_runtime_actor(reference.actor_kind) or not reference.actor_id:
                raise MemoryIndexForbidden("record actor is not an authorized runtime actor")
            return
        if identity.is_teammate:
            if (
                identity.teammate_id is None
                or identity.actor_id != ActorKind.teammate_actor_id(identity.teammate_id)
                or identity.user_id != owner_id
            ):
                raise MemoryIndexForbidden("teammate identity is not bound to this task user")
            if (
                not ActorKind.is_teammate(reference.actor_kind)
                or reference.actor_id != identity.actor_id
            ):
                raise MemoryIndexForbidden("record is outside the teammate's actor scope")
            return
        raise MemoryIndexForbidden("record actor is outside the authorized actor scope")

    def authorize_index_read(self, identity: ActorIdentity, task: TaskAccess, index) -> None:
        self.require(identity, task, write=False)
        if identity.is_main_actor:
            return
        if not identity.is_teammate or identity.teammate_id is None:
            raise MemoryIndexForbidden("index reader is not an authorized runtime actor")
        if (
            identity.actor_id != ActorKind.teammate_actor_id(identity.teammate_id)
            or identity.user_id != task.owner_id
            or index.actor_id != identity.actor_id
        ):
            raise MemoryIndexForbidden("raw reference is not in this actor's index")
