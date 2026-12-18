from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

from knowledge.application.knowledge.model import ChunkDraft, Locator
from knowledge.application.knowledge.parser import ParsedBlock

CJK_CHAR = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
ASCII_WORD = re.compile(r"[A-Za-z0-9]+")
ATOM = re.compile(r"[㐀-䶿一-鿿豈-﫿]|[A-Za-z0-9]+")
SENTENCE_BREAK = re.compile(r"(?<=[。！？!?；;])\s*|(?<=\.)\s+(?=[A-Z0-9])|\n+")


class TokenCounter:
    """Deterministic token estimate for mixed Chinese/English text.

    Chinese characters count as one token each; ASCII words count as one token per four
    characters (minimum one). This approximates bge-m3 tokenization without loading a
    tokenizer and keeps chunk sizes reproducible in tests.
    """

    def count(self, text: str) -> int:
        cjk = len(CJK_CHAR.findall(text))
        ascii_tokens = sum(
            max(1, math.ceil(len(word) / 4)) for word in ASCII_WORD.findall(text)
        )
        return cjk + ascii_tokens

    def tail(self, text: str, target_tokens: int, max_tokens: int) -> str:
        """Return a suffix of ``text`` whose token count is near ``target_tokens``."""
        if target_tokens <= 0 or not text:
            return ""
        atoms = list(ATOM.finditer(text))
        if not atoms:
            return ""
        chosen: list[re.Match[str]] = []
        tokens = 0
        for match in reversed(atoms):
            atom_tokens = self.count(match.group(0))
            if chosen and tokens + atom_tokens > max_tokens:
                break
            chosen.append(match)
            tokens += atom_tokens
            if tokens >= target_tokens:
                break
        chosen.reverse()
        return text[chosen[0].start() :].strip()


@dataclass(frozen=True)
class ChunkerConfig:
    target_tokens: int = 650
    min_tokens: int = 500
    max_tokens: int = 800
    overlap_ratio: float = 0.12


@dataclass(frozen=True)
class TextUnit:
    text: str
    locator: Locator
    tokens: int


class Chunker:
    """Structure-aware chunker: ~500-800 tokens per chunk, 10-15% overlap, locator kept."""

    def __init__(
        self, counter: TokenCounter | None = None, config: ChunkerConfig | None = None
    ) -> None:
        self._counter = counter or TokenCounter()
        self._config = config or ChunkerConfig()

    @property
    def counter(self) -> TokenCounter:
        return self._counter

    @property
    def config(self) -> ChunkerConfig:
        return self._config

    def chunk(self, blocks: Sequence[ParsedBlock]) -> list[ChunkDraft]:
        drafts: list[ChunkDraft] = []
        for group in self._section_groups(blocks):
            drafts.extend(self._chunk_group(group, start_index=len(drafts)))
        return drafts

    def _section_groups(self, blocks: Sequence[ParsedBlock]) -> list[list[ParsedBlock]]:
        groups: list[list[ParsedBlock]] = []
        current: list[ParsedBlock] = []
        current_section: str | None = None
        current_sheet: str | None = None
        for block in blocks:
            if not block.text.strip():
                continue
            starts_group = block.kind == "heading" or (
                block.locator.section is not None and block.locator.section != current_section
            ) or (
                block.locator.sheet is not None and block.locator.sheet != current_sheet
            )
            if starts_group and current:
                groups.append(current)
                current = []
            if block.kind == "heading" or block.locator.section is not None:
                current_section = block.locator.section
            if block.locator.sheet is not None:
                current_sheet = block.locator.sheet
            current.append(block)
        if current:
            groups.append(current)
        return groups

    def _units(self, blocks: Sequence[ParsedBlock]) -> list[TextUnit]:
        units: list[TextUnit] = []
        for block in blocks:
            text = block.text.strip()
            if not text:
                continue
            if block.kind in {"heading", "table_row"}:
                units.extend(self._split_long(text, block.locator))
                continue
            for sentence in SENTENCE_BREAK.split(text):
                cleaned = sentence.strip()
                if cleaned:
                    units.extend(self._split_long(cleaned, block.locator))
        return units

    def _split_long(self, text: str, locator: Locator) -> list[TextUnit]:
        tokens = self._counter.count(text)
        if tokens <= self._config.max_tokens:
            return [TextUnit(text=text, locator=locator, tokens=tokens)]
        pieces: list[TextUnit] = []
        remaining = text
        while remaining:
            piece = self._take_prefix(remaining, self._config.target_tokens)
            if not piece:
                break
            pieces.append(
                TextUnit(text=piece, locator=locator, tokens=self._counter.count(piece))
            )
            remaining = remaining[len(piece) :].lstrip()
        return pieces

    def _take_prefix(self, text: str, target_tokens: int) -> str:
        tokens = 0
        end = 0
        for match in ATOM.finditer(text):
            atom_tokens = self._counter.count(match.group(0))
            if tokens > 0 and tokens + atom_tokens > target_tokens:
                break
            tokens += atom_tokens
            end = match.end()
        return text[:end].strip()

    def _chunk_group(self, blocks: Sequence[ParsedBlock], start_index: int) -> list[ChunkDraft]:
        units = self._units(blocks)
        if not units:
            return []
        config = self._config
        total_tokens = sum(unit.tokens for unit in units)
        if total_tokens <= config.max_tokens:
            return [self._draft(units, start_index, prefix="")]
        overlap_target = round(config.target_tokens * config.overlap_ratio)
        effective = max(1, config.target_tokens - overlap_target)
        chunk_count = max(2, math.ceil(total_tokens / effective))
        content_cap = config.max_tokens - math.floor(config.max_tokens * 0.15)
        groups = self._balanced_groups(units, chunk_count, content_cap)
        drafts: list[ChunkDraft] = []
        for index, group in enumerate(groups):
            prefix = ""
            if index > 0:
                previous = drafts[-1]
                target = round(previous.token_count * config.overlap_ratio)
                max_overlap = math.floor(previous.token_count * 0.15)
                prefix = self._counter.tail(previous.content, target, max_overlap)
            drafts.append(self._draft(group, start_index + index, prefix=prefix))
        return drafts

    def _balanced_groups(
        self, units: Sequence[TextUnit], chunk_count: int, content_cap: int
    ) -> list[list[TextUnit]]:
        groups: list[list[TextUnit]] = []
        remaining = list(units)
        remaining_tokens = sum(unit.tokens for unit in remaining)
        for index in range(chunk_count - 1):
            chunks_left = chunk_count - index
            target = remaining_tokens / chunks_left
            group: list[TextUnit] = []
            tokens = 0
            while remaining and len(remaining) > (chunks_left - 1):
                unit = remaining[0]
                if group and (tokens >= target or tokens + unit.tokens > content_cap):
                    break
                group.append(unit)
                tokens += unit.tokens
                remaining.pop(0)
            groups.append(group)
            remaining_tokens -= tokens
        if remaining:
            groups.append(remaining)
        return groups

    def _draft(self, units: Sequence[TextUnit], chunk_index: int, prefix: str) -> ChunkDraft:
        body = "\n".join(unit.text for unit in units)
        content = f"{prefix}\n{body}" if prefix else body
        locator = Locator.span(units[0].locator, units[-1].locator)
        return ChunkDraft(
            chunk_index=chunk_index,
            content=content,
            locator=locator,
            token_count=self._counter.count(content),
        )
