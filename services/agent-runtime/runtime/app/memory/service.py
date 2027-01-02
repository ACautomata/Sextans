from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.common.search import CjkBigramTokenizer

from runtime.app.memory import names
from runtime.app.memory.authorization import (
    MemoryAccess,
    MemoryAccessPolicy,
    MemoryGrant,
)
from runtime.app.memory.card import (
    MAX_IDEMPOTENCY_KEY_CHARS,
    MAX_KEY_CHARS,
    MemoryCard,
    MemoryCardDraft,
    MemoryCardEvent,
    MemoryCardState,
)
from runtime.app.memory.clock import Clock
from runtime.app.memory.errors import (
    MemoryForbidden,
    MemoryIdempotencyConflict,
    MemoryIntegrityError,
    MemoryInvalidInput,
    MemoryInvalidReference,
    MemoryNotFound,
)
from runtime.app.memory.inputs import MemoryArguments
from runtime.app.memory.l0 import MemoryL0Layout
from runtime.app.memory.records import ArchiveRecord
from runtime.app.memory.repository import (
    MemoryArchiveRepository,
    MemoryCardRepository,
    MemoryCardTransaction,
    MemorySqlRunner,
)
from runtime.app.tools import ToolContext


class MemoryRetrievalService:
    """Search and read L2 raw records plus active card summaries."""

    def __init__(
        self,
        archive: MemoryArchiveRepository,
        cards: MemoryCardRepository,
        access: MemoryAccess,
        policy: MemoryAccessPolicy,
        tokenizer: CjkBigramTokenizer,
    ) -> None:
        self._archive = archive
        self._cards = cards
        self._access = access
        self._policy = policy
        self._tokenizer = tokenizer

    async def search(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        grant = await self._access.grant(context, names.MEMORY_SEARCH)
        arguments = MemoryArguments(args)
        arguments.reject_unknown(
            frozenset({"query", "row_limit", "byte_limit", "snippet_chars"})
        )
        query = arguments.text("query", required=True, max_length=500) or ""
        row_limit = arguments.integer(
            "row_limit", default=10, minimum=1, maximum=100
        ) or 10
        byte_limit = arguments.integer(
            "byte_limit", default=65536, minimum=1024, maximum=1048576
        ) or 65536
        snippet_chars = arguments.integer(
            "snippet_chars", default=600, minimum=40, maximum=4000
        ) or 600
        raw_hits = await self._archive.search(
            grant.record_filter,
            tenant_id=grant.task.tenant_id,
            session_id=grant.task.session_id,
            owner_id=grant.task.owner_id,
            query=query,
            row_limit=row_limit,
        )
        card_hits = await self._cards.search_cards(
            grant.card_filter,
            tenant_id=grant.task.tenant_id,
            session_id=grant.task.session_id,
            query=query,
            row_limit=row_limit,
        )
        entries: list[tuple[float, int, str, dict[str, Any]]] = []
        for item in raw_hits:
            snippet, clipped = self._tokenizer.snippet(
                item.record.content, query, snippet_chars
            )
            entries.append(
                (
                    item.rank,
                    0,
                    f"{item.record.sequence:020d}",
                    self._raw_hit(item.record, snippet, clipped),
                )
            )
        for item in card_hits:
            snippet, clipped = self._tokenizer.snippet(
                item.card.value, query, snippet_chars
            )
            entries.append(
                (item.rank, 1, item.card.key, self._card_hit(item.card, snippet, clipped))
            )
        entries.sort(key=lambda entry: (-entry[0], entry[1], entry[2]))
        kept, size, truncated = self._apply_budget(
            [entry[3] for entry in entries], row_limit, byte_limit
        )
        return {
            "ok": True,
            "session_id": str(grant.task.session_id),
            "query": query,
            "results": kept,
            "row_count": len(kept),
            "bytes_returned": size,
            "truncated": truncated,
            "untrusted": True,
        }

    async def read(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        grant = await self._access.grant(context, names.MEMORY_READ)
        arguments = MemoryArguments(args)
        arguments.reject_unknown(
            frozenset(
                {
                    "record_id",
                    "start_sequence",
                    "end_sequence",
                    "row_limit",
                    "byte_limit",
                    "snippet_chars",
                }
            )
        )
        record_id = arguments.uuid("record_id")
        start_sequence = arguments.integer("start_sequence", minimum=1)
        end_sequence = arguments.integer("end_sequence", minimum=1)
        byte_limit = arguments.integer(
            "byte_limit", default=262144, minimum=1024, maximum=1048576
        ) or 262144
        row_limit = arguments.integer(
            "row_limit", default=20, minimum=1, maximum=100
        ) or 20
        snippet_chars = arguments.integer(
            "snippet_chars", default=2000, minimum=40, maximum=8000
        ) or 2000
        if (record_id is None) == (start_sequence is None):
            raise MemoryInvalidInput("record_id 与 start_sequence 必须且只能提供一项")
        if record_id is not None:
            if end_sequence is not None:
                raise MemoryInvalidInput("end_sequence 只能与 start_sequence 一起使用")
            return await self._read_record(grant, record_id, byte_limit)
        assert start_sequence is not None
        if end_sequence is not None and end_sequence < start_sequence:
            raise MemoryInvalidInput("end_sequence 不能小于 start_sequence")
        return await self._read_window(
            grant,
            start_sequence=start_sequence,
            end_sequence=end_sequence,
            row_limit=row_limit,
            byte_limit=byte_limit,
            snippet_chars=snippet_chars,
        )

    async def _read_record(
        self, grant: MemoryGrant, record_id: UUID, byte_limit: int
    ) -> dict[str, Any]:
        record = await self._archive.read(
            tenant_id=grant.task.tenant_id, record_id=record_id
        )
        if record is None:
            raise MemoryNotFound(
                "原始记录不存在", details={"record_id": str(record_id)}
            )
        self._policy.authorize_record(grant, record)
        digest = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
        if digest != record.sha256:
            raise MemoryIntegrityError(
                "原始记录完整性校验失败", details={"record_id": str(record_id)}
            )
        text, clipped = self._full_content(record.content, record.kind, byte_limit)
        hit = self._raw_hit(record, text, clipped)
        size = len(text.encode("utf-8"))
        return {
            "ok": True,
            "session_id": str(grant.task.session_id),
            "record": hit,
            "row_count": 1,
            "bytes_returned": size,
            "truncated": clipped,
            "provenance": "raw_fact",
            "untrusted": True,
        }

    async def _read_window(
        self,
        grant: MemoryGrant,
        *,
        start_sequence: int,
        end_sequence: int | None,
        row_limit: int,
        byte_limit: int,
        snippet_chars: int,
    ) -> dict[str, Any]:
        records = await self._archive.window(
            grant.record_filter,
            tenant_id=grant.task.tenant_id,
            session_id=grant.task.session_id,
            owner_id=grant.task.owner_id,
            start_sequence=start_sequence,
            end_sequence=end_sequence,
            row_limit=row_limit,
        )
        hits: list[dict[str, Any]] = []
        for record in records:
            snippet, clipped = self._tokenizer.snippet(
                record.content, "", snippet_chars
            )
            hits.append(self._raw_hit(record, snippet, clipped))
        kept, size, truncated = self._apply_budget(hits, row_limit, byte_limit)
        return {
            "ok": True,
            "session_id": str(grant.task.session_id),
            "results": kept,
            "row_count": len(kept),
            "bytes_returned": size,
            "truncated": truncated,
            "provenance": "raw_fact",
            "untrusted": True,
        }

    @staticmethod
    def _full_content(content: str, kind: str, byte_limit: int) -> tuple[str, bool]:
        overhead = len(kind.encode("utf-8")) + 400
        budget = max(0, byte_limit - overhead)
        raw = content.encode("utf-8")
        if len(raw) <= budget:
            return content, False
        return raw[:budget].decode("utf-8", errors="ignore"), True

    @staticmethod
    def _raw_hit(
        record: ArchiveRecord, snippet: str, truncated: bool
    ) -> dict[str, Any]:
        return {
            "source": "raw_record",
            "record_id": str(record.record_id),
            "sequence": record.sequence,
            "kind": record.kind,
            "actor_kind": record.actor_kind,
            "actor_id": record.actor_id,
            "role": record.role,
            "sha256": record.sha256,
            "snippet": snippet,
            "truncated": truncated,
            "provenance": "raw_fact",
            "untrusted": True,
        }

    @staticmethod
    def _card_hit(card: MemoryCard, snippet: str, truncated: bool) -> dict[str, Any]:
        return {
            "source": "memory_card",
            "card_id": str(card.card_id),
            "key": card.key,
            "version": card.version,
            "kind": card.kind.value,
            "pinned": card.pinned,
            "refs": list(card.refs),
            "tags": list(card.tags),
            "actor_kind": card.actor_kind,
            "actor_id": card.actor_id,
            "content_sha256": card.content_sha256,
            "snippet": snippet,
            "truncated": truncated,
            "provenance": "agent_summary",
            "untrusted": True,
        }

    @staticmethod
    def _apply_budget(
        hits: list[dict[str, Any]], row_limit: int, byte_limit: int
    ) -> tuple[list[dict[str, Any]], int, bool]:
        kept: list[dict[str, Any]] = []
        size = 0
        truncated = False
        for hit in hits:
            item_bytes = len(str(hit["snippet"]).encode("utf-8"))
            if len(kept) >= row_limit or size + item_bytes > byte_limit:
                truncated = True
                break
            kept.append(hit)
            size += item_bytes
        if any(hit["truncated"] for hit in kept):
            truncated = True
        return kept, size, truncated


class MemoryQueryService:
    """Bounded read-only SQL over canonical_archive and card views."""

    def __init__(self, runner: MemorySqlRunner, access: MemoryAccess) -> None:
        self._runner = runner
        self._access = access

    async def query(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        grant = await self._access.grant(context, names.MEMORY_QUERY)
        arguments = MemoryArguments(args)
        arguments.reject_unknown(
            frozenset({"sql", "row_limit", "byte_limit", "timeout_ms"})
        )
        sql = arguments.text("sql", required=True, max_length=20000) or ""
        row_limit = arguments.integer(
            "row_limit", default=100, minimum=1, maximum=500
        ) or 100
        byte_limit = arguments.integer(
            "byte_limit", default=262144, minimum=1024, maximum=1048576
        ) or 262144
        timeout_ms = arguments.integer(
            "timeout_ms", default=1000, minimum=1, maximum=5000
        ) or 1000
        result = await self._runner.execute(
            grant,
            sql=sql,
            row_limit=row_limit,
            byte_limit=byte_limit,
            timeout_ms=timeout_ms,
        )
        return {
            "ok": True,
            "session_id": str(grant.task.session_id),
            "columns": result.columns,
            "rows": result.rows,
            "row_count": result.row_count,
            "bytes_returned": result.bytes_returned,
            "truncated": result.truncated,
            "provenance": "sql_view",
            "untrusted": True,
        }


class MemoryLedgerService:
    """Versioned card writes, idempotency, pinned budget and tombstones."""

    def __init__(
        self,
        cards: MemoryCardRepository,
        access: MemoryAccess,
        policy: MemoryAccessPolicy,
        l0: MemoryL0Layout,
        clock: Clock,
        tokenizer: CjkBigramTokenizer,
    ) -> None:
        self._cards = cards
        self._access = access
        self._policy = policy
        self._l0 = l0
        self._clock = clock
        self._tokenizer = tokenizer

    async def write(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        grant = await self._access.grant(context, names.MEMORY_WRITE)
        arguments = MemoryArguments(args)
        arguments.reject_unknown(
            frozenset(
                {"key", "kind", "value", "refs", "tags", "pinned", "idempotency_key"}
            )
        )
        draft = MemoryCardDraft.parse(
            key=arguments.raw("key"),
            kind=arguments.raw("kind"),
            value=arguments.raw("value"),
            refs=arguments.raw("refs"),
            tags=arguments.raw("tags", []),
            pinned=arguments.raw("pinned", False),
            idempotency_key=arguments.raw("idempotency_key"),
        )
        actor = grant.actor
        task = grant.task
        async with self._cards.transaction(
            tenant_id=task.tenant_id, session_id=task.session_id
        ) as tx:
            if draft.idempotency_key is not None:
                existing = await tx.find_by_idempotency_key(draft.idempotency_key)
                if existing is not None:
                    if existing.content_sha256 == draft.content_sha256():
                        return self._write_payload(
                            grant,
                            existing,
                            superseded_card_id=None,
                            events=[],
                            replay=True,
                        )
                    raise MemoryIdempotencyConflict(
                        "同一 idempotency_key 已用于不同内容的记忆卡片",
                        details={
                            "key": existing.key,
                            "card_id": str(existing.card_id),
                        },
                    )
            await self._validate_refs(grant, tx, draft)
            latest = await tx.latest_for_key(draft.key)
            prior_active = (
                latest
                if latest is not None and latest.state is MemoryCardState.ACTIVE
                else None
            )
            version = (latest.version + 1) if latest is not None else 1
            now = self._clock.now()
            card_id = Uuid7.new()
            card = MemoryCard.active_from_draft(
                draft=draft,
                card_id=card_id,
                tenant_id=task.tenant_id,
                session_id=task.session_id,
                version=version,
                author_user_id=actor.user_id,
                actor_kind=actor.actor_kind,
                actor_id=actor.actor_id,
                actor_role=actor.role or "",
                created_at=now,
            )
            if draft.pinned:
                active_cards = await tx.active_cards()
                pinned_cards = [
                    item
                    for item in active_cards
                    if item.pinned and item.key != draft.key
                ]
                pinned_cards.append(card)
                self._l0.ensure_within_budget(pinned_cards)
            event = MemoryCardEvent.written(
                card,
                superseded_card_id=prior_active.card_id if prior_active else None,
            )
            await self._commit_version(
                tx,
                card=card,
                prior=prior_active,
                event=event,
                value_tsv=self._tokenizer.document_text(draft.search_document()),
            )
            return self._write_payload(
                grant,
                card,
                superseded_card_id=prior_active.card_id if prior_active else None,
                events=[event],
                replay=False,
            )

    async def forget(
        self, context: ToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        grant = await self._access.grant(context, names.MEMORY_FORGET)
        arguments = MemoryArguments(args)
        arguments.reject_unknown(frozenset({"key", "card_id", "idempotency_key"}))
        key = arguments.text("key", max_length=MAX_KEY_CHARS)
        card_id = arguments.uuid("card_id")
        idempotency_key = arguments.text(
            "idempotency_key", max_length=MAX_IDEMPOTENCY_KEY_CHARS
        )
        if (key is None) == (card_id is None):
            raise MemoryInvalidInput("key 与 card_id 必须且只能提供一项")
        if key is not None and (key != key.strip() or any(c.isspace() for c in key)):
            raise MemoryInvalidInput("key 不能包含空白字符")
        actor = grant.actor
        task = grant.task
        async with self._cards.transaction(
            tenant_id=task.tenant_id, session_id=task.session_id
        ) as tx:
            found: MemoryCard | None = None
            requested_key = key
            if card_id is not None:
                found = await tx.find_by_id(card_id)
                if found is None:
                    raise MemoryNotFound(
                        "记忆卡片不存在", details={"card_id": str(card_id)}
                    )
                if not self._policy.can_see_card(actor, found):
                    raise MemoryForbidden(
                        "无权墓碑化该记忆卡片", details={"card_id": str(card_id)}
                    )
                requested_key = found.key
            if idempotency_key is not None:
                existing = await tx.find_by_idempotency_key(idempotency_key)
                if existing is not None:
                    if (
                        existing.state is MemoryCardState.TOMBSTONED
                        and existing.key == requested_key
                    ):
                        return self._forget_payload(
                            grant, existing, forgotten_card_id=None, events=[], replay=True
                        )
                    raise MemoryIdempotencyConflict(
                        "同一 idempotency_key 已用于其他记忆操作",
                        details={
                            "card_id": str(existing.card_id),
                            "key": existing.key,
                        },
                    )
            assert requested_key is not None
            latest = await tx.latest_for_key(requested_key)
            if latest is None:
                raise MemoryNotFound(
                    "记忆卡片不存在", details={"key": requested_key}
                )
            if not self._policy.can_see_card(actor, latest):
                raise MemoryForbidden(
                    "无权墓碑化该记忆卡片", details={"key": requested_key}
                )
            if latest.state is MemoryCardState.TOMBSTONED:
                # 重复 forget 已墓碑化的 key：不新增版本也不写事件；只有相同
                # idempotency_key 的重放才算 idempotent_replay。
                return self._forget_payload(
                    grant,
                    latest,
                    forgotten_card_id=None,
                    events=[],
                    replay=False,
                    already_tombstoned=True,
                )
            target = latest
            now = self._clock.now()
            tombstone_id = Uuid7.new()
            tombstone = MemoryCard.tombstone_from(
                target=target,
                card_id=tombstone_id,
                version=target.version + 1,
                author_user_id=actor.user_id,
                actor_kind=actor.actor_kind,
                actor_id=actor.actor_id,
                actor_role=actor.role or "",
                idempotency_key=idempotency_key,
                created_at=now,
            )
            event = MemoryCardEvent.tombstoned(tombstone, forgotten_card_id=target.card_id)
            await self._commit_version(
                tx,
                card=tombstone,
                prior=target,
                event=event,
                value_tsv="",
            )
            return self._forget_payload(
                grant,
                tombstone,
                forgotten_card_id=target.card_id,
                events=[event],
                replay=False,
            )

    async def _validate_refs(
        self, grant: MemoryGrant, tx: MemoryCardTransaction, draft: MemoryCardDraft
    ) -> None:
        references = await tx.load_record_references(
            [UUID(ref) for ref in draft.refs]
        )
        by_id = {str(reference.record_id): reference for reference in references}
        missing = [ref for ref in draft.refs if ref not in by_id]
        if missing:
            raise MemoryInvalidReference(
                "refs 指向不存在或已不可见的原始记录（悬空引用）",
                details={"missing": missing},
            )
        for ref in draft.refs:
            self._policy.authorize_reference(grant, by_id[ref])

    @staticmethod
    async def _commit_version(
        tx: MemoryCardTransaction,
        *,
        card: MemoryCard,
        prior: MemoryCard | None,
        event: MemoryCardEvent,
        value_tsv: str,
    ) -> None:
        """Supersede the prior active version and append one new version + event."""
        if prior is not None:
            await tx.supersede(
                prior.card_id, superseded_by=card.card_id, valid_to=card.created_at
            )
        await tx.insert_card(card, value_tsv=value_tsv)
        await tx.insert_event(event)

    @staticmethod
    def _write_payload(
        grant: MemoryGrant,
        card: MemoryCard,
        *,
        superseded_card_id: UUID | None,
        events: list[MemoryCardEvent],
        replay: bool,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "session_id": str(grant.task.session_id),
            "card": card.to_dict(),
            "superseded_card_id": (
                str(superseded_card_id) if superseded_card_id is not None else None
            ),
            "events": [event.to_dict() for event in events],
            "idempotent_replay": replay,
        }

    @staticmethod
    def _forget_payload(
        grant: MemoryGrant,
        card: MemoryCard,
        *,
        forgotten_card_id: UUID | None,
        events: list[MemoryCardEvent],
        replay: bool,
        already_tombstoned: bool = False,
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "session_id": str(grant.task.session_id),
            "card": card.to_dict(),
            "tombstoned_card_id": str(card.card_id),
            "forgotten_card_id": (
                str(forgotten_card_id) if forgotten_card_id is not None else None
            ),
            "events": [event.to_dict() for event in events],
            "idempotent_replay": replay,
            "already_tombstoned": already_tombstoned,
        }
