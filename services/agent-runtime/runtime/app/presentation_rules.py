from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runtime.app.presentation.model import PresentationRules


class PresentationRulesConfigLoader:
    """Outer read-only loader for the versioned repository presentation rules file."""

    SOURCE_ID = "services/agent-runtime/config/presentation_rules.json"
    DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "presentation_rules.json"

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or self.DEFAULT_PATH

    def load(self) -> PresentationRules:
        try:
            raw = json.loads(self._path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"presentation rules config unreadable: {self._path}") from exc
        if not isinstance(raw, dict):
            raise RuntimeError("presentation rules config must be a JSON object")
        version = raw.get("version")
        if not isinstance(version, str) or not version.strip():
            raise RuntimeError("presentation rules config requires a non-empty version")
        tiers = {
            key: self._strings(raw.get(key), key) for key in ("hard_deny", "soft_deny", "allow")
        }
        source = self.SOURCE_ID if self._path == self.DEFAULT_PATH else str(self._path)
        return PresentationRules(
            version=version,
            hard_deny=tiers["hard_deny"],
            soft_deny=tiers["soft_deny"],
            allow=tiers["allow"],
            source=source,
        )

    def _strings(self, value: Any, field: str) -> tuple[str, ...]:
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(item, str) and item.strip() for item in value)
        ):
            raise RuntimeError(
                f"presentation rules config field {field} must be a non-empty string list"
            )
        return tuple(value)
