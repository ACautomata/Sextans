from __future__ import annotations

from memory.application.hot_note.model import ActorIdentity, TaskAccess
from memory.application.index.model import MemoryIndexForbidden


class MemoryAuthorization:
    """Authorizes the signed #118 actor and its main-assistant-assigned tools."""

    TOOL_CAPABILITIES = {
        "memory_index_create": "memory_index.write",
        "memory_index_revise": "memory_index.write",
        "memory_index_query": "memory_index.read",
        "memory_raw_record_read": "memory_index.read",
    }

    def has_grant(self, identity: ActorIdentity, task: TaskAccess, *, write: bool) -> bool:
        if identity.role not in ("member", "admin") or identity.tenant_id != task.tenant_id:
            return False
        if identity.is_main_actor:
            return identity.role == "admin" or identity.user_id == task.owner_id
        if identity.actor_kind != "teammate" or identity.teammate_id is None:
            return False
        if identity.actor_id != f"teammate:{identity.teammate_id}":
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

    def read_scope(self, identity: ActorIdentity, task: TaskAccess) -> ActorIdentity:
        self.require(identity, task, write=False)
        # The signed #118 actor is retained; a grant never impersonates the main assistant.
        return identity
