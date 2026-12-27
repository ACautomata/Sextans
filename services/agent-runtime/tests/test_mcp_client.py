from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import pytest
from runtime.app.mcp.client import (
    McpServerConfig,
    McpToolClient,
    McpToolRegistry,
)
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.tools import ToolContext
from sextans.common import InternalToken

SECRET = "test-internal-jwt-secret-for-runtime-mcp"
CONTEXT = ToolContext(
    tenant_id="0190f000-0000-7000-8000-000000000001",
    user_id="0190f000-0000-7000-8000-000000000002",
    session_id="0190f000-0000-7000-8000-000000000003",
    request_id="req-1",
    tool_call_id="call-1",
)


@dataclass
class FakeText:
    text: str


@dataclass
class FakeTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)


@dataclass
class FakeResult:
    is_error: bool = False
    structured_content: dict[str, Any] | None = None
    content: list[Any] = field(default_factory=list)


class FakeMcpClient:
    """Stands in for fastmcp.Client: records tokens and replays scripted results."""

    def __init__(self, factory: FakeClientFactory, token: str) -> None:
        self._factory = factory
        self.token = token

    async def __aenter__(self) -> FakeMcpClient:
        self._factory.tokens.append(self.token)
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def list_tools(self) -> list[FakeTool]:
        if self._factory.list_delay_seconds > 0:
            await asyncio.sleep(self._factory.list_delay_seconds)
        if self._factory.list_error is not None:
            raise self._factory.list_error
        return self._factory.tools

    async def call_tool_mcp(self, name: str, arguments: dict[str, Any]) -> FakeResult:
        self._factory.calls.append((name, arguments))
        outcome = self._factory.responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return await outcome()
        return outcome


class FakeClientFactory:
    def __init__(
        self,
        responses: list[Any] | None = None,
        tools: list[FakeTool] | None = None,
        list_error: BaseException | None = None,
        list_delay_seconds: float = 0.0,
    ) -> None:
        self.responses: list[Any] = list(responses or [])
        self.tools = tools or []
        self.list_error = list_error
        self.list_delay_seconds = list_delay_seconds
        self.tokens: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, server: McpServerConfig, token: str) -> FakeMcpClient:
        return FakeMcpClient(self, token)


