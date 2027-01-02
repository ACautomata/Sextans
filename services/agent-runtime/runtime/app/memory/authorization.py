from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sextans.contracts import ActorKind

from runtime.app.memory.card import MemoryCard
from runtime.app.memory.errors import (
    MemoryForbidden,
    MemoryInvalidInput,
    MemoryInvalidReference,
    MemoryNotFound,
)
from runtime.app.memory.records import ActorRecordFilter, ArchiveRecord, ArchiveRecordReference
from runtime.app.tools import ToolContext

MEMORY_TOOL_CAPABILITIES: dict[str, str] = {
    "memory_search": "read",
    "memory_read": "read",
    "memory_query": "read",
    "memory_write": "write",
    "memory_forget": "write",
}


@dataclass(frozen=True)
class MemoryActor:
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    role: str | None
    actor_kind: str
    actor_id: str
    allowed_tools: frozenset[str] | None
    teammate_id: UUID | None

    @classmethod
    def from_tool_context(cls, context: ToolContext) -> MemoryActor:
        tenant_id = cls._parse_uuid(context.tenant_id, "tenant_id")
        user_id = cls._parse_uuid(context.user_id, "user_id")
        session_id = cls._parse_uuid(context.session_id, "session_id")
        teammate_id = cls._parse_teammate_id(context)
        return cls(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            role=context.role,
            actor_kind=context.actor_kind,
            actor_id=context.actor_id,
            allowed_tools=(
                frozenset(context.allowed_tools)
                if context.allowed_tools is not None
                else None
            ),
            teammate_id=teammate_id,
        )

    @staticmethod
    def _parse_uuid(value: str, name: str) -> UUID:
        try:
            return UUID(str(value))
        except (ValueError, TypeError) as exc:
            raise MemoryForbidden(f"会话上下文缺少有效的 {name}") from exc

    @classmethod
    def _parse_teammate_id(cls, context: ToolContext) -> UUID | None:
        if context.teammate_id:
            try:
                return UUID(str(context.teammate_id))
            except ValueError:
                return None
        if not ActorKind.is_teammate(context.actor_kind):
            return None
        raw_id = ActorKind.teammate_id_from_actor_id(context.actor_id)
        if raw_id is None:
            return None
        try:
            return UUID(raw_id)
        except ValueError:
            return None

    @property
    def is_main_actor(self) -> bool:
        return ActorKind.is_main_assistant(self.actor_kind) and self.actor_id == "main"

    @property
    def is_teammate(self) -> bool:
        return ActorKind.is_teammate(self.actor_kind)


@dataclass(frozen=True)
class TaskScope:
    tenant_id: UUID
    session_id: UUID
    owner_id: UUID
    status: str
    kind: str

    @property
    def is_writable(self) -> bool:
        return self.kind == "research_task" and self.status == "active"


@dataclass(frozen=True)
class MemoryGrant:
    actor: MemoryActor
    task: TaskScope
    record_filter: ActorRecordFilter
    card_filter: ActorRecordFilter | None


class TaskAccessReader(Protocol):
    async def load(self, *, tenant_id: UUID, session_id: UUID) -> TaskScope | None: ...


