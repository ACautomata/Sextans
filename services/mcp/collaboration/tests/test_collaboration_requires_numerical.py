from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from collaboration.config import Settings
from collaboration.server import CollaborationMcpServer
from collaboration.tools import CollaborationBoardAdapter


class FakeGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.update_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def request(
        self, task_id: str, path: str, token: str, payload: dict[str, Any] | None = None
    ):
        self.calls.append((path, payload))
        return SimpleNamespace(
            status_code=202,
            json=lambda: {
                "task": {
                    "id": str(uuid4()),
                    "title": payload.get("title", "") if payload else "",
                    "requires_numerical": bool(
                        payload and payload.get("requires_numerical")
                    ),
                },
                "tasks": [
                    {"id": str(uuid4()), "title": "数值任务", "requires_numerical": True},
                    {"id": str(uuid4()), "title": "普通任务", "requires_numerical": False},
                ],
            },
        )

    async def update(
        self, task_id: str, board_task_id: str, token: str, payload: dict[str, Any]
    ):
        self.update_calls.append((task_id, board_task_id, payload))
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"task": {"requires_numerical": True, **payload}},
        )


class FakeErrors:
    def _error(self, code: Any, message: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "code": str(code), "message": message}

    def _response_error(self, response: Any) -> dict[str, Any]:
        return {"ok": False, "status_code": response.status_code}


class TestCollaborationRequiresNumerical:
    async def test_create_forwards_flag_and_list_returns_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_id = str(uuid4())
        monkeypatch.setattr(
            "collaboration.tools.get_access_token",
            lambda: SimpleNamespace(
                claims={"session_id": session_id, "request_id": "req-1"}, token="tok"
            ),
        )
        gateway = FakeGateway()
        adapter = CollaborationBoardAdapter(gateway, FakeErrors())

        result = await adapter.create(
            title="正式求解任务",
            assignee_actor_id="main",
            requires_numerical=True,
        )
        assert result["ok"] is True
        assert gateway.calls[-1][0] == "team-tasks"
        body = gateway.calls[-1][1]
        assert body is not None and body["requires_numerical"] is True

        default_result = await adapter.create(
            title="普通任务", assignee_actor_id="main"
        )
        default_body = gateway.calls[-1][1]
        assert default_result["ok"] is True
        assert default_body is not None and default_body["requires_numerical"] is False

        listed = await adapter.list()
        assert listed["ok"] is True
        assert [t["requires_numerical"] for t in listed["tasks"]] == [True, False]

        with pytest.raises(TypeError):
            await adapter.update(
                task_id=str(uuid4()),
                expected_version=1,
                status="completed",
                requires_numerical=False,
            )

    async def test_fastmcp_schemas_expose_create_only_flag(self) -> None:
        settings = Settings(
            internal_jwt_secret="test-internal-jwt-secret",
            control_plane_url="http://127.0.0.1:9",
        )
        mcp = CollaborationMcpServer(settings, FakeGateway()).build()
        create_tool = await mcp.get_tool("create_team_task")
        update_tool = await mcp.get_tool("update_team_task")
        create_schema = create_tool.parameters
        update_schema = update_tool.parameters
        assert "requires_numerical" in create_schema["properties"]
        prop = create_schema["properties"]["requires_numerical"]
        assert prop["type"] == "boolean"
        assert prop.get("default", False) is False
        assert "requires_numerical" not in create_schema.get("required", [])
        assert "requires_numerical" not in update_schema["properties"]
