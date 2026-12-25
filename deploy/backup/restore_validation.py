from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from typing import Any

STANZA_NAME = "sextans"


class RestoreValidationError(ValueError):
    """Raised when a restore request cannot be satisfied by available backups."""


class RestoreValidator:
    """Validates a PITR target and pgBackRest info output before stopping services."""

    def parse_target(self, value: str) -> datetime:
        text = value.strip()
        if not text:
            raise RestoreValidationError("target time must not be empty")
        normalized = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise RestoreValidationError(f"invalid ISO8601 target time: {value!r}") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def validate(self, info_output: str, target_time: str = "", backup_label: str = "") -> None:
        target = self.parse_target(target_time) if target_time.strip() else None
        try:
            stanzas = json.loads(info_output)
        except json.JSONDecodeError as exc:
            raise RestoreValidationError("pgBackRest info did not return valid JSON") from exc
        stanza = self.select_stanza(stanzas)
        if backup_label:
            backup = next(
                (
                    item
                    for item in stanza.get("backup", [])
                    if item.get("label") == backup_label and not item.get("error")
                ),
                None,
            )
            if backup is None:
                raise RestoreValidationError(
                    f"sealed PostgreSQL backup label {backup_label} is unavailable"
                )
            stops = self.successful_backup_stops(stanza)
        else:
            stops = self.successful_backup_stops(stanza)
        if not stops:
            raise RestoreValidationError(
                f"no completed pgBackRest backup found for stanza {STANZA_NAME}"
            )
        earliest = min(stops)
        if target is not None and target.timestamp() < earliest:
            earliest_text = datetime.fromtimestamp(earliest, tz=UTC).isoformat()
            raise RestoreValidationError(
                f"target time {target.isoformat()} is before earliest backup stop {earliest_text}"
            )

    def select_stanza(self, stanzas: Any) -> dict[str, Any]:
        if not isinstance(stanzas, list):
            raise RestoreValidationError("pgBackRest info did not return a stanza list")
        for stanza in stanzas:
            if isinstance(stanza, dict) and stanza.get("name") == STANZA_NAME:
                return stanza
        raise RestoreValidationError(f"stanza {STANZA_NAME} not found in pgBackRest info")

    def successful_backup_stops(self, stanza: dict[str, Any]) -> list[float]:
        stops: list[float] = []
        for backup in stanza.get("backup", []):
            if not isinstance(backup, dict) or backup.get("error"):
                continue
            timestamp = backup.get("timestamp") or {}
            stop = timestamp.get("stop")
            if isinstance(stop, (int, float)):
                stops.append(float(stop))
        return stops


class RestoreValidationCommand:
    """CLI wrapper used by restore.sh to preflight pgBackRest info on stdin."""

    def __init__(self, argv: list[str] | None = None) -> None:
        self._argv = argv

    def run(self) -> int:
        parser = argparse.ArgumentParser(description="Validate restore target before stopping")
        parser.add_argument("--target-time", default="")
        parser.add_argument("--backup-label", default="")
        args = parser.parse_args(self._argv)
        info_output = sys.stdin.read()
        try:
            RestoreValidator().validate(info_output, args.target_time, args.backup_label)
        except RestoreValidationError as exc:
            print(f"restore validation failed: {exc}", file=sys.stderr)
            return 1
        print("restore validation passed")
        return 0


def main(argv: list[str] | None = None) -> int:
    return RestoreValidationCommand(argv).run()


if __name__ == "__main__":
    raise SystemExit(main())
