from __future__ import annotations

from pathlib import Path

from docx import Document as DocxDocument

from knowledge.application.knowledge.model import InvalidKnowledgeSource, Locator
from knowledge.application.knowledge.parser import ParsedBlock, ParsedDocument


class DocxDocumentParser:
    """Word (.docx) parser using python-docx; headings become sections, tables become rows."""

    def supports(self, suffix: str) -> bool:
        return suffix == "docx"

    def parse(self, path: Path) -> ParsedDocument:
        try:
            document = DocxDocument(str(path))
        except Exception as exc:
            raise InvalidKnowledgeSource(f"无法读取 Word 文件：{exc}") from exc
        blocks: list[ParsedBlock] = []
        section: str | None = None
        paragraph_index = 0
        title = (document.core_properties.title or "").strip() or None
        for paragraph in document.paragraphs:
            text = paragraph.text.strip()
            if not text:
                continue
            paragraph_index += 1
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            if self._is_heading(style):
                section = text[:120]
                if title is None and style.strip().lower() in {"heading 1", "标题 1"}:
                    title = text
                blocks.append(
                    ParsedBlock(
                        text=text,
                        locator=Locator(section=section, paragraph=paragraph_index),
                        kind="heading",
                    )
                )
            else:
                blocks.append(
                    ParsedBlock(
                        text=text,
                        locator=Locator(section=section, paragraph=paragraph_index),
                    )
                )
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if not cells:
                    continue
                paragraph_index += 1
                blocks.append(
                    ParsedBlock(
                        text=" | ".join(cells),
                        locator=Locator(section=section, paragraph=paragraph_index),
                        kind="table_row",
                    )
                )
        return ParsedDocument(
            title=title,
            blocks=tuple(blocks),
            metadata={"paragraph_count": paragraph_index, "parser": "python-docx"},
        )

    @staticmethod
    def _is_heading(style: str) -> bool:
        lowered = style.strip().lower()
        return lowered.startswith("heading") or style.strip().startswith("标题")
