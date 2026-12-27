from __future__ import annotations

from knowledge.config import ServerSettings, Settings


class TestKnowledgeConfig:
    def test_server_port_defaults_to_compose_port_and_reads_env(self) -> None:
        base_env = {
            "ALLOW_DEV_DEFAULTS": "true",
            "INTERNAL_JWT_SECRET": "test-internal-jwt-secret",
            "LLM_PROVIDER": "scripted",
        }
        assert ServerSettings().port == 8004
        assert Settings.from_env(base_env).server.port == 8004
        assert Settings.from_env({**base_env, "PORT": "9000"}).server.port == 9000
