from __future__ import annotations

from pathlib import Path
from uuid import UUID

import httpx
import pytest
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from mcp.shared.exceptions import MCPError
from sextans.contracts import (
    CorpusVisibility,
    FetchPassageOutput,
    ListCorporaOutput,
    MCPErrorEnvelope,
    SearchKnowledgeOutput,
    SourceType,
)

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
TENANT_B = UUID("0190f000-0000-7000-8000-0000000000a2")

LITERATURE = """# 高镍三元电解液成膜添加剂研究

## 2 成膜机理

碳酸亚乙烯酯（VC）在正极表面优先氧化并形成致密的正极电解质界面膜，从而抑制电解液持续分解。

氟代碳酸乙烯酯（FEC）在石墨负极表面形成富含 LiF 的 SEI 膜，改善低温循环性能。
"""

PATENT = """# 一种高镍三元锂电池电解液

## 实施例 1

电解液包含 1% 碳酸亚乙烯酯与 2% 氟代碳酸乙烯酯作为成膜添加剂。
"""

INTERNAL = """# 电解液配方内部规范

## 3.2 成膜添加剂

成膜添加剂总添加量控制在 3–8 wt%，其中碳酸亚乙烯酯 1–3 wt%。
"""


class TestKnowledgeMcpServer:
    async def seed_documents(self, repository, embedder, tmp_path: Path) -> None:
        ingest = IngestDocument(
            repository,
            InMemoryObjectStore(),
            KnowledgeParserRegistry.create(),
            Chunker(),
            embedder,
        )
        specs = [
            (
                "lit.md",
                CorpusSpec(name="电解液文献库", source_type=SourceType.LITERATURE),
                DocumentMetadata(
                    title="高镍三元电解液成膜添加剂研究",
                    authors="张伟, 李娜",
                    year=2023,
                    identifier="10.1000/sextans.2023.001",
                    source_url="https://example.org/lit",
                ),
                LITERATURE,
            ),
            (
                "patent.md",
                CorpusSpec(name="电解液专利库", source_type=SourceType.PATENT),
                DocumentMetadata(
                    title="一种高镍三元锂电池电解液",
                    authors="宁德时代新能源科技股份有限公司",
                    year=2022,
                    identifier="CN114123456A",
                ),
                PATENT,
            ),
            (
                "internal.md",
                CorpusSpec(
                    name="内部规范库",
                    source_type=SourceType.INTERNAL_REPORT,
                    visibility=CorpusVisibility.RESTRICTED,
                    allowed_roles=("admin",),
                ),
                DocumentMetadata(
                    title="电解液配方内部规范",
                    authors="研发中心",
                    year=2024,
                    identifier="SOP-EL-001",
                ),
                INTERNAL,
            ),
        ]
        for filename, corpus, metadata, content in specs:
            path = tmp_path / filename
            path.write_text(content, encoding="utf-8")
            await ingest.execute(TENANT_A, corpus, path, metadata)

    def payload(self, result) -> dict:
        assert result.structured_content is not None, result.content
        return result.structured_content

    async def test_tools_list_exposes_knowledge_library_tools(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = await client.list_tools()
        names = {tool.name for tool in tools}
        assert {"list_corpora", "search_knowledge", "fetch_passage"} <= names
        search = next(tool for tool in tools if tool.name == "search_knowledge")
        assert search.description
        assert set(search.input_schema["properties"]) == {
            "query",
            "corpus_ids",
            "source_types",
            "filters",
            "top_k",
        }
        assert search.input_schema["required"] == ["query"]
        fetch = next(tool for tool in tools if tool.name == "fetch_passage")
        assert fetch.input_schema["required"] == ["passage_id"]

    async def test_list_corpora_filters_by_role_and_reports_counts(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="admin")) as client:
            admin_result = await client.call_tool_mcp("list_corpora", {})
        admin = ListCorporaOutput.model_validate(self.payload(admin_result))
        assert admin.ok is True
        assert admin.schema_version == "1"
        assert admin.total == 3
        assert {corpus.name for corpus in admin.corpora} == {
            "电解液文献库",
            "电解液专利库",
            "内部规范库",
        }
        assert all(corpus.document_count == 1 for corpus in admin.corpora)

        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            member_result = await client.call_tool_mcp("list_corpora", {})
        member = ListCorporaOutput.model_validate(self.payload(member_result))
        assert {corpus.name for corpus in member.corpora} == {"电解液文献库", "电解液专利库"}

    async def test_search_knowledge_returns_evidence_cards_with_locators(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            result = await client.call_tool_mcp(
                "search_knowledge", {"query": "碳酸亚乙烯酯 成膜", "top_k": 5}
            )
        assert result.is_error is False
        output = SearchKnowledgeOutput.model_validate(self.payload(result))
        assert output.ok is True
        assert output.schema_version == "1"
        assert output.query == "碳酸亚乙烯酯 成膜"
        assert output.passages
        assert output.total == len(output.passages)
        assert "文献依据" in output.summary
        top = output.passages[0]
        assert top.source_type in {SourceType.LITERATURE, SourceType.PATENT}
        assert top.title
        assert top.authors_or_assignee
        assert top.year in {2022, 2023}
        assert top.identifier
        assert top.locator.section
        assert top.excerpt
        assert 0.0 < top.score <= 1.0
        assert top.url in {None, "https://example.org/lit"}

    async def test_search_knowledge_filters_by_source_type_and_corpus(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="admin")) as client:
            corpora = ListCorporaOutput.model_validate(
                self.payload(await client.call_tool_mcp("list_corpora", {}))
            )
            patent_corpus = next(c for c in corpora.corpora if c.name == "电解液专利库")
            by_type = await client.call_tool_mcp(
                "search_knowledge",
                {"query": "碳酸亚乙烯酯 成膜添加剂", "source_types": ["patent"]},
            )
            by_corpus = await client.call_tool_mcp(
                "search_knowledge",
                {
                    "query": "碳酸亚乙烯酯 成膜添加剂",
                    "corpus_ids": [patent_corpus.corpus_id],
                },
            )
            by_filter = await client.call_tool_mcp(
                "search_knowledge",
                {
                    "query": "碳酸亚乙烯酯 成膜添加剂",
                    "filters": {"year_min": 2024},
                },
            )
        typed = SearchKnowledgeOutput.model_validate(self.payload(by_type))
        assert typed.passages and {card.source_type for card in typed.passages} == {
            SourceType.PATENT
        }
        scoped = SearchKnowledgeOutput.model_validate(self.payload(by_corpus))
        assert scoped.passages and {card.corpus_id for card in scoped.passages} == {
            patent_corpus.corpus_id
        }
        filtered = SearchKnowledgeOutput.model_validate(self.payload(by_filter))
        assert filtered.passages and {card.year for card in filtered.passages} == {2024}

    async def test_search_knowledge_no_results_is_not_an_error(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            result = await client.call_tool_mcp("search_knowledge", {"query": "完全不存在的主题"})
        assert result.is_error is False
        output = SearchKnowledgeOutput.model_validate(self.payload(result))
        assert output.ok is True
        assert output.passages == []
        assert output.total == 0
        assert "未找到" in output.summary

    async def test_search_knowledge_invalid_input_returns_error_envelope(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            for args in (
                {"query": ""},
                {"query": "成膜", "top_k": 0},
                {"query": "成膜", "filters": {"unknown_filter": 1}},
                {"query": "成膜", "source_types": ["blog"]},
                {"query": "成膜", "corpus_ids": ["not-a-uuid"]},
                {"query": "成膜", "filters": {"year_min": 2024, "year_max": 2020}},
            ):
                result = await client.call_tool_mcp("search_knowledge", args)
                assert result.is_error is False, args
                envelope = MCPErrorEnvelope.model_validate(self.payload(result))
                assert envelope.ok is False
                assert envelope.error.code == "INVALID_INPUT"
                assert envelope.error.retryable is False
                assert envelope.error.message

    async def test_fetch_passage_found_not_found_and_invalid(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            search = await client.call_tool_mcp(
                "search_knowledge", {"query": "碳酸亚乙烯酯 成膜", "top_k": 3}
            )
            passage_id = (
                SearchKnowledgeOutput.model_validate(self.payload(search)).passages[0].passage_id
            )
            found = await client.call_tool_mcp("fetch_passage", {"passage_id": passage_id})
            missing = await client.call_tool_mcp(
                "fetch_passage", {"passage_id": "0190f000-0000-7000-8000-00000000ffff"}
            )
            invalid = await client.call_tool_mcp("fetch_passage", {"passage_id": "  "})
        parsed = FetchPassageOutput.model_validate(self.payload(found))
        assert parsed.ok is True
        assert parsed.passage.passage_id == passage_id
        assert parsed.passage.content
        assert parsed.passage.locator.section
        assert parsed.summary

        not_found = MCPErrorEnvelope.model_validate(self.payload(missing))
        assert not_found.error.code == "NOT_FOUND"
        assert not_found.error.retryable is False
        invalid_envelope = MCPErrorEnvelope.model_validate(self.payload(invalid))
        assert invalid_envelope.error.code == "INVALID_INPUT"

    async def test_tenant_isolation_uses_jwt_tenant(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="admin")) as client:
            search = await client.call_tool_mcp(
                "search_knowledge", {"query": "碳酸亚乙烯酯 成膜", "top_k": 3}
            )
            passage_id = (
                SearchKnowledgeOutput.model_validate(self.payload(search)).passages[0].passage_id
            )
        async with open_client(mcp_server.base_url, issue_token(TENANT_B, role="admin")) as client:
            corpora = ListCorporaOutput.model_validate(
                self.payload(await client.call_tool_mcp("list_corpora", {}))
            )
            result = await client.call_tool_mcp("search_knowledge", {"query": "碳酸亚乙烯酯 成膜"})
            fetched = await client.call_tool_mcp("fetch_passage", {"passage_id": passage_id})
        assert corpora.corpora == []
        assert SearchKnowledgeOutput.model_validate(self.payload(result)).passages == []
        assert MCPErrorEnvelope.model_validate(self.payload(fetched)).error.code == "NOT_FOUND"

    async def test_corpus_acl_restricted_by_role_cannot_be_bypassed(
        self, mcp_server, repository, embedder, tmp_path, issue_token, open_client
    ) -> None:
        await self.seed_documents(repository, embedder, tmp_path)
        async with open_client(mcp_server.base_url, issue_token(role="admin")) as client:
            admin_search = await client.call_tool_mcp(
                "search_knowledge",
                {"query": "成膜添加剂 总添加量", "source_types": ["internal_report"]},
            )
            passage_id = (
                SearchKnowledgeOutput.model_validate(self.payload(admin_search))
                .passages[0]
                .passage_id
            )
        async with open_client(mcp_server.base_url, issue_token(role="member")) as client:
            member_search = await client.call_tool_mcp(
                "search_knowledge",
                {"query": "成膜添加剂 总添加量", "source_types": ["internal_report"]},
            )
            member_fetch = await client.call_tool_mcp("fetch_passage", {"passage_id": passage_id})
        assert SearchKnowledgeOutput.model_validate(self.payload(member_search)).passages == []
        assert MCPErrorEnvelope.model_validate(self.payload(member_fetch)).error.code == "NOT_FOUND"

    async def test_missing_or_invalid_token_is_rejected(
        self, mcp_server, issue_token, open_client
    ) -> None:
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, None) as client:
                await client.list_tools()
        wrong_scope = issue_token(scope="runtime:run")
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, wrong_scope) as client:
                await client.list_tools()
        expired = issue_token(ttl_seconds=-10)
        with pytest.raises(MCPError):
            async with open_client(mcp_server.base_url, expired) as client:
                await client.list_tools()

    async def test_health_and_ready_endpoints(self, mcp_server) -> None:
        async with httpx.AsyncClient(base_url=mcp_server.base_url) as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert ready.status_code == 200
        assert ready.json()["checks"]["postgres"] == "ok"
