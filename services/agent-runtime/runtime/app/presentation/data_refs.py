"""Data-reference parsing for free views; format constants live in data_ref_format."""

from __future__ import annotations

from sextans.contracts import InterfaceDescriptor

from runtime.app.presentation.data_ref_format import (
    DATA_REFERENCE_KINDS,
    DATA_REFERENCE_MAX_CHARS,
    DATA_REFERENCE_MAX_ID_CHARS,
    DATA_REFERENCE_MAX_ITEMS,
    RECORD_ID_PATTERN,
)
from runtime.app.presentation.library import InterfaceLibrary, InterfaceSpec
from runtime.app.presentation.model import DataReference
from runtime.app.presentation.program import ProgramCalls


class DataReferences:
    """Parses and validates one free-view data reference of the form kind:id."""

    def parse(self, text: str) -> DataReference | None:
        if not isinstance(text, str):
            return None
        value = text.strip()
        if not value or len(value) > DATA_REFERENCE_MAX_CHARS:
            return None
        kind, separator, record_id = value.partition(":")
        if not separator or kind not in DATA_REFERENCE_KINDS:
            return None
        if not record_id or len(record_id) > DATA_REFERENCE_MAX_ID_CHARS:
            return None
        if RECORD_ID_PATTERN.fullmatch(record_id) is None:
            return None
        return DataReference(kind=kind, record_id=record_id)


class FreeViewDataReferenceExtractor:
    """Extracts free-view dataRef references from interface program literals.

    Only literal strings and literal string arrays can be verified; a missing,
    empty, malformed or dynamic reference yields an invalid marker so the
    authoritative-data rule deterministically denies it.
    """

    def __init__(self, spec: InterfaceSpec | None = None) -> None:
        self._spec = spec or InterfaceLibrary.default()
        self._calls = ProgramCalls()
        self._references = DataReferences()

    def extract(self, descriptor: InterfaceDescriptor) -> tuple[DataReference, ...]:
        references: list[DataReference] = []
        for arguments in self._calls.calls(descriptor.program, self._spec.free_view_component):
            if len(arguments) < 2:
                references.append(self._invalid())
                continue
            references.extend(self._from_argument(arguments[1]))
        return tuple(references)

    def _from_argument(self, source: str) -> list[DataReference]:
        value = source.strip()
        if not value:
            return [self._invalid()]
        literal = self._calls.string_literal(value)
        if literal is not None:
            return [self._from_literal(literal)]
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            if not inner:
                return [self._invalid()]
            parts = self._calls.split_array_items(inner)
            if len(parts) > DATA_REFERENCE_MAX_ITEMS:
                return [self._invalid()]
            extracted: list[DataReference] = []
            for part in parts:
                item = part.strip()
                item_literal = self._calls.string_literal(item) if item else None
                extracted.append(
                    self._from_literal(item_literal)
                    if item_literal is not None
                    else self._invalid()
                )
            return extracted
        return [self._invalid()]

    def _from_literal(self, literal: str) -> DataReference:
        parsed = self._references.parse(literal)
        return parsed if parsed is not None else self._invalid()

    def _invalid(self) -> DataReference:
        return DataReference(kind="", record_id="invalid")
