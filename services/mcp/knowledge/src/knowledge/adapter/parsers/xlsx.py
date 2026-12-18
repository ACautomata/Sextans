from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook

from knowledge.application.knowledge.model import InvalidKnowledgeSource, Locator
from knowledge.application.knowledge.parser import ParsedBlock, ParsedDocument


class XlsxDocumentParser:
    """Excel (.xlsx) parser using openpyxl; each row becomes a locator-tagged block."""

    def supports(self, suffix: str) -> bool:
        return suffix in {"xlsx", "xlsm"}

    def parse(self, path: Path) -> ParsedDocument:
        try:
            workbook = load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:
            raise InvalidKnowledgeSource(f"无法读取 Excel 文件：{exc}") from exc
        blocks: list[ParsedBlock] = []
        sheets: list[str] = []
        try:
            for sheet in workbook.worksheets:
                sheets.append(sheet.title)
                header: list[str] | None = None
                for row_number, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                    cells = ["" if value is None else str(value).strip() for value in values]
                    if not any(cells):
                        continue
                    locator = Locator(
                        section=sheet.title,
                        sheet=sheet.title,
                        row_start=row_number,
                        row_end=row_number,
                    )
                    if header is None:
                        header = cells
                        blocks.append(
                            ParsedBlock(
                                text=" | ".join(cell for cell in cells if cell),
                                locator=locator,
                                kind="heading",
                            )
                        )
                        continue
                    pairs = [
                        f"{self._column_name(header, index)}: {value}"
                        for index, value in enumerate(cells)
                        if value
                    ]
                    if pairs:
                        blocks.append(
                            ParsedBlock(
                                text="; ".join(pairs),
                                locator=locator,
                                kind="table_row",
                            )
                        )
        finally:
            workbook.close()
        return ParsedDocument(
            title=path.stem,
            blocks=tuple(blocks),
            metadata={"sheets": sheets, "parser": "openpyxl"},
        )

    @staticmethod
    def _column_name(header: list[str], index: int) -> str:
        if index < len(header) and header[index]:
            return header[index]
        return f"列{index + 1}"
