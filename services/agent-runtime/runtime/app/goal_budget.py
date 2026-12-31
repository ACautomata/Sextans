from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4

import httpx
from sextans.common import InternalToken


@dataclass(frozen=True)
class GoalMeter:
    base_url: str
    secret: str
    transport: httpx.AsyncBaseTransport | None = None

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
            response.raise_for_status()
            return response.json()

    async def settle(self, call_id, tokens):
        for attempt in range(3):
            try:
                await self.post(call_id=call_id, tokens=tokens)
                return
            except httpx.HTTPError:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.1 * (attempt + 1))

    @classmethod
    async def refresh(cls, goal):
        account = current_account.get()
        if account and not account.finished:
            balance = await account.post()
            if goal:
                goal.update(balance)

    @classmethod
    @asynccontextmanager
    async def invocation(cls):
        account = current_account.get()
        charge = GoalUsage()
        if not account or account.finished:
            yield charge
            return
        call_id = str(uuid4())
        await account.post(call_id=call_id)
        try:
            yield charge
        finally:
            if charge.tokens is not None:
                await asyncio.shield(account.settle(call_id, charge.tokens))


@dataclass
class GoalUsage:
    tokens: int | None = None

    def record(self, usage):
        if usage is not None:
            self.tokens = (usage.prompt_tokens or 0) + (usage.completion_tokens or 0)


current_account: ContextVar[GoalAccount | None] = ContextVar("goal_account", default=None)
