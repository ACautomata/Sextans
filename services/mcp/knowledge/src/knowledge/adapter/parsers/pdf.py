from __future__ import annotations

import re
from pathlib import Path

import pymupdf

from knowledge.application.knowledge.model import (
    InvalidKnowledgeSource,
    Locator,
    ScannedDocumentUnsupported,
)
from knowledge.application.knowledge.parser import ParsedBlock, ParsedDocument

HEADING_PATTERN = re.compile(
    r"^(?:第[一二三四五六七八九十百\d]+[章节部分]|\d+(?:\.\d+)*[\.、]?\s+\S.{0,40})$"
)


class PdfDocumentParser:
    """Text-layer PDF parser using PyMuPDF; scanned PDFs raise ScannedDocumentUnsupported."""

    def supports(self, suffix: str) -> bool:
        return suffix == "pdf"

    def parse(self, path: Path) -> ParsedDocument:
        try:
            document = pymupdf.open(path)
        except Exception as exc:
            raise InvalidKnowledgeSource(f"无法读取 PDF 文件：{exc}") from exc
        try:
            blocks: list[ParsedBlock] = []
            section: str | None = None
            for page_index in range(document.page_count):
                page = document.load_page(page_index)
                text = page.get_text("text")
                paragraph_lines: list[str] = []
                for raw_line in text.splitlines():
                    line = raw_line.strip()
                    if not line:
                        self._flush_paragraph(
                            blocks, paragraph_lines, page_index + 1, section
                        )
                        continue
                    if self._looks_like_heading(line):
                        self._flush_paragraph(
                            blocks, paragraph_lines, page_index + 1, section
                        )
                        section = line[:120]
                        blocks.append(
                            ParsedBlock(
                                text=line,
                                locator=Locator(page=page_index + 1, section=section),
                                kind="heading",
                            )
                        )
                        continue
                    paragraph_lines.append(line)
                self._flush_paragraph(blocks, paragraph_lines, page_index + 1, section)
            metadata = document.metadata or {}
            title = (metadata.get("title") or "").strip() or None
            page_count = document.page_count
        finally:
            document.close()
        if not any(block.text.strip() for block in blocks):
            raise ScannedDocumentUnsupported("该 PDF 没有可提取的文本（扫描件 OCR 暂不支持）")
        return ParsedDocument(
            title=title,
            blocks=tuple(blocks),
            metadata={"page_count": page_count, "parser": "pymupdf"},
        )

    @staticmethod
    def _flush_paragraph(
        blocks: list[ParsedBlock],
        lines: list[str],
        page: int,
        section: str | None,
    ) -> None:
        if not lines:
            return
        paragraph = " ".join(lines)
        lines.clear()
        blocks.append(
            ParsedBlock(text=paragraph, locator=Locator(page=page, section=section))
        )

    @staticmethod
    def _looks_like_heading(paragraph: str) -> bool:
        if len(paragraph) > 60 or "\n" in paragraph:
            return False
        if HEADING_PATTERN.match(paragraph):
            return True
        return not paragraph.endswith(("。", ".", "；", ";", "，", ",", "：", ":"))
