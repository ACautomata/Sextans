from __future__ import annotations

from sextans.common.search import CjkBigramTokenizer

from application.archive.model import RawArchiveSearchCandidate, RawArchiveSearchEntry


class RawArchiveSearchIndexPolicy:
    """Owns canonical eligibility and bigram document projection for raw archive search."""

    def __init__(self, tokenizer: CjkBigramTokenizer | None = None) -> None:
        self._tokenizer = tokenizer or CjkBigramTokenizer()

    def entry_for(
        self, candidate: RawArchiveSearchCandidate, content_text: str
    ) -> RawArchiveSearchEntry | None:
        if candidate.kind == "model.request":
            return None
        return RawArchiveSearchEntry(
            candidate=candidate,
            content_text=content_text,
            document_tokens=self._tokenizer.document_text(content_text),
        )
