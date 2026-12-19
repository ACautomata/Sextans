from __future__ import annotations

import re
from pathlib import Path

from knowledge.application.knowledge.model import InvalidKnowledgeSource, Locator
from knowledge.application.knowledge.parser import ParsedBlock, ParsedDocument

HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


class MarkdownDocumentParser:
    """Markdown parser: headings become sections, paragraphs and list items become blocks."""

    def supports(self, suffix: str) -> bool:
        return suffix in {"md", "markdown"}

    def parse(self, path: Path) -> ParsedDocument:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise InvalidKnowledgeSource(f"无法读取 Markdown 文件：{exc}") from exc
        blocks: list[ParsedBlock] = []
        section: str | None = None
        title: str | None = None
        paragraph_index = 0
        buffer: list[str] = []

        def flush_buffer() -> None:
            nonlocal paragraph_index
            if not buffer:
                return
            paragraph_index += 1
            blocks.append(
                ParsedBlock(
                    text=" ".join(buffer).strip(),
                    locator=Locator(section=section, paragraph=paragraph_index),
                )
            )
            buffer.clear()

        for line in text.splitlines():
            stripped = line.strip()
            heading = HEADING.match(stripped)
            if heading:
                flush_buffer()
                heading_text = heading.group(2).strip()
                if title is None and len(heading.group(1)) == 1:
                    title = heading_text
                section = heading_text[:120]
                paragraph_index += 1
                blocks.append(
                    ParsedBlock(
                        text=heading_text,
                        locator=Locator(section=section, paragraph=paragraph_index),
                        kind="heading",
                    )
                )
                continue
            if not stripped:
                flush_buffer()
                continue
            if LIST_ITEM.match(stripped):
                flush_buffer()
                paragraph_index += 1
                blocks.append(
                    ParsedBlock(
                        text=LIST_ITEM.sub("", stripped),
                        locator=Locator(section=section, paragraph=paragraph_index),
                    )
                )
                continue
            buffer.append(stripped)
        flush_buffer()
        return ParsedDocument(
            title=title or path.stem,
            blocks=tuple(blocks),
            metadata={"parser": "markdown"},
        )
