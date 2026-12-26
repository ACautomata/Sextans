from __future__ import annotations

from typing import Any

import httpx


class ControlPlaneCollaborationGateway:
    def __init__(self, base_url: str, client: httpx.AsyncClient | None = None) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._owned: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        if self._owned is None:
            self._owned = httpx.AsyncClient(timeout=5.0)
        return self._owned

    async def create(self, task_id: str, token: str, payload: dict[str, Any]) -> httpx.Response:
        return await self._http().post(
            f"{self._base_url}/internal/research-tasks/{task_id}/teammates",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )

    async def get(self, task_id: str, teammate_id: str, token: str) -> httpx.Response:
        return await self._http().get(
            f"{self._base_url}/internal/research-tasks/{task_id}/teammates/{teammate_id}",
            headers={"Authorization": f"Bearer {token}"},
        )

    async def ready(self) -> bool:
        try:
            response = await self._http().get(f"{self._base_url}/readyz")
        except httpx.HTTPError:
            return False
        return response.status_code == 200
    async def request(self, task_id: str, path: str, token: str, payload=None) -> httpx.Response:
        url = f"{self._base_url}/internal/research-tasks/{task_id}/{path}"
        if payload is None:
            return await self._http().get(url, headers={"Authorization": f"Bearer {token}"})
        return await self._http().post(
            url, json=payload, headers={"Authorization": f"Bearer {token}"}
        )

    async def update(
        self, task_id: str, board_task_id: str, token: str, payload: dict
    ) -> httpx.Response:
        return await self._http().patch(
            f"{self._base_url}/internal/research-tasks/{task_id}/team-tasks/{board_task_id}",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )

    async def aclose(self) -> None:
        if self._owned is not None:
            await self._owned.aclose()
            self._owned = None