class TestMcpClient:
    def make_client(self, factory: FakeClientFactory, **overrides: Any) -> McpToolClient:
        server = McpServerConfig(
            name="compound",
            url="http://compound.local/mcp",
            scope="mcp:compound",
            timeout_seconds=overrides.pop("timeout_seconds", 1.0),
            max_retries=overrides.pop("max_retries", 2),
            retry_backoff_seconds=overrides.pop("retry_backoff_seconds", 0.0),
        )
        return McpToolClient(
            server,
            SECRET,
            client_factory=factory,
            sleep=overrides.pop("sleep", self._no_sleep),
        )

    async def _no_sleep(self, _seconds: float) -> None:
        return None

    async def test_discover_tools_lists_server_tools_with_internal_token(self) -> None:
        factory = FakeClientFactory(
            tools=[
                FakeTool(
                    name="search_compounds", description="检索", input_schema={"type": "object"}
                )
            ]
        )
        client = self.make_client(factory)
        tools = await client.list_tools()
        assert [tool.name for tool in tools] == ["search_compounds"]
        assert tools[0].description == "检索"
        claims = InternalToken.verify(
            factory.tokens[0], secret=SECRET, required_scope="mcp:compound"
        )
        assert claims["tenant_id"]

    async def test_call_tool_returns_structured_payload_and_issues_tenant_token(self) -> None:
        factory = FakeClientFactory(
            responses=[FakeResult(structured_content={"ok": True, "items": [], "total": 0})]
        )
        client = self.make_client(factory)
        payload = await client.call_tool("search_compounds", {"query": "丙烷"}, CONTEXT)
        assert payload == {"ok": True, "items": [], "total": 0}
        assert factory.calls == [("search_compounds", {"query": "丙烷"})]
        claims = InternalToken.verify(
            factory.tokens[0], secret=SECRET, required_scope="mcp:compound"
        )
        assert claims["tenant_id"] == CONTEXT.tenant_id
        assert claims["user_id"] == CONTEXT.user_id
        assert claims["request_id"] == CONTEXT.request_id

    async def test_call_tool_parses_json_text_when_no_structured_content(self) -> None:
        factory = FakeClientFactory(
            responses=[FakeResult(content=[FakeText(text=json.dumps({"ok": True, "items": []}))])]
        )
        payload = await self.make_client(factory).call_tool(
            "search_compounds", {"query": "x"}, CONTEXT
        )
        assert payload == {"ok": True, "items": []}

    async def test_retries_timeout_envelope_then_succeeds(self) -> None:
        timeout = FakeResult(
            structured_content={
                "ok": False,
                "error": {"code": "TIMEOUT", "message": "超时", "retryable": True, "details": {}},
            }
        )
        success = FakeResult(structured_content={"ok": True, "items": [], "total": 0})
        factory = FakeClientFactory(responses=[timeout, success])
        payload = await self.make_client(factory).call_tool(
            "search_compounds", {"query": "x"}, CONTEXT
        )
        assert payload["ok"] is True
        assert len(factory.calls) == 2

    async def test_does_not_retry_invalid_input(self) -> None:
        invalid = FakeResult(
            structured_content={
                "ok": False,
                "error": {
                    "code": "INVALID_INPUT",
                    "message": "参数错误",
                    "retryable": False,
                    "details": {},
                },
            }
        )
        factory = FakeClientFactory(responses=[invalid])
        payload = await self.make_client(factory).call_tool(
            "search_compounds", {"query": ""}, CONTEXT
        )
        assert payload["error"]["code"] == "INVALID_INPUT"
        assert len(factory.calls) == 1

    async def test_returns_upstream_unavailable_after_retries_exhausted(self) -> None:
        factory = FakeClientFactory(responses=[ConnectionError("down")] * 5)
        payload = await self.make_client(factory, max_retries=2).call_tool(
            "search_compounds", {"query": "x"}, CONTEXT
        )
        assert payload["ok"] is False
        assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert payload["error"]["retryable"] is True
        assert len(factory.calls) == 3

    async def test_transport_exception_omits_raw_error_and_logs_traceback(self, caplog) -> None:
        secret = "socket connect to 10.1.2.3:9000 refused"
        factory = FakeClientFactory(responses=[ConnectionError(secret)])
        client = self.make_client(factory, max_retries=0)
        with caplog.at_level(logging.ERROR, logger="runtime.app.mcp.client"):
            payload = await client.call_tool("search_compounds", {"query": "x"}, CONTEXT)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert payload["error"]["message"] == "该服务暂不可用"
        serialized = json.dumps(payload, ensure_ascii=False)
        assert secret not in serialized
        assert "ConnectionError" not in serialized
        failures = [
            record
            for record in caplog.records
            if record.name == "runtime.app.mcp.client" and record.exc_info is not None
        ]
        assert len(failures) == 1
        assert secret in str(failures[0].exc_info)
        assert "search_compounds" in failures[0].getMessage()

    async def test_transport_timeout_maps_to_timeout_code(self) -> None:
        async def slow() -> FakeResult:
            await asyncio.sleep(1.0)
            return FakeResult(structured_content={"ok": True})

        factory = FakeClientFactory(responses=[slow, slow, slow])
        payload = await self.make_client(factory, timeout_seconds=0.01, max_retries=1).call_tool(
            "search_compounds", {"query": "x"}, CONTEXT
        )
        assert payload["ok"] is False
        assert payload["error"]["code"] == "TIMEOUT"
        assert payload["error"]["retryable"] is True
        assert len(factory.calls) == 2

    async def test_protocol_error_maps_to_contract_error_envelope(self) -> None:
        validation = FakeResult(
            is_error=True, content=[FakeText(text="1 validation error for search_compounds")]
        )
        factory = FakeClientFactory(responses=[validation])
        payload = await self.make_client(factory).call_tool(
            "search_compounds", {"query": 1}, CONTEXT
        )
        assert payload["error"]["code"] == "INVALID_INPUT"
        assert payload["error"]["retryable"] is False

        crash = FakeResult(is_error=True, content=[FakeText(text="internal server error")])
        factory = FakeClientFactory(responses=[crash, crash, crash])
        payload = await self.make_client(factory, max_retries=0).call_tool(
            "search_compounds", {"query": "x"}, CONTEXT
        )
        assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"

    async def test_registry_filters_discovered_tools_to_catalog(self) -> None:
        factory = FakeClientFactory(
            tools=[
                FakeTool(name="search_compounds"),
                FakeTool(name="get_compound"),
                FakeTool(name="import_compounds"),
                FakeTool(name="unknown_tool"),
            ]
        )
        registry = McpToolRegistry([self.make_client(factory)], ToolCatalog.default())
        discovered = await registry.discover()
        assert set(discovered) == {"search_compounds", "get_compound"}
        assert set(registry.invokers()) == {"search_compounds", "get_compound"}

    async def test_discovery_times_out_when_server_hangs(self) -> None:
        factory = FakeClientFactory(list_delay_seconds=1.0)
        client = self.make_client(factory, timeout_seconds=0.01)
        with pytest.raises(TimeoutError):
            await client.list_tools()

        registry = McpToolRegistry([client], ToolCatalog.default())
        discovered = await registry.discover()
        assert set(discovered) == {"search_compounds", "get_compound"}

    async def test_registry_falls_back_to_catalog_tools_when_discovery_fails(self) -> None:
        factory = FakeClientFactory(list_error=ConnectionError("down"))
        registry = McpToolRegistry([self.make_client(factory)], ToolCatalog.default())
        discovered = await registry.discover()
        assert set(discovered) == {"search_compounds", "get_compound"}
        payload = await registry.invokers()["search_compounds"].invoke({"query": "x"}, CONTEXT)
        assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"
