from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from langchain_core.language_models.chat_models import BaseChatModel
from runtime.app.skills.catalog import ToolCatalog
from sextans.evals.adapter.chat_model import EvalChatModel
from sextans.evals.adapter.dataset_files import JsonlDatasetStore
from sextans.evals.adapter.replay_chat import ReplayChatProvider
from sextans.evals.application.protocol import ToolProtocol
from sextans.llm.provider import (
    ChatModel,
    LLMProvider,
    ModelEndpoint,
    ModelPurpose,
    ProviderSettings,
)

PROVIDER_CHOICES = ("env", "replay", "scripted")
REPLAY_BASE_URL = "http://replay.local/v1"
REPLAY_MODEL_NAME = "replay-model"


@dataclass(frozen=True)
class EvalModelBundle:
    """The main and auto-review chat models used for one evaluation run."""

    main: BaseChatModel
    review: BaseChatModel
    provider_label: str
    model_label: str
    closer: Callable[[], Awaitable[None]] | None = None

    async def aclose(self) -> None:
        if self.closer is not None:
            await self.closer()


class EvalModelFactory:
    """Builds evaluation chat models from the shared LLM provider or replay fixtures."""

    def __init__(
        self,
        catalog: ToolCatalog | None = None,
        datasets_dir: Path | None = None,
    ) -> None:
        self._catalog = catalog or ToolCatalog.default()
        self._datasets_dir = datasets_dir

    def build(
        self,
        provider_kind: str,
        protocol: ToolProtocol | str = ToolProtocol.LEGACY_JSON,
    ) -> EvalModelBundle:
        resolved = ToolProtocol.parse(protocol)
        if provider_kind == "env":
            return self._env_bundle(resolved)
        if provider_kind == "replay":
            return self._replay_bundle(resolved)
        if provider_kind == "scripted":
            return self._scripted_bundle(resolved)
        raise ValueError(
            f"unknown provider {provider_kind!r}; expected one of {', '.join(PROVIDER_CHOICES)}"
        )

    def _env_bundle(self, protocol: ToolProtocol) -> EvalModelBundle:
        provider = LLMProvider.from_env()
        main_chat = provider.chat_model(ModelPurpose.AGENT_MAIN)
        review_chat = provider.chat_model(ModelPurpose.AUTO_REVIEW)
        return EvalModelBundle(
            main=EvalChatModel(main_chat, self._catalog, protocol=protocol),
            review=EvalChatModel(review_chat, self._catalog, protocol=protocol),
            provider_label=provider.settings.provider.value,
            model_label=f"{main_chat.model_name} / {review_chat.model_name}",
            closer=provider.aclose,
        )

    def _replay_bundle(self, protocol: ToolProtocol) -> EvalModelBundle:
        datasets_dir = self._datasets_dir or JsonlDatasetStore.default().directory
        datasets, review = JsonlDatasetStore(datasets_dir).load_all()
        cases = [case for dataset in datasets.values() for case in dataset.cases]
        provider = ReplayChatProvider(cases, review.samples)
        main_chat = ChatModel(
            provider,
            ModelEndpoint(
                purpose=ModelPurpose.AGENT_MAIN,
                base_url=REPLAY_BASE_URL,
                model=REPLAY_MODEL_NAME,
            ),
        )
        review_chat = ChatModel(
            provider,
            ModelEndpoint(
                purpose=ModelPurpose.AUTO_REVIEW,
                base_url=REPLAY_BASE_URL,
                model=REPLAY_MODEL_NAME,
            ),
        )
        return EvalModelBundle(
            main=EvalChatModel(main_chat, self._catalog, protocol=protocol),
            review=EvalChatModel(review_chat, self._catalog, protocol=protocol),
            provider_label="replay",
            model_label=REPLAY_MODEL_NAME,
        )

    def _scripted_bundle(self, protocol: ToolProtocol) -> EvalModelBundle:
        settings = ProviderSettings.from_env(
            {
                "ALLOW_DEV_DEFAULTS": "true",
                "LLM_PROVIDER": "scripted",
                "FAKE_LLM_DELAY_SECONDS": "0",
            }
        )
        provider = LLMProvider.from_settings(settings)
        main_chat = provider.chat_model(ModelPurpose.AGENT_MAIN)
        review_chat = provider.chat_model(ModelPurpose.AUTO_REVIEW)
        return EvalModelBundle(
            main=EvalChatModel(main_chat, self._catalog, protocol=protocol),
            review=EvalChatModel(review_chat, self._catalog, protocol=protocol),
            provider_label="scripted",
            model_label=main_chat.model_name,
            closer=provider.aclose,
        )
