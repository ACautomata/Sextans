from __future__ import annotations

import json
from pathlib import Path

import pytest
from sextans.llm.provider import (
    ModelEndpoint,
    ModelPurpose,
    ProviderConfigError,
    ProviderKind,
    ProviderSettings,
)


class TestConfig:
    def test_defaults_point_to_internal_vllm_with_optional_api_key(self) -> None:
        settings = ProviderSettings.from_env({"ALLOW_DEV_DEFAULTS": "false"})

        assert settings.provider is ProviderKind.OPENAI_COMPATIBLE
        main = settings.endpoint(ModelPurpose.AGENT_MAIN)
        assert main.base_url == "http://localhost:8000/v1"
        assert main.model == "Qwen/Qwen2.5-72B-Instruct"
        assert main.api_key is None
        assert settings.endpoint(ModelPurpose.AUTO_REVIEW).model == main.model
        assert settings.endpoint(ModelPurpose.KNOWLEDGE_SEARCH).model == main.model
        embedding = settings.endpoint(ModelPurpose.EMBEDDING)
        assert embedding.model == "bge-m3"
        assert embedding.base_url == main.base_url

    def test_env_selects_provider_and_per_purpose_models(self) -> None:
        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000",
                "MODEL_NAME": "main-model",
                "AGENT_MAIN_MODEL": "big-model",
                "AUTO_REVIEW_MODEL": "small-model",
                "KNOWLEDGE_SEARCH_MODEL": "mid-model",
                "EMBEDDING_BASE_URL": "http://tei:80",
                "EMBEDDING_MODEL": "bge-m3-custom",
                "API_KEY": "secret",
            }
        )

        assert settings.provider is ProviderKind.OPENAI_COMPATIBLE
        main = settings.endpoint(ModelPurpose.AGENT_MAIN)
        assert main.base_url == "http://vllm:8000/v1"
        assert main.model == "big-model"
        assert main.api_key == "secret"
        assert settings.endpoint(ModelPurpose.AUTO_REVIEW).model == "small-model"
        assert settings.endpoint(ModelPurpose.KNOWLEDGE_SEARCH).model == "mid-model"
        embedding = settings.endpoint(ModelPurpose.EMBEDDING)
        assert embedding.base_url == "http://tei:80/v1"
        assert embedding.model == "bge-m3-custom"
        assert embedding.api_key == "secret"

    def test_dev_defaults_use_scripted_provider_but_explicit_env_wins(self) -> None:
        dev = ProviderSettings.from_env({"ALLOW_DEV_DEFAULTS": "TRUE"})
        assert dev.provider is ProviderKind.SCRIPTED

        explicit = ProviderSettings.from_env(
            {"ALLOW_DEV_DEFAULTS": "true", "LLM_PROVIDER": "openai_compatible"}
        )
        assert explicit.provider is ProviderKind.OPENAI_COMPATIBLE

    def test_config_file_sets_models_and_env_overrides(self, tmp_path: Path) -> None:
        config = {
            "provider": "openai_compatible",
            "base_url": "http://vllm:8000/v1",
            "api_key": "file-key",
            "models": {
                "agent_main": {"model": "file-main"},
                "auto_review": {"model": "file-review"},
                "knowledge_search": {"model": "file-knowledge"},
                "embedding": {"model": "file-embed", "base_url": "http://tei:80/v1"},
            },
        }
        path = tmp_path / "llm.json"
        path.write_text(json.dumps(config))

        settings = ProviderSettings.from_env(
            {
                "LLM_CONFIG_FILE": str(path),
                "AUTO_REVIEW_MODEL": "env-review",
                "API_KEY": "env-key",
            }
        )

        assert settings.endpoint(ModelPurpose.AGENT_MAIN).model == "file-main"
        assert settings.endpoint(ModelPurpose.AUTO_REVIEW).model == "env-review"
        assert settings.endpoint(ModelPurpose.KNOWLEDGE_SEARCH).model == "file-knowledge"
        assert settings.endpoint(ModelPurpose.AGENT_MAIN).api_key == "env-key"
        embedding = settings.endpoint(ModelPurpose.EMBEDDING)
        assert embedding.model == "file-embed"
        assert embedding.base_url == "http://tei:80/v1"

    def test_missing_config_file_raises_clear_error(self, tmp_path: Path) -> None:
        with pytest.raises(ProviderConfigError, match="does not exist"):
            ProviderSettings.from_env({"LLM_CONFIG_FILE": str(tmp_path / "missing.json")})

    def test_unknown_provider_raises_clear_error(self) -> None:
        with pytest.raises(ProviderConfigError, match="LLM_PROVIDER"):
            ProviderSettings.from_env({"LLM_PROVIDER": "vendor-sdk"})

    def test_endpoint_url_normalizes_v1_suffix(self) -> None:
        endpoint = ModelEndpoint(
            purpose=ModelPurpose.EMBEDDING,
            base_url="http://tei:80/",
            model="bge-m3",
        )
        assert endpoint.url("/embeddings") == "http://tei:80/v1/embeddings"

        already_versioned = ModelEndpoint(
            purpose=ModelPurpose.EMBEDDING,
            base_url="http://tei:80/v1/",
            model="bge-m3",
        )
        assert already_versioned.url("/embeddings") == "http://tei:80/v1/embeddings"

    def test_zero_numeric_env_values_are_respected(self) -> None:
        settings = ProviderSettings.from_env(
            {
                "ALLOW_DEV_DEFAULTS": "true",
                "FAKE_LLM_DELAY_SECONDS": "0",
                "LLM_TIMEOUT_SECONDS": "0",
                "AGENT_MAIN_TIMEOUT_SECONDS": "12.5",
            }
        )
        assert settings.scripted_delay_seconds == 0.0
        assert settings.endpoint(ModelPurpose.AUTO_REVIEW).timeout_seconds == 0.0
        assert settings.endpoint(ModelPurpose.AGENT_MAIN).timeout_seconds == 12.5

    def test_llm_max_output_tokens_defaults_and_env_override(self) -> None:
        default = ProviderSettings.from_env({"ALLOW_DEV_DEFAULTS": "false"})
        assert default.max_output_tokens == 8000
        assert default.endpoint(ModelPurpose.AGENT_MAIN).max_output_tokens == 8000

        configured = ProviderSettings.from_env({"LLM_MAX_OUTPUT_TOKENS": "2048"})
        assert configured.max_output_tokens == 2048
        assert configured.endpoint(ModelPurpose.AGENT_MAIN).max_output_tokens == 2048
        assert configured.endpoint(ModelPurpose.AUTO_REVIEW).max_output_tokens == 2048

    def test_config_file_sets_max_output_tokens_and_env_overrides(self, tmp_path: Path) -> None:
        path = tmp_path / "llm.json"
        path.write_text(json.dumps({"max_output_tokens": 3072}))
        from_file = ProviderSettings.from_env({"LLM_CONFIG_FILE": str(path)})
        assert from_file.max_output_tokens == 3072
        assert from_file.endpoint(ModelPurpose.AGENT_MAIN).max_output_tokens == 3072

        overridden = ProviderSettings.from_env(
            {"LLM_CONFIG_FILE": str(path), "LLM_MAX_OUTPUT_TOKENS": "1024"}
        )
        assert overridden.max_output_tokens == 1024

    @pytest.mark.parametrize("raw", ["0", "-1", "abc"])
    def test_invalid_llm_max_output_tokens_raises_clear_error(self, raw: str) -> None:
        with pytest.raises(ProviderConfigError, match="LLM_MAX_OUTPUT_TOKENS"):
            ProviderSettings.from_env({"LLM_MAX_OUTPUT_TOKENS": raw})
