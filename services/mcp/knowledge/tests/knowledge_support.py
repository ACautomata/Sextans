from __future__ import annotations

import asyncio
import hashlib
import math
import os
from collections.abc import Sequence
from uuid import UUID

from knowledge.application.knowledge.tokenizer import SearchTokenizer
from sextans.llm.provider import ChatChunk, ChatResponse

TEST_DB = f"test_sextans_mcp_knowledge_{os.getpid()}"
POSTGRES_PORT = os.environ.get("POSTGRES_PORT", "5432")
ADMIN_DSN = f"host=127.0.0.1 port={POSTGRES_PORT} dbname=postgres user=postgres password=postgres"
TEST_DATABASE_URL = f"postgresql://postgres:postgres@127.0.0.1:{POSTGRES_PORT}/{TEST_DB}"
TEST_JWT_SECRET = "test-internal-jwt-secret-for-knowledge-library"
TEST_CONNINFO = (
    f"host=127.0.0.1 port={POSTGRES_PORT} dbname={TEST_DB} user=postgres password=postgres "
    "options='-c search_path=mcp_knowledge,public'"
)

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")
USER_ID = UUID("0190f000-0000-7000-8000-0000000000b1")


class ScriptedTokenEmbedder:
    """Deterministic bag-of-tokens embedder (no network) with a few domain synonyms."""

    SYNONYMS = {
        "sei": ("solid", "electrolyte", "interphase"),
        "cei": ("cathode", "electrolyte", "interphase"),
        "成膜": ("film", "forming"),
    }

    def __init__(self, model_name: str = "bge-m3-scripted", dimension: int = 1024) -> None:
        self._model_name = model_name
        self._dimension = dimension

    @property
    def model_name(self) -> str:
        return self._model_name

    async def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        vectors: list[tuple[float, ...]] = []
        for text in texts:
            vector = [0.0] * self._dimension
            for token in SearchTokenizer.index_tokens(text):
                for expanded in (token, *self.SYNONYMS.get(token, ())):
                    index = int(hashlib.sha256(expanded.encode("utf-8")).hexdigest(), 16)
                    vector[index % self._dimension] += 1.0
            norm = math.sqrt(sum(value * value for value in vector)) or 1.0
            vectors.append(tuple(value / norm for value in vector))
        return vectors


class ScriptedRewriter:
    """Deterministic query rewriter for agentic-search fallback tests."""

    def __init__(self, rounds: Sequence[Sequence[str]]) -> None:
        self._rounds = list(rounds)
        self.calls: list[tuple[str, int]] = []

    async def rewrite(self, query: str, round_index: int) -> list[str]:
        self.calls.append((query, round_index))
        if round_index >= len(self._rounds):
            return []
        return list(self._rounds[round_index])


class ReplayChatProvider:
    """Replays recorded chat completions keyed by the query in the user message.

    Implements the shared ``ChatProvider`` protocol so tests exercise the real
    ``ChatModel`` / ``LlmQueryRewriter`` path without a live model.
    """

    def __init__(self, records: Sequence[dict[str, object]]) -> None:
        self._records = list(records)
        self._counts: dict[str, int] = {}
        self.calls: list[str] = []

    async def complete(self, messages, endpoint, tools=(), tool_choice=None):
        user_text = next(
            (message.content for message in reversed(messages) if message.role == "user"), ""
        )
        record = next((item for item in self._records if str(item["query"]) in user_text), None)
        if record is None:
            raise LookupError(f"no recorded model output for {user_text}")
        query = str(record["query"])
        self.calls.append(query)
        delays = record.get("delays") or [0.0]
        call_index = self._counts.get(query, 0)
        self._counts[query] = call_index + 1
        delay = float(delays[min(call_index, len(delays) - 1)])
        if delay > 0:
            await asyncio.sleep(delay)
        return ChatResponse(content=str(record["model_output"]), model=endpoint.model)

    async def stream(self, messages, endpoint, tools=(), tool_choice=None):
        response = await self.complete(messages, endpoint, tools=tools, tool_choice=tool_choice)
        yield ChatChunk(delta=response.content)

    async def check_connectivity(self, endpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None
