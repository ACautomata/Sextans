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
        self, max_document_chars: int = 60000, max_query_tokens: int = 40
    ) -> None:
        self._max_document_chars = max_document_chars
        self._max_query_tokens = max_query_tokens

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
        return " ".join(self.index_tokens(text))[: self._max_document_chars]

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
