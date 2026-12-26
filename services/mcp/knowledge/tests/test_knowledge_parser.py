from __future__ import annotations

from pathlib import Path

import pymupdf
import pytest
from docx import Document
from knowledge.adapter.parsers.registry import KnowledgeParserRegistry
from knowledge.application.knowledge.model import (
    InvalidKnowledgeSource,
    ScannedDocumentUnsupported,
)
from openpyxl import Workbook


class TestKnowledgeParser:
    def registry(self):
        return KnowledgeParserRegistry.create()

    def test_markdown_parser_preserves_sections_and_paragraphs(self, tmp_path: Path) -> None:
        path = tmp_path / "notes.md"
        path.write_text(
            "# 电解液成膜添加剂\n\n"
            "碳酸亚乙烯酯（VC）在正极表面优先氧化。\n\n"
            "## 2 成膜机理\n\n"
            "- 添加剂先于溶剂氧化\n"
            "- 形成致密 CEI 膜\n",
            encoding="utf-8",
        )
        parsed = self.registry().parse(path)
        assert parsed.title == "电解液成膜添加剂"
        assert parsed.metadata["parser"] == "markdown"
        texts = [block.text for block in parsed.blocks]
        assert "碳酸亚乙烯酯（VC）在正极表面优先氧化。" in texts
        assert "添加剂先于溶剂氧化" in texts
        section_blocks = [block for block in parsed.blocks if block.locator.section == "2 成膜机理"]
        assert len(section_blocks) == 3
        assert all(block.locator.paragraph is not None for block in parsed.blocks)

    def test_html_parser_skips_scripts_and_tracks_headings(self, tmp_path: Path) -> None:
        path = tmp_path / "page.html"
        path.write_text(
            "<html><head><title>电解液专利</title><script>var x = 1;</script></head>"
            "<body><h1>技术领域</h1><p>本发明涉及锂电池电解液。</p>"
            "<h2>实施例 1</h2><p>加入 1% VC 与 2% FEC。</p></body></html>",
            encoding="utf-8",
        )
        parsed = self.registry().parse(path)
        assert parsed.title == "电解液专利"
        texts = [block.text for block in parsed.blocks]
        assert all("var x" not in text for text in texts)
        assert "本发明涉及锂电池电解液。" in texts
        example = [
            block
            for block in parsed.blocks
            if block.locator.section == "实施例 1" and block.kind != "heading"
        ]
        assert example and example[0].text == "加入 1% VC 与 2% FEC。"

    def test_docx_parser_reads_headings_paragraphs_and_tables(self, tmp_path: Path) -> None:
        path = tmp_path / "report.docx"
        document = Document()
        document.add_heading("电解液配方内部规范", level=1)
        document.add_paragraph("本规范适用于高镍三元电解液。")
        document.add_heading("3.2 成膜添加剂", level=2)
        document.add_paragraph("VC 添加量为 1–3 wt%。")
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "添加剂"
        table.cell(0, 1).text = "用量"
        table.cell(1, 0).text = "VC"
        table.cell(1, 1).text = "1–3 wt%"
        document.save(str(path))

        parsed = self.registry().parse(path)
        assert parsed.title == "电解液配方内部规范"
        assert parsed.metadata["parser"] == "python-docx"
        texts = [block.text for block in parsed.blocks]
        assert "本规范适用于高镍三元电解液。" in texts
        assert "VC 添加量为 1–3 wt%。" in texts
        assert "VC | 1–3 wt%" in texts
        additive_blocks = [
            block for block in parsed.blocks if block.locator.section == "3.2 成膜添加剂"
        ]
        assert additive_blocks and additive_blocks[0].locator.paragraph is not None

    def test_xlsx_parser_reads_rows_with_sheet_and_row_locators(self, tmp_path: Path) -> None:
        path = tmp_path / "formula.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "配方表"
        sheet.append(["配方编号", "溶剂", "添加剂", "用量"])
        sheet.append(["F-001", "EC/DMC", "VC", "2 wt%"])
        sheet.append(["F-002", "EC/EMC", "FEC", "5 wt%"])
        workbook.save(str(path))

        parsed = self.registry().parse(path)
        assert parsed.metadata["sheets"] == ["配方表"]
        rows = [block for block in parsed.blocks if block.kind == "table_row"]
        assert len(rows) == 2
        assert rows[0].text == "配方编号: F-001; 溶剂: EC/DMC; 添加剂: VC; 用量: 2 wt%"
        assert rows[0].locator.sheet == "配方表"
        assert rows[0].locator.row_start == 2
        assert rows[0].locator.section == "配方表"

    def test_pdf_parser_reads_text_pages_and_locators(self, tmp_path: Path) -> None:
        path = tmp_path / "paper.pdf"
        document = pymupdf.open()
        page_one = document.new_page()
        page_one.insert_text((72, 72), "1 Introduction", fontsize=14)
        page_one.insert_text(
            (72, 100), "Vinylene carbonate forms a dense SEI film on graphite.", fontsize=11
        )
        page_two = document.new_page()
        page_two.insert_text((72, 72), "2 Results", fontsize=14)
        page_two.insert_text((72, 100), "Adding 2 wt% VC improves cycling stability.", fontsize=11)
        document.set_metadata({"title": "SEI Additive Study"})
        document.save(str(path))
        document.close()

        parsed = self.registry().parse(path)
        assert parsed.title == "SEI Additive Study"
        assert parsed.metadata["page_count"] == 2
        pages = {block.locator.page for block in parsed.blocks}
        assert pages == {1, 2}
        assert any("Vinylene carbonate" in block.text for block in parsed.blocks)
        assert any(block.locator.section == "2 Results" for block in parsed.blocks)

    def test_scanned_pdf_without_text_raises_ocr_unsupported(self, tmp_path: Path) -> None:
        path = tmp_path / "scan.pdf"
        document = pymupdf.open()
        document.new_page()
        document.save(str(path))
        document.close()
        with pytest.raises(ScannedDocumentUnsupported):
            self.registry().parse(path)

    def test_unsupported_format_and_missing_file_raise_invalid_source(self, tmp_path: Path) -> None:
        unknown = tmp_path / "data.bin"
        unknown.write_bytes(b"\x00\x01")
        with pytest.raises(InvalidKnowledgeSource):
            self.registry().parse(unknown)
        with pytest.raises(InvalidKnowledgeSource):
            self.registry().parse(tmp_path / "missing.md")
