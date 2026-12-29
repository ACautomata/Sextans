from __future__ import annotations

import re
import unicodedata

CJK_RUN = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
TOKEN_PATTERN = re.compile(
    r"[㐀-䶿一-鿿豈-﫿]+|[A-Za-z0-9][A-Za-z0-9_./+\-]*"
)


class CjkBigramTokenizer:
    """Application-side overlapping CJK bigram tokenizer for simple tsvector."""

    def __init__(
        self,
        max_document_chars: int = 204_000,
        max_query_tokens: int = 40,
        max_document_tokens: int = 68_000,
        max_document_tsvector_bytes: int = 900_000,
    ) -> None:
        self._max_document_chars = max_document_chars
        self._max_query_tokens = max_query_tokens
        self._max_document_tokens = max_document_tokens
        self._max_document_tsvector_bytes = max_document_tsvector_bytes

    @property
    def max_document_chars(self) -> int:
        return self._max_document_chars

    def normalize(self, text: str) -> str:
        return unicodedata.normalize("NFKC", text).lower()

    def index_tokens(self, text: str) -> list[str]:
        tokens: list[str] = []
        for match in TOKEN_PATTERN.finditer(self.normalize(text)):
            piece = match.group(0)
            if CJK_RUN.fullmatch(piece):
                if len(piece) == 1:
                    tokens.append(piece)
                else:
                    tokens.extend(
                        piece[index : index + 2]
                        for index in range(len(piece) - 1)
                    )
            else:
                tokens.append(piece)
        return tokens

    def document_text(self, text: str) -> str:
        unique: list[str] = []
        seen: set[str] = set()
        for token in self.index_tokens(text):
            if token in seen or len(token.encode("utf-8")) > 2000:
                continue
            seen.add(token)
            unique.append(token)
        if not unique:
            return ""
        full = self._pack_tokens(
            unique,
            self._max_document_chars,
            self._max_document_tokens,
            self._max_document_tsvector_bytes,
        )
        if len(full) == len(unique):
            return " ".join(full)

        head = self._pack_tokens(
            unique,
            self._max_document_chars * 3 // 4,
            self._max_document_tokens * 3 // 4,
            self._max_document_tsvector_bytes * 3 // 4,
        )
        head_set = set(head)
        tail_candidates = [
            token for token in reversed(unique) if token not in head_set
        ]
        tail_rev = self._pack_tokens(
            tail_candidates,
            self._max_document_chars - sum(len(t) + 1 for t in head),
            self._max_document_tokens - len(head),
            self._max_document_tsvector_bytes
            - sum(len(t.encode("utf-8")) + 13 for t in head),
        )
        tail = list(reversed(tail_rev))
        chosen = head + tail
        chosen_set = head_set | set(tail)
        tail_set = set(tail)
        middle_candidates = [
            token
            for token in unique
            if token not in chosen_set and token not in tail_set
        ]
        used_chars = sum(len(t) for t in chosen) + max(0, len(chosen) - 1)
        used_bytes = sum(len(t.encode("utf-8")) + 12 for t in chosen)
        middle = self._pack_tokens(
            middle_candidates,
            self._max_document_chars - used_chars - 1,
            self._max_document_tokens - len(chosen),
            self._max_document_tsvector_bytes - used_bytes - 4,
        )
        return " ".join(chosen + middle)

    @staticmethod
    def _pack_tokens(
        tokens: list[str],
        char_budget: int,
        count_budget: int,
        byte_budget: int,
    ) -> list[str]:
        packed: list[str] = []
        chars_used = 0
        bytes_used = 0
        for token in tokens:
            token_bytes = len(token.encode("utf-8"))
            extra_chars = len(token) + (1 if packed else 0)
            if len(packed) >= count_budget or chars_used + extra_chars > char_budget:
                break
            if bytes_used + token_bytes + 12 > byte_budget:
                break
            packed.append(token)
            chars_used += extra_chars
            bytes_used += token_bytes + 12
        return packed

    def query_tokens(self, query: str) -> list[str]:
        tokens: list[str] = []
        seen: set[str] = set()
        for match in TOKEN_PATTERN.finditer(self.normalize(query)):
            piece = match.group(0)
            pieces = (
                [piece]
                if not CJK_RUN.fullmatch(piece)
                else ([piece] if len(piece) == 1 else [
                    piece[index : index + 2]
                    for index in range(len(piece) - 1)
                ])
            )
            for token in pieces:
                if token not in seen:
                    seen.add(token)
                    tokens.append(token)
                    if len(tokens) >= self._max_query_tokens:
                        return tokens
        return tokens

    def tsquery(self, query: str) -> str | None:
        tokens = self.query_tokens(query)
        if not tokens:
            return None
        quoted = [f"'{token.replace(chr(39), chr(39) * 2)}'" for token in tokens]
        return " | ".join(quoted)

    def snippet(self, text: str, query: str, max_chars: int) -> tuple[str, bool]:
        lowered = text.lower()
        positions = [
            lowered.find(token.lower())
            for token in self.query_tokens(query)
            if lowered.find(token.lower()) >= 0
        ]
        start = (
            max(0, min(positions) - max_chars // 3)
            if positions and max_chars > 0
            else 0
        )
        end = min(len(text), start + max_chars)
        start = max(0, end - max_chars)
        piece = text[start:end]
        clipped = start > 0 or end < len(text)
        if start > 0:
            piece = "…" + piece
        if end < len(text):
            piece = piece + "…"
        return piece, clipped
