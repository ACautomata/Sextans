from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from uuid import UUID, uuid4

import psycopg
import pytest
from memory.adapter.db.archive import BigramArchiveSearch, PostgresArchiveSearchRepository
from memory.adapter.db.postgres import PostgresHotNoteRepository, PostgresTaskAccessRepository
from memory.application.archive.model import (
    ArchiveResultProjector,
    ArchiveScopePolicy,
)
from memory.application.archive.use_case import SessionArchiveRetrieval
from memory.application.hotnote.model import (
    ActorIdentity,
    HotNoteForbidden,
    HotNoteNotFound,
)
from memory.application.index.access import MemoryAuthorization
from memory.application.index.model import MemoryIndexForbidden, MemoryIndexNotFound
from memory.config import ArchiveSearchMode, Settings
from memory.main import MemoryApplication
from psycopg import sql
from psycopg.rows import dict_row
from runtime.app.mcp.client import McpServerConfig, McpToolClient
from runtime.app.tools import ToolContext
from sextans.common.search import CjkBigramTokenizer
from sextans.contracts.memory import (
    ArchiveReadInput,
    ArchiveSearchInput,
    ArchiveWindowInput,
)
from test_memory_infrastructure import (
    MemoryDatabase,
    memory_database,  # noqa: F401
)
from test_memory_public_mcp import SECRET, LiveMemoryServer


@dataclass(frozen=True)
class ArchiveSeed:
    other_session_id: UUID
    other_tenant_id: UUID
    other_owner_id: UUID
    other_tenant_session_id: UUID
    canonical_id: UUID
    snapshot_id: UUID
    teammate_a_record_id: UUID
    teammate_b_record_id: UUID
    long_record_id: UUID
    pending_id: UUID
    teammate_a_id: UUID
    teammate_b_id: UUID

    @property
    def teammate_a_actor_id(self) -> str:
        return f"teammate:{self.teammate_a_id}"

    @property
    def teammate_b_actor_id(self) -> str:
        return f"teammate:{self.teammate_b_id}"