class MemoryAccessPolicy:
    """Runtime-trusted visibility and write/forget permissions for memory tools.

    Role rules reuse the legacy memory rules: reading is allowed for the task
    owner (any authorized role) or for a viewer/admin of the tenant; writing and
    forgetting remain restricted to the owner with an admin/member role.
    """

    READ_ALL_ROLES = frozenset({"admin", "viewer"})
    WRITE_ROLES = frozenset({"admin", "member"})

    def validate_actor(self, actor: MemoryActor) -> None:
        if actor.is_main_actor:
            return
        if (
            actor.is_teammate
            and actor.teammate_id is not None
            and actor.actor_id == ActorKind.teammate_actor_id(actor.teammate_id)
        ):
            return
        raise MemoryForbidden("actor 不是被授权的运行时 actor")

    def authorize(
        self, actor: MemoryActor, task: TaskScope, *, tool_name: str
    ) -> None:
        capability = MEMORY_TOOL_CAPABILITIES.get(tool_name)
        if capability is None:
            raise MemoryInvalidInput("未知的记忆工具", details={"tool": tool_name})
        self.validate_actor(actor)
        if actor.tenant_id != task.tenant_id or actor.session_id != task.session_id:
            raise MemoryNotFound("当前研发任务不存在")
        role = actor.role or ""
        write = capability == "write"
        if actor.is_main_actor:
            if write:
                if role not in self.WRITE_ROLES or actor.user_id != task.owner_id:
                    raise MemoryForbidden("记忆写入必须发生在用户自己的研发任务内")
            elif not self._may_read(actor, task, role):
                raise MemoryForbidden("无权读取该研发任务的记忆")
        else:
            if role not in self.WRITE_ROLES:
                raise MemoryForbidden("协作者角色不能使用记忆工具")
            if actor.user_id != task.owner_id:
                raise MemoryForbidden("协作者只能访问所属用户的研发任务")
            if actor.allowed_tools is None or tool_name not in actor.allowed_tools:
                raise MemoryForbidden("该记忆工具不在协作者被授权的子集内")
        if write and not task.is_writable:
            raise MemoryForbidden("当前研发任务不可写入记忆")

    def _may_read(self, actor: MemoryActor, task: TaskScope, role: str) -> bool:
        if role in self.READ_ALL_ROLES:
            return True
        return role in self.WRITE_ROLES and actor.user_id == task.owner_id

    def actor_scope(self, actor: MemoryActor) -> ActorRecordFilter:
        if actor.is_main_actor:
            return ActorRecordFilter(
                runtime_actors_only=True, actor_kind=None, actor_id=None
            )
        return ActorRecordFilter(
            runtime_actors_only=False, actor_kind="teammate", actor_id=actor.actor_id
        )

    def card_scope(self, actor: MemoryActor) -> ActorRecordFilter | None:
        if actor.is_main_actor:
            return None
        return ActorRecordFilter(
            runtime_actors_only=False, actor_kind="teammate", actor_id=actor.actor_id
        )

    def authorize_record(
        self, grant: MemoryGrant, record: ArchiveRecord
    ) -> None:
        if (
            record.tenant_id != grant.task.tenant_id
            or record.session_id != grant.task.session_id
            or record.user_id != grant.task.owner_id
        ):
            raise MemoryForbidden("原始记录不在当前研发任务范围")
        if record.kind == "model.request":
            raise MemoryForbidden("model.request 快照不属于 canonical 原始档案")
        if not grant.record_filter.matches(record.actor_kind, record.actor_id):
            raise MemoryForbidden("原始记录不在当前 actor 可见范围")

    def authorize_reference(
        self, grant: MemoryGrant, reference: ArchiveRecordReference
    ) -> None:
        if (
            reference.tenant_id != grant.task.tenant_id
            or reference.session_id != grant.task.session_id
            or reference.user_id != grant.task.owner_id
        ):
            raise MemoryInvalidReference(
                "refs 必须指向当前研发任务与用户的原始记录",
                details={"record_id": str(reference.record_id)},
            )
        if not reference.complete or reference.completed_at is None:
            raise MemoryInvalidReference(
                "refs 指向的原始记录尚未完成归档",
                details={"record_id": str(reference.record_id)},
            )
        if reference.kind == "model.request":
            raise MemoryInvalidReference(
                "refs 不能指向 model.request 快照",
                details={"record_id": str(reference.record_id)},
            )
        if reference.kind.startswith("tool_call") and not reference.kind.endswith(
            ".completed"
        ):
            raise MemoryInvalidReference(
                "refs 不能指向未完成的工具调用记录",
                details={"record_id": str(reference.record_id)},
            )
        if not grant.record_filter.matches(reference.actor_kind, reference.actor_id):
            raise MemoryForbidden(
                "refs 指向的原始记录不在当前 actor 可见范围",
                details={"record_id": str(reference.record_id)},
            )

    def can_see_card(self, actor: MemoryActor, card: MemoryCard) -> bool:
        if actor.is_main_actor:
            return True
        return card.actor_kind == "teammate" and card.actor_id == actor.actor_id


class MemoryAccess:
    """Loads the authoritative task row and authorizes one memory tool call."""

    def __init__(
        self, task_access: TaskAccessReader, policy: MemoryAccessPolicy
    ) -> None:
        self._task_access = task_access
        self._policy = policy

    async def grant(self, context: ToolContext, tool_name: str) -> MemoryGrant:
        actor = MemoryActor.from_tool_context(context)
        task = await self._task_access.load(
            tenant_id=actor.tenant_id, session_id=actor.session_id
        )
        if task is None:
            raise MemoryNotFound("当前研发任务不存在")
        self._policy.authorize(actor, task, tool_name=tool_name)
        return MemoryGrant(
            actor=actor,
            task=task,
            record_filter=self._policy.actor_scope(actor),
            card_filter=self._policy.card_scope(actor),
        )

    def authorize_record(self, grant: MemoryGrant, record: ArchiveRecord) -> None:
        self._policy.authorize_record(grant, record)

    def authorize_reference(
        self, grant: MemoryGrant, reference: ArchiveRecordReference
    ) -> None:
        self._policy.authorize_reference(grant, reference)

    def can_see_card(self, grant: MemoryGrant, card: MemoryCard) -> bool:
        return self._policy.can_see_card(grant.actor, card)
