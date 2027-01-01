from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4

import httpx
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from sextans.common import InternalToken


class GoalStopped(Exception):
    """The control plane retired the goal before the next model or tool call."""


@dataclass(frozen=True)
class GoalMeter:
    base_url: str
    secret: str
    transport: httpx.AsyncBaseTransport | None = None
    pool: AsyncConnectionPool | None = None

    async def setup(self):
        async with self.pool.connection() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime_checkpoint.goal_settlement (
                    call_id uuid PRIMARY KEY, goal_id uuid NOT NULL,
                    identity jsonb NOT NULL, run_id text NOT NULL, tokens bigint,
                    retry_at timestamptz DEFAULT now()
                )
            """)

    async def replay(self):
        async with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute("""
                UPDATE runtime_checkpoint.goal_settlement
                SET retry_at = now() + interval '30 seconds'
                WHERE call_id IN (
                    SELECT call_id FROM runtime_checkpoint.goal_settlement
                    WHERE retry_at <= now() ORDER BY retry_at LIMIT 20 FOR UPDATE SKIP LOCKED
                ) RETURNING *
            """)
            rows = await cursor.fetchall()
        for row in rows:
            account = GoalAccount(self, row["identity"], row["run_id"])
            try:
                await account.deliver(str(row["call_id"]), row["tokens"])
            except httpx.HTTPError:
                logging.getLogger(__name__).warning("Goal settlement deferred %s", row["call_id"])

    async def recover(self):
        while True:
            try:
                await self.replay()
            except Exception:
                logging.getLogger(__name__).exception("Cannot replay pending goal usage")
            await asyncio.sleep(5)

    def bind(self, state, run):
        goal = state.get("goal")
        teammate = state.get("actor_kind") == "teammate"
        if not goal or goal["status"] not in ({"running", "waiting"} if teammate else {"running"}):
            return None
        return GoalAccount(self, state, run)


@dataclass
class GoalAccount:
    meter: GoalMeter
    state: dict
    run: str
    finished: bool = False
    answer_only: bool = False

    async def post(self, **payload):
        session = self.state["session_id"]
        token = InternalToken.issue(
            secret=self.meter.secret,
            session_id=session,
            tenant_id=self.state["tenant_id"],
            user_id=self.state["user_id"],
            request_id=self.run,
            actor_kind=self.state["actor_kind"],
            actor_id=self.state["actor_id"],
            scope="runtime:goal-budget",
        )
        async with httpx.AsyncClient(
            base_url=self.meter.base_url, transport=self.meter.transport
        ) as client:
            response = await client.post(
                f"/internal/research-tasks/{session}/goal-budget",
                headers={"Authorization": f"Bearer {token}"},
                json={"id": self.state["goal"]["id"], **payload},
            )
            if response.status_code == 409 and "tokens" not in payload:
                self.answer_only = response.headers.get("X-Goal-Stop") == "answer-only"
                raise GoalStopped
            response.raise_for_status()
            return response.json()

    async def admit(self, call_id):
        goal_id = self.state["goal"]["id"]
        if self.meter.pool:
            async with self.meter.pool.connection() as conn:
                pending = await conn.execute(
                    "SELECT 1 FROM runtime_checkpoint.goal_settlement "
                    "WHERE goal_id=%s AND run_id=%s LIMIT 1",
                    (goal_id, self.run),
                )
                if await pending.fetchone():
                    raise RuntimeError("调用用量尚未结算，请稍后再试")
        await self.post(call_id=call_id)

    async def settle(self, call_id, tokens):
        if self.meter.pool:
            identity = {
                key: str(self.state[key])
                for key in ("session_id", "tenant_id", "user_id", "actor_kind", "actor_id")
            }
            identity["goal"] = {"id": self.state["goal"]["id"]}
            async with self.meter.pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO runtime_checkpoint.goal_settlement "
                    "(call_id, goal_id, identity, run_id, tokens) VALUES (%s,%s,%s,%s,%s)",
                    (call_id, identity["goal"]["id"], Jsonb(identity), self.run, tokens),
                )
        await self.deliver(call_id, tokens)

    async def deliver(self, call_id, tokens):
        for attempt in range(3):
            try:
                await self.post(call_id=call_id, tokens=tokens)
                break
            except httpx.HTTPError:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.1 * (attempt + 1))
        if self.meter.pool:
            async with self.meter.pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM runtime_checkpoint.goal_settlement WHERE call_id=%s", (call_id,)
                )

    @classmethod
    async def refresh(cls, goal, *, for_model=False):
        account = current_account.get()
        if account and not account.finished:
            snapshot = await account.post(for_model=for_model)
            if goal and for_model:
                goal.update(snapshot)
            return snapshot
        return goal

    @classmethod
    @asynccontextmanager
    async def invocation(cls):
        account = current_account.get()
        charge = GoalUsage()
        if not account or account.finished:
            yield charge
            return
        call_id = str(uuid4())
        await account.admit(call_id)
        completed = False
        try:
            yield charge
            completed = True
        finally:
            # Only a completed response can establish that the provider omitted usage.
            if completed or charge.tokens is not None:
                await asyncio.shield(account.settle(call_id, charge.tokens))


@dataclass
class GoalUsage:
    tokens: int | None = None

    def record(self, usage):
        if usage is not None:
            counts = (usage.prompt_tokens, usage.completion_tokens)
            if all(type(n) is int and n >= 0 for n in counts):
                self.tokens = sum(counts)


current_account: ContextVar[GoalAccount | None] = ContextVar("goal_account", default=None)