class TestMemoryArchivePostgres:
    @pytest.fixture
    async def archive_seed(self, memory_database: MemoryDatabase):  # noqa: F811
        db = memory_database
        other_session = uuid4()
        other_tenant = uuid4()
        other_owner = uuid4()
        other_tenant_session = uuid4()
        teammate_a_id, teammate_b_id = uuid4(), uuid4()
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO identity.tenant VALUES (%s,'tenant-b')", (other_tenant,)
            )
            conn.execute(
                "INSERT INTO identity.user VALUES (%s,%s,'member',true)",
                (other_owner, other_tenant),
            )
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (other_session, db.tenant_id, db.owner_id),
            )
            conn.execute(
                "INSERT INTO session.session VALUES (%s,%s,%s,'research_task','active')",
                (other_tenant_session, other_tenant, other_owner),
            )
        seed = ArchiveSeed(
            other_session_id=other_session,
            other_tenant_id=other_tenant,
            other_owner_id=other_owner,
            other_tenant_session_id=other_tenant_session,
            canonical_id=uuid4(),
            snapshot_id=uuid4(),
            teammate_a_record_id=uuid4(),
            teammate_b_record_id=uuid4(),
            long_record_id=uuid4(),
            pending_id=uuid4(),
            teammate_a_id=teammate_a_id,
            teammate_b_id=teammate_b_id,
        )
        self._row(
            db, seed, seed.canonical_id, db.session_id, db.tenant_id, db.owner_id, 10,
            "tool.result", "低温电解液在负二十摄氏度下的离子电导率达到十二毫西门子",
        )
        self._row(
            db, seed, seed.snapshot_id, db.session_id, db.tenant_id, db.owner_id, 11,
            "model.request",
            "低温电导率 快照独占污染短语 " + "低温电导率 " * 50,
        )
        self._row(
            db, seed, seed.teammate_a_record_id, db.session_id, db.tenant_id, db.owner_id, 12,
            "tool.result", "协作者甲的正极掺杂实验记录", actor_kind="teammate",
            actor_id=seed.teammate_a_actor_id,
        )
        self._row(
            db, seed, seed.teammate_b_record_id, db.session_id, db.tenant_id, db.owner_id, 13,
            "tool.result", "协作者乙的隔膜浸润实验记录", actor_kind="teammate",
            actor_id=seed.teammate_b_actor_id,
        )
        self._row(
            db, seed, seed.long_record_id, db.session_id, db.tenant_id, db.owner_id, 14,
            "tool.result", "循环伏安曲线细节" * 300,
        )
        self._row(
            db, seed, seed.pending_id, db.session_id, db.tenant_id, db.owner_id, 15,
            "tool.result", "未完成归档的暂存片段", complete=False,
        )
        self._row(
            db, seed, uuid4(), other_session, db.tenant_id, db.owner_id, 10,
            "tool.result", "低温电导率 另一会话私有证据",
        )
        self._row(
            db, seed, uuid4(), other_tenant_session, other_tenant, other_owner, 10,
            "tool.result", "低温电导率 其他租户机密内容",
        )
        return db, seed

    def main_identity(self, db) -> ActorIdentity:
        return ActorIdentity(
            tenant_id=db.tenant_id,
            user_id=db.owner_id,
            session_id=db.session_id,
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
        )

    def teammate_a_identity(
        self, db, seed: ArchiveSeed, tools: frozenset[str] | None = None
    ) -> ActorIdentity:
        return ActorIdentity(
            tenant_id=db.tenant_id,
            user_id=db.owner_id,
            session_id=db.session_id,
            role="member",
            actor_kind="teammate",
            actor_id=seed.teammate_a_actor_id,
            allowed_tools=tools
            if tools is not None
            else frozenset(
                {"memory_archive_search", "memory_archive_read", "memory_archive_window"}
            ),
            teammate_id=seed.teammate_a_id,
        )

    def _row(
        self,
        db: MemoryDatabase,
        seed: ArchiveSeed,
        record_id: UUID,
        session_id: UUID,
        tenant_id: UUID,
        user_id: UUID,
        sequence: int,
        kind: str,
        content: str,
        *,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        complete: bool = True,
    ) -> None:
        raw = content.encode("utf-8")
        sha256 = hashlib.sha256(raw).hexdigest()
        tokens = CjkBigramTokenizer().document_text(content)
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO session.raw_archive_record ("
                "id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,actor_id,role,"
                "kind,sha256,complete,completed_at) "
                "VALUES (%s,%s,%s,%s,'run-archive',%s,%s,%s,'member',%s,%s,%s,"
                "CASE WHEN %s THEN now() ELSE NULL END)",
                (
                    record_id, tenant_id, session_id, user_id, sequence, actor_kind,
                    actor_id, kind, sha256, complete, complete,
                ),
            )
            if kind == "model.request":
                return
            conn.execute(
                    "INSERT INTO session.raw_archive_search_entry ("
                    "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                    "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'member',%s,%s,%s,"
                    "to_tsvector('simple',%s),%s,%s,now())",
                    (
                        record_id, tenant_id, user_id, session_id, actor_kind, actor_id, kind,
                        sequence, content, tokens, sha256, len(raw),
                    ),
                )

    async def _service(self, repo, mode: ArchiveSearchMode = "bigram"):
        return SessionArchiveRetrieval(
            repository=PostgresArchiveSearchRepository(repo, mode=mode),
            access=PostgresTaskAccessRepository(repo),
            policy=ArchiveScopePolicy(MemoryAuthorization()),
            projector=ArchiveResultProjector(CjkBigramTokenizer()),
        )

    async def test_gin_index_explain_and_least_privilege_on_search_table(
        self, archive_seed
    ) -> None:
        db, _ = archive_seed
        with psycopg.connect(db.dsn()) as conn:
            row = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname='session' "
                "AND indexname='raw_archive_search_bigram_gin'"
            ).fetchone()
            assert row is not None and "USING gin (tsv_bigram)" in row[0]
            conn.execute("BEGIN")
            conn.execute("SET LOCAL enable_seqscan = off")
            plan = conn.execute(
                "EXPLAIN (COSTS FALSE) SELECT record_id FROM "
                "session.raw_archive_search_entry "
                "WHERE tsv_bigram @@ to_tsquery('simple', %s)",
                ["'低温' | '温电'"],
            ).fetchall()
            conn.rollback()
            assert "raw_archive_search_bigram_gin" in " ".join(p[0] for p in plan)
            conn.execute("BEGIN")
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(db.read_role)))
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT count(*) FROM session.raw_archive_search_entry")
            conn.rollback()

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    async def test_ascii_separator_tokens_match_indexed_records(
        self, archive_seed, mode: ArchiveSearchMode
    ) -> None:
        db, seed = archive_seed
        unit_id = uuid4()
        date_id = uuid4()
        self._row(
            db, seed, unit_id, db.session_id, db.tenant_id, db.owner_id, 40,
            "tool.result", "溶液电导率为 12.5 mS/cm，热导率 W/(m·K)，实验反应 a+b",
        )
        self._row(
            db, seed, date_id, db.session_id, db.tenant_id, db.owner_id, 41,
            "tool.result", "实验日期 2024-01-15 的溶液电导率记录",
        )
        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        try:
            service = await self._service(repo, mode)
            identity = self.main_identity(db)
            for query in ("mS/cm", "mS", "cm", "W/(m·K)", "a+b"):
                found = await service.search(
                    identity, ArchiveSearchInput(session_id=db.session_id, query=query)
                )
                assert unit_id in {hit.record_id for hit in found.results}, query
            for query in ("2024-01-15", "01-15"):
                found = await service.search(
                    identity, ArchiveSearchInput(session_id=db.session_id, query=query)
                )
                assert date_id in {hit.record_id for hit in found.results}, query
            cjk = await service.search(
                identity, ArchiveSearchInput(session_id=db.session_id, query="溶液电导率")
            )
            assert {unit_id, date_id} <= {hit.record_id for hit in cjk.results}
        finally:
            await repo.close()

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    async def test_chinese_search_canonical_provenance_and_no_memory_index(
        self, archive_seed, mode: ArchiveSearchMode
    ) -> None:
        db, seed = archive_seed
        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        try:
            service = await self._service(repo, mode)
            identity = self.main_identity(db)
            found = await service.search(
                identity, ArchiveSearchInput(session_id=db.session_id, query="低温电导率")
            )
            assert found.ok is True and found.provenance == "raw_fact"
            assert found.untrusted is True and found.truncated is False
            record_ids = [hit.record_id for hit in found.results]
            assert seed.canonical_id in record_ids
            assert seed.snapshot_id not in record_ids
            assert found.row_count == len(found.results) and found.row_count >= 1
            for hit in found.results:
                assert hit.kind != "model.request" and hit.untrusted is True
                assert hit.provenance == "raw_fact"

            snapshot_only = await service.search(
                identity,
                ArchiveSearchInput(session_id=db.session_id, query="快照独占污染短语"),
            )
            assert snapshot_only.results == []

            cross_session = await service.search(
                identity, ArchiveSearchInput(session_id=db.session_id, query="另一会话私有")
            )
            assert cross_session.results == []
            cross_tenant = await service.search(
                identity, ArchiveSearchInput(session_id=db.session_id, query="其他租户机密")
            )
            assert cross_tenant.results == []

            window = await service.window(
                identity, ArchiveWindowInput(session_id=db.session_id, start_sequence=10)
            )
            sequences = [hit.sequence for hit in window.results]
            assert sequences == [10, 12, 13, 14]
            assert seed.pending_id not in [hit.record_id for hit in window.results]

            with psycopg.connect(db.dsn()) as conn:
                count = conn.execute(
                    "SELECT count(*) FROM mcp_memory.memory_index_revision"
                ).fetchone()[0]
            assert count == 0
        finally:
            await repo.close()

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    async def test_actor_scope_main_vs_teammate_and_role_tool_grants(
        self, archive_seed, mode: ArchiveSearchMode
    ) -> None:
        db, seed = archive_seed
        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        try:
            service = await self._service(repo, mode)
            main = self.main_identity(db)
            main_hits = await service.search(
                main, ArchiveSearchInput(session_id=db.session_id, query="实验记录")
            )
            assert {hit.sequence for hit in main_hits.results} == {12, 13}

            teammate = self.teammate_a_identity(db, seed)
            own_hits = await service.search(
                teammate, ArchiveSearchInput(session_id=db.session_id, query="实验记录")
            )
            assert [hit.record_id for hit in own_hits.results] == [
                seed.teammate_a_record_id
            ]
            with pytest.raises(MemoryIndexForbidden):
                await service.read(
                    teammate,
                    ArchiveReadInput(
                        session_id=db.session_id, record_id=seed.canonical_id
                    ),
                )
            with pytest.raises(MemoryIndexForbidden):
                await service.read(
                    teammate,
                    ArchiveReadInput(
                        session_id=db.session_id,
                        record_id=seed.teammate_b_record_id,
                    ),
                )
            with pytest.raises(MemoryIndexForbidden):
                await service.search(
                    self.teammate_a_identity(db, seed, frozenset({"memory_index_query"})),
                    ArchiveSearchInput(session_id=db.session_id, query="实验记录"),
                )
            viewer = ActorIdentity(
                db.tenant_id, db.owner_id, db.session_id, "viewer"
            )
            with pytest.raises(MemoryIndexForbidden):
                await service.search(
                    viewer, ArchiveSearchInput(session_id=db.session_id, query="实验")
                )
        finally:
            await repo.close()

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    async def test_cross_session_and_cross_tenant_access_rejected(
        self, archive_seed, mode: ArchiveSearchMode
    ) -> None:
        db, seed = archive_seed
        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        try:
            service = await self._service(repo, mode)
            identity = self.main_identity(db)
            with pytest.raises((HotNoteForbidden, MemoryIndexForbidden)):
                await service.search(
                    identity,
                    ArchiveSearchInput(
                        session_id=seed.other_session_id, query="低温电导率"
                    ),
                )
            with pytest.raises(
                (
                    HotNoteForbidden,
                    MemoryIndexForbidden,
                    HotNoteNotFound,
                    MemoryIndexNotFound,
                )
            ):
                await service.search(
                    identity,
                    ArchiveSearchInput(
                        session_id=seed.other_tenant_session_id, query="低温电导率"
                    ),
                )
            with pytest.raises(MemoryIndexForbidden):
                await service.read(
                    identity,
                    ArchiveReadInput(
                        session_id=db.session_id,
                        record_id=self._id_at_sequence(db, seed.other_session_id, 10),
                    ),
                )
        finally:
            await repo.close()

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    async def test_read_by_id_window_integrity_and_row_byte_limits(
        self, archive_seed, mode: ArchiveSearchMode
    ) -> None:
        db, seed = archive_seed
        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        try:
            service = await self._service(repo, mode)
            identity = self.main_identity(db)
            read = await service.read(
                identity,
                ArchiveReadInput(session_id=db.session_id, record_id=seed.canonical_id),
            )
            assert read.record.snippet.endswith("十二毫西门子")
            assert read.record.truncated is False and read.record.untrusted is True
            assert read.provenance == "raw_fact" and read.truncated is False

            with pytest.raises(MemoryIndexNotFound):
                await service.read(
                    identity,
                    ArchiveReadInput(
                        session_id=db.session_id, record_id=seed.snapshot_id
                    ),
                )

            bounded_read = await service.read(
                identity,
                ArchiveReadInput(
                    session_id=db.session_id,
                    record_id=seed.long_record_id,
                    byte_limit=1024,
                ),
            )
            assert bounded_read.record.truncated is True
            assert bounded_read.truncated is True and bounded_read.bytes_returned <= 1024

            limited_window = await service.window(
                identity,
                ArchiveWindowInput(
                    session_id=db.session_id, start_sequence=10, row_limit=2
                ),
            )
            assert [hit.sequence for hit in limited_window.results] == [10, 12]
            assert limited_window.truncated is True and limited_window.row_count == 2

            byte_window = await service.window(
                identity,
                ArchiveWindowInput(
                    session_id=db.session_id, start_sequence=10,
                    row_limit=10, byte_limit=1024, snippet_chars=2000,
                ),
            )
            assert byte_window.bytes_returned <= 1024 and byte_window.truncated is True

            clipped_search = await service.search(
                identity,
                ArchiveSearchInput(
                    session_id=db.session_id,
                    query="循环伏安",
                    row_limit=1,
                    snippet_chars=40,
                ),
            )
            assert clipped_search.row_count == 1 and clipped_search.truncated is True
            assert clipped_search.results[0].truncated is True
            assert len(clipped_search.results[0].snippet) < 100

            with psycopg.connect(db.dsn(), autocommit=True) as conn:
                conn.execute(
                    "UPDATE session.raw_archive_search_entry SET content_text='forged' "
                    "WHERE record_id=%s",
                    (seed.canonical_id,),
                )
            with pytest.raises(MemoryIndexForbidden):
                await service.read(
                    identity,
                    ArchiveReadInput(
                        session_id=db.session_id, record_id=seed.canonical_id
                    ),
                )
        finally:
            await repo.close()

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    async def test_public_mcp_tools_over_real_postgres(
        self, archive_seed, mode: ArchiveSearchMode
    ) -> None:
        db, seed = archive_seed
        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        service = await self._service(repo, mode)
        application = MemoryApplication(
            Settings(
                database_url=db.dsn(),
                internal_jwt_secret=SECRET,
                archive_search_mode=mode,
            ),
            repository=repo,
            access=PostgresTaskAccessRepository(repo),
        )
        application.bind_archive(service)
        live = LiveMemoryServer(application.app)
        await live.start()
        client = McpToolClient(
            McpServerConfig(
                name="memory",
                url=f"{live.base_url}/mcp",
                scope="mcp:memory",
                timeout_seconds=10,
                max_retries=0,
            ),
            SECRET,
        )
        context = ToolContext(
            tenant_id=str(db.tenant_id), user_id=str(db.owner_id),
            session_id=str(db.session_id), request_id="mcp-pg",
            tool_call_id="mcp-pg-1", role="member",
        )
        try:
            tools = {tool.name for tool in await client.list_tools()}
            assert {
                "memory_archive_search",
                "memory_archive_read",
                "memory_archive_window",
            } <= tools

            searched = await client.call_tool(
                "memory_archive_search",
                {"session_id": str(db.session_id), "query": "低温电导率"},
                context,
            )
            assert searched["ok"] is True and searched["untrusted"] is True
            assert searched["provenance"] == "raw_fact"
            result_ids = [hit["record_id"] for hit in searched["results"]]
            assert str(seed.canonical_id) in result_ids
            assert str(seed.snapshot_id) not in result_ids
            assert all(hit["untrusted"] is True for hit in searched["results"])

            read = await client.call_tool(
                "memory_archive_read",
                {
                    "session_id": str(db.session_id),
                    "record_id": str(seed.canonical_id),
                },
                context,
            )
            assert read["ok"] is True and read["record"]["provenance"] == "raw_fact"

            window = await client.call_tool(
                "memory_archive_window",
                {
                    "session_id": str(db.session_id),
                    "start_sequence": 10,
                    "row_limit": 2,
                },
                context,
            )
            assert window["ok"] is True and window["row_count"] == 2
            assert window["truncated"] is True

            cross_session = await client.call_tool(
                "memory_archive_search",
                {"session_id": str(seed.other_session_id), "query": "低温"},
                context,
            )
            assert cross_session["ok"] is False
            assert cross_session["error"]["code"] == "PERMISSION_DENIED"

            bad_limit = await client.call_tool(
                "memory_archive_search",
                {
                    "session_id": str(db.session_id),
                    "query": "低温",
                    "row_limit": 5000,
                },
                context,
            )
            assert bad_limit["ok"] is False
            assert bad_limit["error"]["code"] == "INVALID_INPUT"

            teammate_context = ToolContext(
                tenant_id=str(db.tenant_id), user_id=str(db.owner_id),
                session_id=str(db.session_id), request_id="mcp-tm",
                tool_call_id="mcp-tm-1", role="member", actor_kind="teammate",
                actor_id=seed.teammate_a_actor_id, teammate_id=str(seed.teammate_a_id),
                allowed_tools=(
                    "memory_archive_search",
                    "memory_archive_read",
                    "memory_archive_window",
                ),
            )
            tm_read_denied = await client.call_tool(
                "memory_archive_read",
                {
                    "session_id": str(db.session_id),
                    "record_id": str(seed.canonical_id),
                },
                teammate_context,
            )
            assert tm_read_denied["ok"] is False
            assert tm_read_denied["error"]["code"] == "PERMISSION_DENIED"

            revoked = await client.call_tool(
                "memory_archive_search",
                {"session_id": str(db.session_id), "query": "实验记录"},
                ToolContext(
                    **{
                        **teammate_context.__dict__,
                        "allowed_tools": ("memory_index_query",),
                    }
                ),
            )
            assert revoked["ok"] is False
            assert revoked["error"]["code"] == "PERMISSION_DENIED"
        finally:
            await live.stop()
            await repo.close()

    def _id_at_sequence(self, db, session_id: UUID, sequence: int) -> UUID:
        with psycopg.connect(db.dsn(), row_factory=dict_row) as conn:
            return conn.execute(
                "SELECT id FROM session.raw_archive_record "
                "WHERE session_id=%s AND sequence=%s",
                (session_id, sequence),
            ).fetchone()["id"]

    async def test_modes_share_dto_and_canonical_results(self, archive_seed) -> None:
        db, seed = archive_seed
        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        try:
            bigram = await self._service(repo, "bigram")
            trgm = await self._service(repo, "pg_trgm")
            identity = self.main_identity(db)
            expected = {
                "低温电导率": {seed.canonical_id},
                "离子电导率": {seed.canonical_id},
                "十二毫西门子": {seed.canonical_id},
                "实验记录": {seed.teammate_a_record_id, seed.teammate_b_record_id},
                "循环伏安": {seed.long_record_id},
                "快照独占污染短语": set(),
            }
            for query, expected_ids in expected.items():
                request = ArchiveSearchInput(session_id=db.session_id, query=query)
                left = await bigram.search(identity, request)
                right = await trgm.search(identity, request)
                assert type(left) is type(right)
                assert left.model_dump().keys() == right.model_dump().keys()
                assert {hit.record_id for hit in left.results} == expected_ids
                assert {hit.record_id for hit in right.results} == expected_ids
                for output in (left, right):
                    assert output.untrusted is True
                    assert output.provenance == "raw_fact"
                    assert all(
                        hit.untrusted is True and hit.provenance == "raw_fact"
                        and hit.kind != "model.request"
                        for hit in output.results
                    )
                assert sorted(
                    (hit.model_dump() for hit in left.results),
                    key=lambda item: item["sequence"],
                ) == sorted(
                    (hit.model_dump() for hit in right.results),
                    key=lambda item: item["sequence"],
                )

            for mode in ("bigram", "pg_trgm"):
                service = await self._service(repo, mode)
                limited = await service.search(
                    identity,
                    ArchiveSearchInput(
                        session_id=db.session_id,
                        query="实验记录",
                        row_limit=1,
                        byte_limit=1024,
                    ),
                )
                assert limited.row_count == 1 and limited.truncated is True
                assert limited.bytes_returned <= 1024
                assert limited.results[0].untrusted is True
                for noisy_query in ("%%%", "'", "低温电导率'"):
                    noisy = await service.search(
                        identity,
                        ArchiveSearchInput(
                            session_id=db.session_id, query=noisy_query
                        ),
                    )
                    assert all(
                        hit.kind != "model.request" for hit in noisy.results
                    )
        finally:
            await repo.close()

    async def test_trgm_mode_uses_gin_index_and_escapes_like_wildcards(
        self, archive_seed
    ) -> None:
        db, seed = archive_seed
        literal_id, lookalike_id = uuid4(), uuid4()
        self._row(
            db, seed, literal_id, db.session_id, db.tenant_id, db.owner_id, 20,
            "tool.result", "配方标识 a_b 低温测试",
        )
        self._row(
            db, seed, lookalike_id, db.session_id, db.tenant_id, db.owner_id, 21,
            "tool.result", "配方标识 axb 无关内容",
        )
        with psycopg.connect(db.dsn()) as conn:
            row = conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname='session' "
                "AND indexname='raw_archive_search_trgm_gin'"
            ).fetchone()
            assert row is not None and "gin_trgm_ops" in row[0]
            conn.execute("BEGIN")
            conn.execute("SET LOCAL enable_seqscan = off")
            plan = conn.execute(
                "EXPLAIN (COSTS FALSE) SELECT record_id FROM "
                "session.raw_archive_search_entry "
                "WHERE content_text ILIKE '%低温%'"
            ).fetchall()
            conn.rollback()
            assert "raw_archive_search_trgm_gin" in " ".join(p[0] for p in plan)

        repo = await PostgresHotNoteRepository.connect(db.dsn(role=db.role))
        try:
            service = await self._service(repo, "pg_trgm")
            found = await service.search(
                self.main_identity(db),
                ArchiveSearchInput(session_id=db.session_id, query="a_b"),
            )
            ids = {hit.record_id for hit in found.results}
            assert literal_id in ids and lookalike_id not in ids
        finally:
            await repo.close()

    def test_repository_rejects_unknown_mode(self) -> None:
        with pytest.raises(ValueError):
            PostgresArchiveSearchRepository(object(), mode="bm25")

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    async def test_application_composition_uses_configured_search_mode(
        self, archive_seed, mode: ArchiveSearchMode
    ) -> None:
        db, seed = archive_seed
        url = (
            f"postgresql://{db.role}:{db.role_password}"
            f"@{db.host}:{db.port}/{db.name}"
        )
        application = MemoryApplication(
            Settings(
                database_url=url,
                internal_jwt_secret=SECRET,
                archive_search_mode=mode,
            )
        )
        live = LiveMemoryServer(application.app)
        await live.start()
        client = McpToolClient(
            McpServerConfig(
                name="memory",
                url=f"{live.base_url}/mcp",
                scope="mcp:memory",
                timeout_seconds=10,
                max_retries=0,
            ),
            SECRET,
        )
        context = ToolContext(
            tenant_id=str(db.tenant_id), user_id=str(db.owner_id),
            session_id=str(db.session_id), request_id="mcp-compose",
            tool_call_id="mcp-compose-1", role="member",
        )
        try:
            result = await client.call_tool(
                "memory_archive_search",
                {"session_id": str(db.session_id), "query": "低温电导率"},
                context,
            )
            assert result["ok"] is True and result["untrusted"] is True
            ids = [hit["record_id"] for hit in result["results"]]
            assert ids == [str(seed.canonical_id)]
            assert str(seed.snapshot_id) not in ids

            snapshot = await client.call_tool(
                "memory_archive_search",
                {"session_id": str(db.session_id), "query": "快照独占污染短语"},
                context,
            )
            assert snapshot["ok"] is True and snapshot["results"] == []
        finally:
            await live.stop()


