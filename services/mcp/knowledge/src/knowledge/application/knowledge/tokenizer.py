from __future__ import annotations

import re
import unicodedata

CJK_RUN = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
ASCII_WORD = re.compile(r"[a-z0-9]+")
TOKEN_PATTERN = re.compile(r"[㐀-䶿一-鿿豈-﫿]+|[a-z0-9]+")


class MixedTextSearchTokenizer:
    """Application-level tokenizer for mixed Chinese/English full-text search.

    PostgreSQL in this deployment ships without zhparser/pg_jieba, so Chinese text is
    segmented into character unigrams and bigrams for indexing and bigrams (or a single
    unigram) for queries. Both sides are stored/queried through the built-in ``simple``
    text search configuration, which keeps Chinese recall deterministic and dependency-free.
    """

    def normalize(self, text: str) -> str:
        return unicodedata.normalize("NFKC", text).lower()

    def tokenize(self, text: str) -> list[str]:
        """Tokens for a search query (bigrams for CJK runs, words for ASCII)."""
        tokens: list[str] = []
        seen: set[str] = set()
        for match in TOKEN_PATTERN.finditer(self.normalize(text)):
            piece = match.group(0)
            if CJK_RUN.fullmatch(piece):
                pieces = [piece] if len(piece) == 1 else [
                    piece[index : index + 2] for index in range(len(piece) - 1)
                ]
            else:
                pieces = [piece]
            for token in pieces:
                if token not in seen:
                    seen.add(token)
                    tokens.append(token)
        return tokens

    def index_tokens(self, text: str) -> list[str]:
        """Tokens stored in the tsvector: CJK unigrams and bigrams plus ASCII words."""
        tokens: list[str] = []
        seen: set[str] = set()
        for match in TOKEN_PATTERN.finditer(self.normalize(text)):
            piece = match.group(0)
            if CJK_RUN.fullmatch(piece):
                pieces = list(piece)
                if len(piece) > 1:
                    pieces.extend(
                        piece[index : index + 2] for index in range(len(piece) - 1)
                    )
            else:
                pieces = [piece]
            for token in pieces:
                if token not in seen:
                    seen.add(token)
                    tokens.append(token)
        return tokens

    def document_text(self, text: str) -> str:
        return " ".join(self.index_tokens(text))

    def tsquery(self, query: str) -> str | None:
        tokens = self.tokenize(query)
        if not tokens:
            return None
        return " | ".join(tokens)


SearchTokenizer = MixedTextSearchTokenizer()
