from __future__ import annotations

import re
import unicodedata

CJK_RUN = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
ASCII_WORD = re.compile(r"[a-z0-9]+")
TOKEN_PATTERN = re.compile(r"[㐀-䶿一-鿿豈-﫿]+|[a-z0-9]+")


class SearchTokenizer:
    """Application-level tokenizer for mixed Chinese/English full-text search.

    PostgreSQL in this deployment ships without zhparser/pg_jieba, so Chinese text is
    segmented into character unigrams and bigrams for indexing and bigrams (or a single
    unigram) for queries. Both sides are stored/queried through the built-in ``simple``
    text search configuration, which keeps Chinese recall deterministic and dependency-free.
    """

    @classmethod
    def normalize(cls, text: str) -> str:
        return unicodedata.normalize("NFKC", text).lower()

    @classmethod
    def tokenize(cls, text: str) -> list[str]:
        """Tokens for a search query (bigrams for CJK runs, words for ASCII)."""
        tokens: list[str] = []
        seen: set[str] = set()
        for match in TOKEN_PATTERN.finditer(cls.normalize(text)):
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

    @classmethod
    def index_tokens(cls, text: str) -> list[str]:
        """Tokens stored in the tsvector: CJK unigrams and bigrams plus ASCII words."""
        tokens: list[str] = []
        seen: set[str] = set()
        for match in TOKEN_PATTERN.finditer(cls.normalize(text)):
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

    @classmethod
    def document_text(cls, text: str) -> str:
        return " ".join(cls.index_tokens(text))

    @classmethod
    def tsquery(cls, query: str) -> str | None:
        tokens = cls.tokenize(query)
        if not tokens:
            return None
        return " | ".join(tokens)
