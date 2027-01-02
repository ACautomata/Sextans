from __future__ import annotations

from uuid import uuid4

from runtime.app.archive.model import ArchiveActor, ArchiveDraft


class TestArchivePayloadRedaction:
    PHONE_SHAPED_DIGEST = "7c22a77b878e" + "0" * 25 + "1f7be1d14843979357fafec08f0"

    def draft(self, payload: dict) -> ArchiveDraft:
        return ArchiveDraft.create(
            actor=ArchiveActor(
                tenant_id=str(uuid4()),
                user_id=str(uuid4()),
                session_id=str(uuid4()),
                run_id="run-archive-redaction",
            ),
            kind="context.compacted",
            payload=payload,
        )

    def test_compacted_payload_keeps_phone_shaped_content_hash(self) -> None:
        draft = self.draft(
            {
                "content_hash": self.PHONE_SHAPED_DIGEST,
                "content_text": f'<derived_context content_hash="{self.PHONE_SHAPED_DIGEST}">',
                "note": "联系人电话：13800138000",
            }
        )

        assert draft.payload["content_hash"] == self.PHONE_SHAPED_DIGEST
        assert self.PHONE_SHAPED_DIGEST in draft.payload_text
        assert "13800138000" not in draft.payload_text
        assert "138****8000" in draft.payload["note"]