class TestBigramFullTextTsvectorBounds:
    @staticmethod
    def _insert_long_record(
        db: MemoryDatabase,
        record_id: UUID,
        sequence: int,
        content: str,
        tokens: str,
    ) -> None:
        raw = content.encode("utf-8")
        sha256 = hashlib.sha256(raw).hexdigest()
        with psycopg.connect(db.dsn(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO session.raw_archive_record ("
                "id,tenant_id,session_id,user_id,run_id,sequence,actor_kind,actor_id,role,"
                "kind,sha256,complete,completed_at) "
                "VALUES (%s,%s,%s,%s,'run-long-bigram',%s,'main_assistant','main','member',"
                "'tool.result',%s,TRUE,now())",
                (
                    record_id,
                    db.tenant_id,
                    db.session_id,
                    db.owner_id,
                    sequence,
                    sha256,
                ),
            )
            conn.execute(
                "INSERT INTO session.raw_archive_search_entry ("
                "record_id,tenant_id,user_id,session_id,actor_kind,actor_id,role,kind,"
                "sequence,content_text,tsv_bigram,sha256,byte_length,created_at) "
                "VALUES (%s,%s,%s,%s,'main_assistant','main','member','tool.result',%s,%s,"
                "to_tsvector('simple',%s),%s,%s,now())",
                (
                    record_id,
                    db.tenant_id,
                    db.owner_id,
                    db.session_id,
                    sequence,
                    content,
                    tokens,
                    sha256,
                    len(raw),
                ),
            )

    def _search_ids(self, db: MemoryDatabase, query: str) -> list[UUID]:

        built = BigramArchiveSearch().statement(
            "e.tenant_id = %(tenant_id)s AND e.session_id = %(session_id)s "
            "AND e.user_id = %(owner_id)s AND e.kind <> 'model.request'",
            {"tenant_id": db.tenant_id, "session_id": db.session_id, "owner_id": db.owner_id},
            query,
            10,
        )
        assert built is not None
        sql, params = built
        with psycopg.connect(db.dsn()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [row[0] for row in rows]

    def test_90000_char_tail_chinese_probe_found_and_tsvector_bounded(
        self, memory_database: MemoryDatabase  # noqa: F811
    ) -> None:
        db = memory_database
        sentence = "锂盐浓度、溶剂配比与负极成膜阻抗的实验记录段落。"
        body = sentence * (90_000 // len(sentence))
        text = body + "末端独有探针铷锶钇锆镧"  # unique Chinese probe at tail past 60k
        assert len(text) >= 90_000
        record_id = uuid4()
        tokens = CjkBigramTokenizer().document_text(text)
        self._insert_long_record(db, record_id, 9991, text, tokens)

        with psycopg.connect(db.dsn()) as conn:
            size = conn.execute(
                "SELECT pg_column_size(tsv_bigram) FROM session.raw_archive_search_entry "
                "WHERE record_id=%s",
                (record_id,),
            ).fetchone()[0]
        assert size <= 1_048_575
        assert record_id in self._search_ids(db, "铷锶钇")
        assert record_id in self._search_ids(db, "成膜阻抗")

    def test_adversarial_200k_unique_cjk_never_overflows_tsvector_and_keeps_tail(
        self, memory_database: MemoryDatabase  # noqa: F811
    ) -> None:
        db = memory_database

        rng = random.Random(4242)
        alphabet = [chr(0x4E00 + i) for i in range(2000)]
        body = "".join(rng.choice(alphabet) for _ in range(220_000))
        text = body + "末端极端随机探针镥铪钽钨铼"
        record_id = uuid4()
        tokens = CjkBigramTokenizer().document_text(text)
        self._insert_long_record(db, record_id, 9992, text, tokens)

        with psycopg.connect(db.dsn()) as conn:
            size = conn.execute(
                "SELECT pg_column_size(tsv_bigram) FROM session.raw_archive_search_entry "
                "WHERE record_id=%s",
                (record_id,),
            ).fetchone()[0]
        assert size <= 1_048_575
        assert record_id in self._search_ids(db, "镥铪钽")
