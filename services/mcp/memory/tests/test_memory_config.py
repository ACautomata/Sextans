from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from memory.config import Settings


class TestMemoryConfig:
    def test_archive_search_mode_defaults_to_bigram(self) -> None:
        direct = Settings(database_url="postgresql://localhost/test", internal_jwt_secret="s")
        env = Settings.from_env({"INTERNAL_JWT_SECRET": "s"})
        assert direct.archive_search_mode == "bigram"
        assert env.archive_search_mode == "bigram"

    @pytest.mark.parametrize("mode", ["bigram", "pg_trgm"])
    def test_archive_search_mode_accepts_supported_modes(self, mode: str) -> None:
        env = Settings.from_env(
            {"INTERNAL_JWT_SECRET": "s", "MEMORY_ARCHIVE_SEARCH_MODE": mode}
        )
        direct = Settings(
            database_url="postgresql://localhost/test",
            internal_jwt_secret="s",
            archive_search_mode=mode,
        )
        assert env.archive_search_mode == mode
        assert direct.archive_search_mode == mode

    @pytest.mark.parametrize("mode", ["bm25", "trgm", "PG_TRGM", "", "bigram "])
    def test_invalid_archive_search_mode_fails_fast(self, mode: str) -> None:
        with pytest.raises(ValueError):
            Settings.from_env(
                {"INTERNAL_JWT_SECRET": "s", "MEMORY_ARCHIVE_SEARCH_MODE": mode}
            )
        with pytest.raises(ValueError):
            Settings(
                database_url="postgresql://localhost/test",
                internal_jwt_secret="s",
                archive_search_mode=mode,
            )

    def test_compose_and_env_example_expose_search_mode_switch(self) -> None:
        root = Path(__file__).resolve().parents[4]
        compose = yaml.safe_load(
            (root / "docker-compose.yml").read_text(encoding="utf-8")
        )
        env = compose["services"]["memory"]["environment"]
        assert env["MEMORY_ARCHIVE_SEARCH_MODE"] == (
            "${MEMORY_ARCHIVE_SEARCH_MODE:-bigram}"
        )
        example = (root / ".env.example").read_text(encoding="utf-8").splitlines()
        assert "MEMORY_ARCHIVE_SEARCH_MODE=bigram" in example
