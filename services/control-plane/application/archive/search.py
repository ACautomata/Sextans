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
            record_id=candidate.record_id,
            tenant_id=candidate.tenant_id,
            user_id=candidate.user_id,
            session_id=candidate.session_id,
            actor_kind=candidate.actor_kind,
            actor_id=candidate.actor_id,
            role=candidate.role,
            kind=candidate.kind,
            sequence=candidate.sequence,
            content_text=content_text,
            document_tokens=self._tokenizer.document_text(content_text),
            sha256=candidate.sha256,
            byte_length=candidate.byte_length,
            created_at=candidate.created_at,
        )
