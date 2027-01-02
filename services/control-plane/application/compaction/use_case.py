from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from application.compaction.model import CompactionSetting
from application.compaction.repository import CompactionSettingRepository


class ReadCompactionSetting:
    """Returns a user's persisted setting, or the system default when never saved."""

    def __init__(self, settings: CompactionSettingRepository) -> None:
        self._settings = settings

    def execute(self, *, tenant_id: UUID, user_id: UUID) -> CompactionSetting:
        setting = self._settings.find_for_user(tenant_id, user_id)
        return setting if setting is not None else CompactionSetting.default()


class SaveCompactionSetting:
    """Validates and persists the two configurable compaction fractions for one user."""

    def __init__(self, settings: CompactionSettingRepository) -> None:
        self._settings = settings

    def execute(
        self, *, tenant_id: UUID, user_id: UUID, payload: Mapping[str, object]
    ) -> CompactionSetting:
        setting = CompactionSetting.from_payload(payload)
        return self._settings.save_for_user(tenant_id, user_id, setting)
