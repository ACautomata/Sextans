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
                    "detail": payload.get("detail", "") if payload else "",
                    "assignee_actor_id": "main",
                },
                "tasks": [
                    {"id": str(uuid4()), "title": "求解吸附自由能"},
                    {"id": str(uuid4()), "title": "整理背景文献"},
                ],
            },
        )

    async def update(
        self, task_id: str, board_task_id: str, token: str, payload: dict[str, Any]
    ):
        self.update_calls.append((task_id, board_task_id, payload))
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"task": {"id": board_task_id, **payload}},
        )


class FakeErrors:
    def _error(self, code: Any, message: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "code": str(code), "message": message}

    def _response_error(self, response: Any) -> dict[str, Any]:
        return {"ok": False, "status_code": response.status_code}


class TestCollaborationBoardAdapter:
    async def test_create_payload_and_list_omit_numerical_requirement_flag(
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
            title="求解吸附自由能",
            assignee_actor_id="main",
            detail="正式数值计算任务",
        )
        assert result["ok"] is True
        assert gateway.calls[-1][0] == "team-tasks"
        body = gateway.calls[-1][1]
        assert body is not None
        assert body["title"] == "求解吸附自由能"
        assert body["assignee_actor_id"] == "main"
        assert "requires_numerical" not in body

        listed = await adapter.list()
        assert listed["ok"] is True
        assert [task["title"] for task in listed["tasks"]] == ["求解吸附自由能", "整理背景文献"]

        with pytest.raises(TypeError):
            await adapter.create(
                title="求解吸附自由能",
                assignee_actor_id="main",
                requires_numerical=True,
            )
        with pytest.raises(TypeError):
            await adapter.update(
                task_id=str(uuid4()),
                expected_version=1,
                status="completed",
                requires_numerical=False,
            )

    async def test_fastmcp_schemas_do_not_expose_numerical_requirement_flag(self) -> None:
        settings = Settings(
            internal_jwt_secret="test-internal-jwt-secret",
            control_plane_url="http://127.0.0.1:9",
        )
        mcp = CollaborationMcpServer(settings, FakeGateway()).build()
        create_tool = await mcp.get_tool("create_team_task")
        update_tool = await mcp.get_tool("update_team_task")
        assert "requires_numerical" not in create_tool.parameters["properties"]
        assert "requires_numerical" not in create_tool.parameters.get("required", [])
        assert "requires_numerical" not in update_tool.parameters["properties"]
