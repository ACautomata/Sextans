from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from sextans.common import InternalToken

from runtime.app.compaction.model import (
    DEFAULT_TAIL_FRACTION,
    DEFAULT_TRIGGER_FRACTION,
    CompactionConfig,
)

logger = logging.getLogger(__name__)

DEFAULT_SETTINGS_CACHE_TTL_SECONDS = 5.0
DEFAULT_SETTINGS_TIMEOUT_SECONDS = 2.0
DEFAULT_FRACTION_LABEL = f"{DEFAULT_TRIGGER_FRACTION:.2f}/{DEFAULT_TAIL_FRACTION:.2f}"


class CompactionSettingsPayloadError(ValueError):
    """Raised when the internal API payload carries no valid user compaction setting."""


@dataclass(frozen=True)
class UserCompactionSettings:
    """One user's 压缩阈值 and 保留比例, validated like the deployment defaults."""

    trigger_fraction: float = DEFAULT_TRIGGER_FRACTION
    tail_fraction: float = DEFAULT_TAIL_FRACTION

    def __post_init__(self) -> None:
        CompactionConfig(
            trigger_fraction=self.trigger_fraction,
            tail_fraction=self.tail_fraction,
        )

    @classmethod
    def default(cls) -> UserCompactionSettings:
        return cls()

    @classmethod
    def from_envelope(cls, payload: Any) -> UserCompactionSettings:
        if not isinstance(payload, Mapping):
            raise CompactionSettingsPayloadError("compaction settings payload must be an object")
        body = payload.get("compaction_settings")
        if not isinstance(body, Mapping):
            raise CompactionSettingsPayloadError("compaction settings payload is missing")
        return cls(
            trigger_fraction=cls._number(body.get("trigger_fraction"), "trigger_fraction"),
            tail_fraction=cls._number(body.get("tail_fraction"), "tail_fraction"),
        )

    @staticmethod
    def _number(value: Any, name: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CompactionSettingsPayloadError(f"compaction {name} must be a number")
        number = float(value)
        if not math.isfinite(number):
            raise CompactionSettingsPayloadError(f"compaction {name} must be finite")
        return number


@dataclass(frozen=True)
class CachedCompactionSettings:
    """One briefly cached user setting and the monotonic time it was fetched."""

    settings: UserCompactionSettings
    fetched_at: float


class HttpCompactionSettingsClient:
    """Reads one user's compaction setting over the control-plane internal API."""

    SCOPE = "runtime:compaction-settings"

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        ttl_seconds: float = DEFAULT_SETTINGS_CACHE_TTL_SECONDS,
        timeout_seconds: float = DEFAULT_SETTINGS_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_url = base_url
        self._secret = secret
        self._transport = transport
        self._ttl_seconds = ttl_seconds
        self._timeout_seconds = timeout_seconds
        self._clock = clock
        self._cache: dict[str, CachedCompactionSettings] = {}

    async def settings_for(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        request_id: str,
    ) -> UserCompactionSettings:
        key = f"{tenant_id}:{user_id}"
        cached = self._cache.get(key)
        if cached is not None and self._clock() - cached.fetched_at < self._ttl_seconds:
            return cached.settings
        settings = await self._fetch(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            request_id=request_id,
        )
        if settings is None:
            return UserCompactionSettings.default()
        self._cache[key] = CachedCompactionSettings(
            settings=settings, fetched_at=self._clock()
        )
        return settings

    async def _fetch(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        request_id: str,
    ) -> UserCompactionSettings | None:
        if not tenant_id or not user_id:
            logger.warning(
                "compaction settings request missing identity, falling back to defaults %s",
                DEFAULT_FRACTION_LABEL,
            )
            return None
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=tenant_id,
            user_id=user_id,
            request_id=request_id,
            scope=self.SCOPE,
            session_id=session_id,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                transport=self._transport,
                timeout=httpx.Timeout(self._timeout_seconds),
            ) as client:
                response = await client.get(
                    f"/internal/users/{user_id}/compaction-settings",
                    headers={"Authorization": f"Bearer {token}"},
                )
            response.raise_for_status()
            return UserCompactionSettings.from_envelope(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "compaction settings read failed for user %s, falling back to defaults %s: %s",
                user_id,
                DEFAULT_FRACTION_LABEL,
                exc,
            )
            return None
