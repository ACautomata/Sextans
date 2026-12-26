from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pymupdf
import pytest
from docx import Document
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.adapter.storage.memory import InMemoryObjectStore
from knowledge.application.knowledge.chunker import Chunker
from knowledge.application.knowledge.ingest import (
    ArchiveDocument,
    CorpusSpec,
    DocumentMetadata,
    IngestDocument,
)
from knowledge.application.knowledge.model import InvalidKnowledgeSource, PassageNotFound
from knowledge.application.knowledge.retriever import RetrievalEngine, RetrievalOptions
from knowledge.application.knowledge.use_case import FetchPassage, SearchKnowledge
from knowledge.worker.ingest_worker import IngestWorker
from openpyxl import Workbook
from sextans.contracts import CorpusVisibility, SourceType

TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")

LONG_MARKDOWN = "# 高镍三元电解液成膜添加剂\n\n" + "\n\n".join(
    f"## {index} 小节\n\n"
    + "".join(
        f"第{index}节第{sentence}句：碳酸亚乙烯酯在正极表面优先氧化并形成致密的正极电解质界面膜，"
        "从而抑制电解液持续分解，提升高镍三元电池的循环寿命。"
        for sentence in range(1, 6)
    )
    for index in range(1, 5)
)


class TestKnowledgeIngest:
    def build_ingest(self, repository, embedder, store=None):
        return IngestDocument(
            repository,
            store or InMemoryObjectStore(),
            KnowledgeParserRegistry.create(),
            Chunker(),
            embedder,
        )

    async def test_import_markdown_html_docx_xlsx_and_pdf(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        md = tmp_path / "a.md"
        md.write_text(LONG_MARKDOWN, encoding="utf-8")
        html = tmp_path / "b.html"
        html.write_text(
            "<html><head><title>电解液专利</title></head><body><h1>实施例</h1>"
            "<p>碳酸亚乙烯酯作为成膜添加剂用于高镍三元电解液。</p></body></html>",
            encoding="utf-8",
        )
        docx_path = tmp_path / "c.docx"
        document = Document()
        document.add_heading("内部规范", level=1)
        document.add_paragraph("VC 添加量为 1–3 wt%，FEC 添加量为 2–5 wt%。")
        document.save(str(docx_path))
        xlsx_path = tmp_path / "d.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "配方表"
        sheet.append(["配方编号", "添加剂", "用量"])
        sheet.append(["F-001", "VC", "2 wt%"])
        workbook.save(str(xlsx_path))
        pdf_path = tmp_path / "e.pdf"
        pdf = pymupdf.open()
        page = pdf.new_page()
        page.insert_text((72, 72), "1 Introduction", fontsize=14)
        page.insert_text((72, 100), "Vinylene carbonate forms a dense SEI film.", fontsize=11)
        pdf.save(str(pdf_path))
        pdf.close()

        store = InMemoryObjectStore()
        ingest = self.build_ingest(repository, embedder, store)
        corpus = CorpusSpec(name="综合语料", source_type=SourceType.LITERATURE)
        results = [
            await ingest.execute(TENANT_A, corpus, path, DocumentMetadata(title=path.stem))
            for path in (md, html, docx_path, xlsx_path, pdf_path)
        ]
        assert [result.status for result in results] == ["indexed"] * 5
        assert all(result.chunks >= 1 for result in results)
        corpora = await repository.list_corpora(TENANT_A, "member")
        assert corpora[0].document_count == 5

    async def test_import_is_idempotent_by_file_hash(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        path = tmp_path / "doc.md"
        path.write_text(LONG_MARKDOWN, encoding="utf-8")
        ingest = self.build_ingest(repository, embedder)
        corpus = CorpusSpec(name="文献库", source_type=SourceType.LITERATURE)
        first = await ingest.execute(TENANT_A, corpus, path, DocumentMetadata(title="成膜添加剂"))
        second = await ingest.execute(TENANT_A, corpus, path, DocumentMetadata(title="成膜添加剂"))
        assert first.status == "indexed"
        assert second.status == "skipped"
        assert second.reason == "duplicate"
        assert second.document.id == first.document.id
        assert (await repository.list_corpora(TENANT_A, "member"))[0].document_count == 1

    async def test_new_version_archives_previous_version(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        first_path = tmp_path / "v1.md"
        first_path.write_text(LONG_MARKDOWN, encoding="utf-8")
        second_path = tmp_path / "v2.md"
        second_path.write_text(
            LONG_MARKDOWN + "\n\n## 5 修订\n\n新增 FEC 复配方案。", encoding="utf-8"
        )
        ingest = self.build_ingest(repository, embedder)
        corpus = CorpusSpec(name="内部规范", source_type=SourceType.INTERNAL_REPORT)
        metadata = DocumentMetadata(title="内部规范", identifier="SOP-EL-001")
        first = await ingest.execute(TENANT_A, corpus, first_path, metadata)
        second = await ingest.execute(TENANT_A, corpus, second_path, metadata)
        assert first.document.version == 1
        assert second.document.version == 2
        old = await repository.get_document(TENANT_A, first.document.id)
        assert old is not None and old.status == "archived"
        assert (await repository.list_corpora(TENANT_A, "member"))[0].document_count == 1
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        output = await SearchKnowledge(repository, engine).execute(
            TENANT_A, "member", "FEC 复配方案"
        )
        assert output.passages
        assert all(card.passage_id for card in output.passages)
        assert {card.title for card in output.passages} == {"内部规范"}
        assert all(card.identifier == "SOP-EL-001" for card in output.passages)

    async def test_archive_document_removes_it_from_retrieval(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        path = tmp_path / "doc.md"
        path.write_text(LONG_MARKDOWN, encoding="utf-8")
        ingest = self.build_ingest(repository, embedder)
        corpus = CorpusSpec(name="文献库", source_type=SourceType.LITERATURE)
        result = await ingest.execute(
            TENANT_A, corpus, path, DocumentMetadata(title="成膜添加剂", identifier="10.1/x")
        )
        engine = RetrievalEngine(
            repository, embedder, options=RetrievalOptions(fallback_enabled=False)
        )
        before = await SearchKnowledge(repository, engine).execute(TENANT_A, "member", "成膜添加剂")
        assert before.passages

        archived = await ArchiveDocument(repository).execute(
            TENANT_A, identifier="10.1/x", corpus_name="文献库"
        )
        assert archived.archived == 1
        after = await SearchKnowledge(repository, engine).execute(TENANT_A, "member", "成膜添加剂")
        assert after.passages == []
        assert (await repository.list_corpora(TENANT_A, "member"))[0].document_count == 0
        passage_id = before.passages[0].passage_id

        with pytest.raises(PassageNotFound):
            await FetchPassage(repository).execute(TENANT_A, "member", passage_id)
        assert result.document.id

    async def test_deferred_import_is_indexed_by_worker(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        path = tmp_path / "doc.md"
        path.write_text(LONG_MARKDOWN, encoding="utf-8")
        store = InMemoryObjectStore()
        ingest = self.build_ingest(repository, embedder, store)
        corpus = CorpusSpec(name="文献库", source_type=SourceType.LITERATURE)
        pending = await ingest.execute(
            TENANT_A, corpus, path, DocumentMetadata(title="成膜添加剂"), process_now=False
        )
        assert pending.status == "pending"
        assert pending.document.status == "pending"
        assert (await repository.list_corpora(TENANT_A, "member"))[0].document_count == 0

        worker = IngestWorker(
            repository, store, KnowledgeParserRegistry.create(), Chunker(), embedder
        )
        processed = await worker.process_once()
        assert processed == 1
        document = await repository.get_document(TENANT_A, pending.document.id)
        assert document is not None and document.status == "indexed"
        assert document.metadata["chunk_count"] >= 1
        assert (await repository.list_corpora(TENANT_A, "member"))[0].document_count == 1

    async def test_failed_parse_marks_document_failed(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"not a real pdf")
        ingest = self.build_ingest(repository, embedder)
        corpus = CorpusSpec(name="文献库", source_type=SourceType.LITERATURE)
        with pytest.raises(InvalidKnowledgeSource):
            await ingest.execute(TENANT_A, corpus, path, DocumentMetadata(title="损坏文档"))
        corpus_id = (await repository.list_corpora(TENANT_A, "member"))[0].id
        documents = await repository.find_documents_by_identity(
            TENANT_A, corpus_id, None, "损坏文档"
        )
        assert len(documents) == 1
        assert documents[0].status == "failed"
        assert "error" in documents[0].metadata

    async def test_restricted_corpus_keeps_acl_metadata(
        self, repository, embedder, tmp_path: Path
    ) -> None:
        path = tmp_path / "doc.md"
        path.write_text(LONG_MARKDOWN, encoding="utf-8")
        ingest = self.build_ingest(repository, embedder)
        corpus = CorpusSpec(
            name="受限规范",
            source_type=SourceType.INTERNAL_REPORT,
            visibility=CorpusVisibility.RESTRICTED,
            allowed_roles=("admin",),
        )
        await ingest.execute(TENANT_A, corpus, path, DocumentMetadata(title="受限文档"))
        corpora = await repository.list_corpora(TENANT_A, "admin")
        assert corpora[0].visibility is CorpusVisibility.RESTRICTED
        assert corpora[0].allowed_roles == ("admin",)
        assert await repository.list_corpora(TENANT_A, "member") == []
