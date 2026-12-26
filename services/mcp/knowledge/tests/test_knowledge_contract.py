from __future__ import annotations

from pathlib import Path
from uuid import UUID

from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from sextans.contracts import (
    SCHEMA_VERSION,
    FetchPassageInput,
    FetchPassageOutput,
    ListCorporaOutput,
    MCPErrorEnvelope,
    SearchKnowledgeInput,
    SearchKnowledgeOutput,
    SourceType,
)

TENANT = UUID("0190f000-0000-7000-8000-0000000000a1")

DOCUMENT = """# 成膜添加剂研究

## 2 成膜机理

碳酸亚乙烯酯在正极表面优先氧化形成致密界面膜。
"""


class TestKnowledgeContract:
    async def test_tool_input_schemas_match_contract_models(
        self, mcp_server, issue_token, open_client
    ) -> None:
        async with open_client(mcp_server.base_url, issue_token()) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        expectations = {
            "search_knowledge": SearchKnowledgeInput,
            "fetch_passage": FetchPassageInput,
        }
        for name, model in expectations.items():
            schema = tools[name].input_schema
            contract = model.model_json_schema()
            assert set(schema["properties"]) == set(contract["properties"]), name
            assert set(schema.get("required", [])) == set(contract.get("required", [])), name
        assert tools["list_corpora"].input_schema.get("properties", {}) == {}

    async def test_tool_outputs_validate_against_contracts(
        self, mcp_server, repository, embedder, tmp_path: Path, issue_token, open_client
    ) -> None:
        path = tmp_path / "doc.md"
        path.write_text(DOCUMENT, encoding="utf-8")
        await IngestDocument(
            repository,
            InMemoryObjectStore(),
            KnowledgeParserRegistry.create(),
            Chunker(),
            embedder,
        ).execute(
            TENANT,
            CorpusSpec(name="文献库", source_type=SourceType.LITERATURE),
            path,
            DocumentMetadata(title="成膜添加剂研究", identifier="10.1/contract"),
        )
        async with open_client(mcp_server.base_url, issue_token()) as client:
            corpora = ListCorporaOutput.model_validate(
                (await client.call_tool_mcp("list_corpora", {})).structured_content
            )
            assert corpora.schema_version == SCHEMA_VERSION
            search = SearchKnowledgeOutput.model_validate(
                (
                    await client.call_tool_mcp("search_knowledge", {"query": "碳酸亚乙烯酯"})
                ).structured_content
            )
            assert search.schema_version == SCHEMA_VERSION
            assert search.passages[0].identifier == "10.1/contract"
            fetched = FetchPassageOutput.model_validate(
                (
                    await client.call_tool_mcp(
                        "fetch_passage", {"passage_id": search.passages[0].passage_id}
                    )
                ).structured_content
            )
            assert fetched.schema_version == SCHEMA_VERSION
            missing = MCPErrorEnvelope.model_validate(
                (
                    await client.call_tool_mcp(
                        "fetch_passage", {"passage_id": "0190f000-0000-7000-8000-00000000ffff"}
                    )
                ).structured_content
            )
            assert missing.ok is False
            invalid = MCPErrorEnvelope.model_validate(
                (await client.call_tool_mcp("search_knowledge", {"query": ""})).structured_content
            )
            assert invalid.error.code == "INVALID_INPUT"
