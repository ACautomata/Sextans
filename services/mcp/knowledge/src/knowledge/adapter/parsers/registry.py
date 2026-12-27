from __future__ import annotations

from knowledge.adapter.parsers.docx import DocxDocumentParser
from knowledge.adapter.parsers.html import HtmlDocumentParser
from knowledge.adapter.parsers.markdown import MarkdownDocumentParser
from knowledge.adapter.parsers.pdf import PdfDocumentParser
from knowledge.adapter.parsers.xlsx import XlsxDocumentParser
from knowledge.application.knowledge.parser import ParserRegistry


class DocumentParserFactory:
    """Composes the built-in document parsers; OCR parsers can be registered later."""

    def create(self) -> ParserRegistry:
        return ParserRegistry(
            [
                PdfDocumentParser(),
                DocxDocumentParser(),
                XlsxDocumentParser(),
                MarkdownDocumentParser(),
                HtmlDocumentParser(),
            ]
        )


KnowledgeParserRegistry = DocumentParserFactory()
