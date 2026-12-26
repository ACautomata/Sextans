from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime

import pytest
from backup.restore_validation import (
    RestoreValidationCommand,
    RestoreValidationError,
    RestoreValidator,
)


class TestRestoreValidation:
    def info_payload(self, stops: list[datetime], *, error: bool = False) -> str:
        return json.dumps(
            [
                {
                    "name": "sextans",
                    "status": {"code": 0, "message": "ok"},
                    "backup": [
                        {
                            "label": f"20261219-08000{index}F",
                            "type": "full",
                            "error": error,
                            "timestamp": {
                                "start": int(stop.timestamp()) - 60,
                                "stop": int(stop.timestamp()),
                            },
                        }
                        for index, stop in enumerate(stops)
                    ],
                    "archive": [],
                }
            ]
        )

    def utc(self, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, 19, hour, minute, tzinfo=UTC)

    def test_accepts_target_after_earliest_backup_stop(self) -> None:
        RestoreValidator().validate(
            self.info_payload([self.utc(8), self.utc(9)]), "2026-12-19 08:30:00+00"
        )

    def test_accepts_latest_backup_when_target_time_is_omitted(self) -> None:
        RestoreValidator().validate(self.info_payload([self.utc(8)]), "")

    def test_rejects_target_before_earliest_backup_stop(self) -> None:
        with pytest.raises(RestoreValidationError, match="before earliest backup"):
            RestoreValidator().validate(self.info_payload([self.utc(8)]), "2026-12-19 07:00:00+00")

    def test_rejects_invalid_target_time(self) -> None:
        with pytest.raises(RestoreValidationError, match="invalid ISO8601"):
            RestoreValidator().validate(self.info_payload([self.utc(8)]), "not-a-time")

    def test_rejects_info_without_completed_backups(self) -> None:
        with pytest.raises(RestoreValidationError, match="no completed"):
            RestoreValidator().validate(self.info_payload([self.utc(8)], error=True), "")
        with pytest.raises(RestoreValidationError, match="no completed"):
            RestoreValidator().validate(self.info_payload([]), "")

    def test_rejects_missing_stanza_and_invalid_json(self) -> None:
        with pytest.raises(RestoreValidationError, match="stanza"):
            RestoreValidator().validate(json.dumps([{"name": "other", "backup": []}]), "")
        with pytest.raises(RestoreValidationError, match="valid JSON"):
            RestoreValidator().validate("not json", "")

    def test_command_reads_info_from_stdin_and_reports_failure(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(self.info_payload([self.utc(8)])))
        assert RestoreValidationCommand(["--target-time", "2026-12-19T08:30:00Z"]).run() == 0

        monkeypatch.setattr(sys, "stdin", io.StringIO(self.info_payload([self.utc(8)])))
        assert RestoreValidationCommand(["--target-time", "2026-12-19T07:00:00Z"]).run() == 1

    def test_sealed_restore_requires_exact_available_backup_label(self) -> None:
        payload = self.info_payload([self.utc(8), self.utc(9)])
        RestoreValidator().validate(payload, backup_label="20261219-080001F")
        with pytest.raises(RestoreValidationError, match="sealed PostgreSQL backup label"):
            RestoreValidator().validate(payload, backup_label="20261219-080099F")
