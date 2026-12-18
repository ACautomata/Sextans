from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

from knowledge.application.knowledge.model import InvalidKnowledgeSource, Locator
from knowledge.application.knowledge.parser import ParsedBlock, ParsedDocument

BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "td", "th"}
HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


class HtmlTextExtractor(HTMLParser):
    """Collects heading and paragraph text from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str]] = []
        self.title: str | None = None
        self._tag: str | None = None
        self._buffer: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self._in_title = True
            self._buffer = []
        elif tag in {"script", "style"}:
            self._tag = "skip"
            self._buffer = []
        elif tag in BLOCK_TAGS:
            self._flush()
            self._tag = tag
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.title = " ".join("".join(self._buffer).split()) or None
            self._in_title = False
            self._buffer = []
        elif tag in {"script", "style"} and self._tag == "skip":
            self._tag = None
            self._buffer = []
        elif tag == self._tag:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._in_title or self._tag is not None:
            self._buffer.append(data)

    def _flush(self) -> None:
        if self._tag is not None and self._tag != "skip":
            text = " ".join("".join(self._buffer).split())
            if text:
                self.items.append((self._tag, text))
        self._tag = None
        self._buffer = []


class HtmlDocumentParser:
    """HTML parser using the standard library; headings become sections."""

    def supports(self, suffix: str) -> bool:
        return suffix in {"html", "htm"}

    def parse(self, path: Path) -> ParsedDocument:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise InvalidKnowledgeSource(f"无法读取 HTML 文件：{exc}") from exc
        extractor = HtmlTextExtractor()
        extractor.feed(text)
        extractor.close()
        blocks: list[ParsedBlock] = []
        section: str | None = None
        title = extractor.title
        for paragraph_index, (tag, content) in enumerate(extractor.items, start=1):
            if tag in HEADING_TAGS:
                section = content[:120]
                if title is None and tag == "h1":
                    title = content
                blocks.append(
                    ParsedBlock(
                        text=content,
                        locator=Locator(section=section, paragraph=paragraph_index),
                        kind="heading",
                    )
                )
            else:
                blocks.append(
                    ParsedBlock(
                        text=content,
                        locator=Locator(section=section, paragraph=paragraph_index),
                    )
                )
        return ParsedDocument(
            title=title or path.stem,
            blocks=tuple(blocks),
            metadata={"parser": "html"},
        )
