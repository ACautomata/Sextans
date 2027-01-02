from __future__ import annotations

from sextans.common import RedactingFilter


class TestRedactingFilterPhoneBoundaries:
    PHONE_SHAPED_DIGEST = "7c22a77b878e" + "0" * 25 + "1f7be1d14843979357fafec08f0"

    def test_sha256_digest_with_phone_shaped_digit_run_is_preserved(self) -> None:
        assert len(self.PHONE_SHAPED_DIGEST) == 64
        assert RedactingFilter.redact(self.PHONE_SHAPED_DIGEST) == self.PHONE_SHAPED_DIGEST
        redacted = RedactingFilter.redact_value({"content_hash": self.PHONE_SHAPED_DIGEST})
        assert redacted == {"content_hash": self.PHONE_SHAPED_DIGEST}

    def test_archive_payload_keeps_digest_and_still_masks_standalone_phones(self) -> None:
        payload = {
            "content_hash": self.PHONE_SHAPED_DIGEST,
            "content_text": f'<derived_context content_hash="{self.PHONE_SHAPED_DIGEST}">',
            "note": "联系人电话：13800138000",
        }

        redacted = RedactingFilter.redact_value(payload)

        assert redacted["content_hash"] == self.PHONE_SHAPED_DIGEST
        assert self.PHONE_SHAPED_DIGEST in redacted["content_text"]
        assert "13800138000" not in redacted["note"]
        assert "138****8000" in redacted["note"]

    def test_phone_numbers_next_to_punctuation_or_quotes_are_still_masked(self) -> None:
        text = "phone=13800138000; \"13900139000\"; 电话：13700137000。"

        masked = RedactingFilter.redact(text)

        assert "13800138000" not in masked
        assert "13900139000" not in masked
        assert "13700137000" not in masked
        assert masked.count("****") == 3
