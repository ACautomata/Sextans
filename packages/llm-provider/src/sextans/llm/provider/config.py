from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://localhost:8000/v1"
DEFAULT_MODEL_NAME = "Qwen/Qwen2.5-72B-Instruct"
DEFAULT_EMBEDDING_MODEL = "bge-m3"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_CONNECTIVITY_TIMEOUT_SECONDS = 5.0
DEFAULT_SCRIPTED_DELAY_SECONDS = 0.02
DEFAULT_MAX_OUTPUT_TOKENS = 8000


class ProviderConfigError(RuntimeError):
    """Raised when the LLM provider configuration is missing or invalid."""


class ModelPurpose(StrEnum):
    """The distinct model roles configured across the platform."""

    AGENT_MAIN = "agent_main"
    AUTO_REVIEW = "auto_review"
    KNOWLEDGE_SEARCH = "knowledge_search"
    EMBEDDING = "embedding"


CHAT_PURPOSES: tuple[ModelPurpose, ...] = (
    ModelPurpose.AGENT_MAIN,
    ModelPurpose.AUTO_REVIEW,
    ModelPurpose.KNOWLEDGE_SEARCH,
)


class ProviderKind(StrEnum):
    """Which provider implementation serves the configured endpoints."""

    OPENAI_COMPATIBLE = "openai_compatible"
    SCRIPTED = "scripted"


@dataclass(frozen=True)
class ModelEndpoint:
    """Connection settings for one model purpose."""

    purpose: ModelPurpose
    base_url: str
    model: str
    api_key: str | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    connectivity_timeout_seconds: float = DEFAULT_CONNECTIVITY_TIMEOUT_SECONDS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS

    def url(self, path: str) -> str:
        base = self.base_url.rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        suffix = path if path.startswith("/") else f"/{path}"
        return f"{base}{suffix}"


