from __future__ import annotations

import json
from uuid import UUID

import httpx

from memory.application.hot_note.model import ActorIdentity
from memory.application.index.model import MemoryIndexForbidden, MemoryIndexNotFound
from memory.application.index.raw import RawRecordRead


class ControlPlaneRawReader:
    """Delegates raw-object authorization to #116 instead of copying archive policy."""

    def __init__(self, base_url: str, token) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token

    async def read(
        self, identity: ActorIdentity, session_id: UUID, record_id: UUID
    ) -> RawRecordRead:
        headers = {"Authorization": f"Bearer {self._token(identity, session_id)}"}
        url = f"{self._base_url}/internal/research-tasks/{session_id}/raw-records/{record_id}"
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(url, headers=headers)
        if response.status_code in (401, 403):
            raise MemoryIndexForbidden("raw archive denied the real user scope")
        if response.status_code == 404:
            raise MemoryIndexNotFound(str(record_id))
        response.raise_for_status()
        data = response.json()
        content = data["content"]
        return RawRecordRead(
            record_id=UUID(data["record_id"]),
            sequence=data["sequence"],
            sha256=data["sha256"],
            content=content,
            content_json=json.loads(content),
            integrity_verified=True,
        )
