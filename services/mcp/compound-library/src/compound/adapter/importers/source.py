from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from compound.application.compound.source import (
    CompoundRow,
    InvalidCompoundSource,
)

CSV_COLUMNS = (
    "name",
    "cas_number",
    "smiles",
    "molecular_formula",
    "molecular_weight",
    "properties",
    "source",
    "compound_id",
)


class FileCompoundReader:
    """Reads compound rows from CSV or Excel files (CSV/Excel import CLI)."""

    def read(self, source: str, format: str | None = None) -> list[CompoundRow]:
        path = Path(source)
        if not path.is_file():
            raise InvalidCompoundSource(f"导入文件不存在：{source}")
        resolved = (format or path.suffix.lstrip(".")).lower()
        if resolved == "csv":
            return self._read_csv(path)
        if resolved in {"xlsx", "xlsm"}:
            return self._read_excel(path)
        raise InvalidCompoundSource(f"不支持的导入格式：{resolved or '未知'}")

    def _read_csv(self, path: Path) -> list[CompoundRow]:
        try:
            with path.open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle)
                return [
                    self._row_from_mapping(record)
                    for record in reader
                    if self._has_content(record)
                ]
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            raise InvalidCompoundSource(f"无法读取 CSV 文件：{exc}") from exc

    def _read_excel(self, path: Path) -> list[CompoundRow]:
        from openpyxl import load_workbook

        try:
            workbook = load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:
            raise InvalidCompoundSource(f"无法读取 Excel 文件：{exc}") from exc
        try:
            sheet = workbook.active
            rows = sheet.iter_rows(values_only=True)
            header = next(rows, None)
            if header is None:
                return []
            columns = [str(cell).strip() if cell is not None else "" for cell in header]
            parsed: list[CompoundRow] = []
            for values in rows:
                record = {
                    columns[index]: values[index]
                    for index in range(min(len(columns), len(values)))
                    if columns[index]
                }
                if self._has_content(record):
                    parsed.append(self._row_from_mapping(record))
            return parsed
        finally:
            workbook.close()

    @staticmethod
    def _has_content(record: dict[str, Any]) -> bool:
        return any(
            value is not None and str(value).strip() != "" for value in record.values()
        )

    def _row_from_mapping(self, record: dict[str, Any]) -> CompoundRow:
        def text(key: str) -> str | None:
            value = record.get(key)
            if value is None:
                return None
            stripped = str(value).strip()
            return stripped or None

        parse_error: str | None = None
        weight: float | None = None
        raw_weight = text("molecular_weight")
        if raw_weight is not None:
            try:
                weight = float(raw_weight)
            except ValueError:
                parse_error = "分子量不是有效数字"

        properties: dict[str, Any] = {}
        raw_properties = text("properties")
        if raw_properties is not None:
            try:
                loaded = json.loads(raw_properties)
                if not isinstance(loaded, dict):
                    raise ValueError("properties must be an object")
                properties = loaded
            except ValueError:
                parse_error = parse_error or "性质字段不是有效的 JSON 对象"

        return CompoundRow(
            name=text("name") or "",
            cas_number=text("cas_number"),
            smiles=text("smiles"),
            molecular_formula=text("molecular_formula"),
            molecular_weight=weight,
            properties=properties,
            source=text("source"),
            compound_id=text("compound_id"),
            parse_error=parse_error,
        )