@dataclass(frozen=True)
class ProviderSettings:
    """Per-purpose model configuration loaded from environment and config file."""

    provider: ProviderKind
    endpoints: Mapping[ModelPurpose, ModelEndpoint]
    scripted_delay_seconds: float = DEFAULT_SCRIPTED_DELAY_SECONDS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS

    def endpoint(self, purpose: ModelPurpose) -> ModelEndpoint:
        try:
            return self.endpoints[purpose]
        except KeyError as exc:
            raise ProviderConfigError(
                f"no endpoint configured for purpose {purpose.value}"
            ) from exc

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ProviderSettings:
        env = dict(os.environ if environ is None else environ)
        file_config = cls._load_config_file(env)
        provider = cls._resolve_provider(env, file_config)
        global_base_url = cls._env(env, "VLLM_BASE_URL") or cls._file_str(
            file_config, "base_url"
        ) or DEFAULT_BASE_URL
        global_api_key = cls._env(env, "API_KEY") or cls._file_str(file_config, "api_key")
        global_model = cls._env(env, "MODEL_NAME") or cls._file_str(
            file_config, "model"
        ) or DEFAULT_MODEL_NAME
        timeout_seconds = cls._first_float(
            DEFAULT_TIMEOUT_SECONDS,
            cls._float_env(env, "LLM_TIMEOUT_SECONDS"),
            cls._file_float(file_config, "timeout_seconds"),
        )
        connectivity_timeout = cls._first_float(
            DEFAULT_CONNECTIVITY_TIMEOUT_SECONDS,
            cls._float_env(env, "LLM_CONNECTIVITY_TIMEOUT_SECONDS"),
            cls._file_float(file_config, "connectivity_timeout_seconds"),
        )
        scripted_delay = cls._first_float(
            DEFAULT_SCRIPTED_DELAY_SECONDS,
            cls._float_env(env, "FAKE_LLM_DELAY_SECONDS"),
            cls._file_float(file_config, "scripted_delay_seconds"),
        )
        max_output_tokens = cls._first_int(
            DEFAULT_MAX_OUTPUT_TOKENS,
            cls._int_env(env, "LLM_MAX_OUTPUT_TOKENS"),
            cls._file_int(file_config, "max_output_tokens"),
        )
        endpoints: dict[ModelPurpose, ModelEndpoint] = {}
        for purpose in ModelPurpose:
            entry = cls._model_entry(file_config, purpose)
            default_model = (
                DEFAULT_EMBEDDING_MODEL if purpose is ModelPurpose.EMBEDDING else global_model
            )
            endpoints[purpose] = ModelEndpoint(
                purpose=purpose,
                base_url=cls._normalize_base_url(
                    cls._env(env, f"{purpose.name}_BASE_URL")
                    or cls._file_str(entry, "base_url")
                    or global_base_url
                ),
                model=(
                    cls._env(env, f"{purpose.name}_MODEL")
                    or cls._file_str(entry, "model")
                    or default_model
                ),
                api_key=(
                    cls._env(env, f"{purpose.name}_API_KEY")
                    or cls._file_str(entry, "api_key")
                    or global_api_key
                ),
                timeout_seconds=cls._first_float(
                    timeout_seconds,
                    cls._float_env(env, f"{purpose.name}_TIMEOUT_SECONDS"),
                    cls._file_float(entry, "timeout_seconds"),
                ),
                connectivity_timeout_seconds=connectivity_timeout,
                max_output_tokens=max_output_tokens,
            )
        return cls(
            provider=provider,
            endpoints=endpoints,
            scripted_delay_seconds=scripted_delay,
            max_output_tokens=max_output_tokens,
        )

    @classmethod
    def _resolve_provider(
        cls, env: Mapping[str, str], file_config: Mapping[str, Any]
    ) -> ProviderKind:
        raw = cls._env(env, "LLM_PROVIDER") or cls._file_str(file_config, "provider")
        if raw is None:
            allow_dev = (cls._env(env, "ALLOW_DEV_DEFAULTS") or "").lower() == "true"
            return ProviderKind.SCRIPTED if allow_dev else ProviderKind.OPENAI_COMPATIBLE
        try:
            return ProviderKind(raw)
        except ValueError as exc:
            allowed = ", ".join(kind.value for kind in ProviderKind)
            raise ProviderConfigError(
                f"LLM_PROVIDER={raw!r} is not supported; expected one of: {allowed}"
            ) from exc

    @classmethod
    def _load_config_file(cls, env: Mapping[str, str]) -> Mapping[str, Any]:
        raw_path = cls._env(env, "LLM_CONFIG_FILE")
        if raw_path is None:
            return {}
        path = Path(raw_path)
        if not path.is_file():
            raise ProviderConfigError(f"LLM_CONFIG_FILE {path} does not exist")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ProviderConfigError(f"LLM_CONFIG_FILE {path} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ProviderConfigError(f"LLM_CONFIG_FILE {path} must contain a JSON object")
        return data

    @classmethod
    def _model_entry(
        cls, file_config: Mapping[str, Any], purpose: ModelPurpose
    ) -> Mapping[str, Any]:
        models = file_config.get("models")
        if models is None:
            return {}
        if not isinstance(models, dict):
            raise ProviderConfigError("config file field 'models' must be an object")
        entry = models.get(purpose.value)
        if entry is None:
            return {}
        if not isinstance(entry, dict):
            raise ProviderConfigError(
                f"config file field 'models.{purpose.value}' must be an object"
            )
        return entry

    @staticmethod
    def _first_float(default: float, *values: float | None) -> float:
        for value in values:
            if value is not None:
                return value
        return default

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        base = base_url.rstrip("/")
        return base if base.endswith("/v1") else f"{base}/v1"

    @staticmethod
    def _env(env: Mapping[str, str], key: str) -> str | None:
        value = env.get(key)
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @staticmethod
    def _file_str(config: Mapping[str, Any], key: str) -> str | None:
        value = config.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise ProviderConfigError(f"config file field {key!r} must be a string")
        stripped = value.strip()
        return stripped or None

    @staticmethod
    def _file_float(config: Mapping[str, Any], key: str) -> float | None:
        value = config.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ProviderConfigError(f"config file field {key!r} must be a number")
        return float(value)

    @staticmethod
    def _float_env(env: Mapping[str, str], key: str) -> float | None:
        raw = ProviderSettings._env(env, key)
        if raw is None:
            return None
        try:
            return float(raw)
        except ValueError as exc:
            raise ProviderConfigError(f"{key}={raw!r} must be a number") from exc

    @staticmethod
    def _first_int(default: int, *values: int | None) -> int:
        for value in values:
            if value is not None:
                return value
        return default

    @staticmethod
    def _int_env(env: Mapping[str, str], key: str) -> int | None:
        raw = ProviderSettings._env(env, key)
        if raw is None:
            return None
        try:
            value = int(raw)
        except ValueError as exc:
            raise ProviderConfigError(f"{key}={raw!r} must be a positive integer") from exc
        if value <= 0:
            raise ProviderConfigError(f"{key}={raw!r} must be a positive integer")
        return value

    @staticmethod
    def _file_int(config: Mapping[str, Any], key: str) -> int | None:
        value = config.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ProviderConfigError(f"config file field {key!r} must be an integer")
        if value <= 0:
            raise ProviderConfigError(f"config file field {key!r} must be a positive integer")
        return value
