from __future__ import annotations

from typing import Any, Protocol
from uuid import UUID


class DeclarationReceiptStore(Protocol):
    async def claim(
        self, event_id: str, session_id: UUID, actor_id: str, payload: dict[str, Any]
    ) -> bool: ...


class InMemoryDeclarationReceiptStore:
    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}

    async def claim(
        self, event_id: str, session_id: UUID, actor_id: str, payload: dict[str, Any]
    ) -> bool:
        if event_id in self._items:
            return False
        self._items[event_id] = {"session_id": session_id, "actor_id": actor_id, "payload": payload}
        return True


class PostgresDeclarationReceiptStore:
    """Durable, task-scoped declaration and decision receipt; no business projection."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def setup(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS mcp_declaration_receipt (
                    event_id TEXT PRIMARY KEY,
                    session_id UUID NOT NULL,
                    actor_id TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)

    async def claim(
        self, event_id: str, session_id: UUID, actor_id: str, payload: dict[str, Any]
    ) -> bool:
        import psycopg

        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO mcp_declaration_receipt (event_id, session_id, actor_id, payload)
                VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING event_id
                """,
                (event_id, session_id, actor_id, psycopg.types.json.Jsonb(payload)),
            )
            return await cur.fetchone() is not None
