from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from knowledge.application.knowledge.model import InvalidKnowledgeSource, Locator


@dataclass(frozen=True)
class ParsedBlock:
    """One structural unit of a parsed document (heading, paragraph, table row)."""

    text: str
    locator: Locator
    kind: str = "paragraph"


@dataclass(frozen=True)
class ParsedDocument:
    title: str | None
    blocks: tuple[ParsedBlock, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def full_text(self) -> str:
        return "\n".join(block.text for block in self.blocks)


class DocumentParser(Protocol):
    """Parser adapter for one document family (PDF, Word, Excel, Markdown, HTML)."""

    def supports(self, suffix: str) -> bool: ...

    def parse(self, path: Path) -> ParsedDocument: ...


class OcrParser(Protocol):
    """Reserved seam for scanned-document OCR parsers (out of scope for the first version)."""

    def supports(self, suffix: str) -> bool: ...

    def parse(self, path: Path) -> ParsedDocument: ...


class ParserRegistry:
    """Selects a parser by file suffix; OCR parsers can be registered later."""

    def __init__(self, parsers: Sequence[DocumentParser]) -> None:
        self._parsers = list(parsers)

    def register(self, parser: DocumentParser) -> None:
        self._parsers.append(parser)

    def parser_for(self, path: Path) -> DocumentParser:
        suffix = path.suffix.lower().lstrip(".")
        for parser in self._parsers:
            if parser.supports(suffix):
                return parser
        raise InvalidKnowledgeSource(f"不支持的文档格式：{suffix or '未知'}")

    def parse(self, path: Path) -> ParsedDocument:
        if not path.is_file():
            raise InvalidKnowledgeSource(f"导入文件不存在：{path}")
        parser = self.parser_for(path)
        parsed = parser.parse(path)
        if not any(block.text.strip() for block in parsed.blocks):
            raise InvalidKnowledgeSource(f"文档没有可解析的文本内容：{path.name}")
        return parsed
