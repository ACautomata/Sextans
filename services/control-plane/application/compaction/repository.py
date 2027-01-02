from __future__ import annotations

from typing import Protocol
from uuid import UUID

from application.compaction.model import CompactionSetting


class CompactionSettingRepository(Protocol):
    def find_for_user(self, tenant_id: UUID, user_id: UUID) -> CompactionSetting | None: ...

    def save_for_user(
        self, tenant_id: UUID, user_id: UUID, setting: CompactionSetting
    ) -> CompactionSetting: ...
