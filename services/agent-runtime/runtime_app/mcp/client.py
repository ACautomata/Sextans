from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sextans_common import InternalToken
from sextans_contracts import MCPError, MCPErrorCode, MCPErrorEnvelope, ToolResultEnvelope

from runtime_app.skills.catalog import ToolCatalog
from runtime_app.tools import ToolContext

logger = logging.getLogger(__name__)

RETRYABLE_ERROR_CODES = frozenset({MCPErrorCode.TIMEOUT, MCPErrorCode.UPSTREAM_UNAVAILABLE})
CALL_BUDGET_GRACE_SECONDS = 1.0


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    url: str
    scope: str
    timeout_seconds: float = 10.0
    max_retries: int = 2
    retry_backoff_seconds: float = 0.2


@dataclass(frozen=True)
class DiscoveredTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)


class McpClientFactory(Protocol):
    def __call__(self, server: McpServerConfig, token: str) -> Any: ...


class FastMcpClientFactory:
    """Builds a FastMCP Streamable HTTP client carrying the internal JWT."""

    def __call__(self, server: McpServerConfig, token: str) -> Any:
        transport = StreamableHttpTransport(
            server.url, headers={"Authorization": f"Bearer {token}"}
        )
        return Client(transport)


@dataclass(frozen=True)
class ObservedToolResult:
    payload: dict[str, Any]
    attempts: tuple[dict[str, Any], ...]


class McpToolClient:
    """Discovers and calls tools on one MCP server with timeout, retry and error envelopes."""

    def __init__(
        self,
        server: McpServerConfig,
        secret: str,
        *,
        client_factory: McpClientFactory | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._server = server
        self._secret = secret
        self._client_factory: McpClientFactory = client_factory or FastMcpClientFactory()
        self._sleep = sleep or asyncio.sleep

    @property
    def server_name(self) -> str:
        return self._server.name

    @property
    def config(self) -> McpServerConfig:
        return self._server

    @property
    def call_budget_seconds(self) -> float:
        """Worst-case duration of call_tool including retries, backoff and transport overhead."""
        server = self._server
        retries = max(0, server.max_retries)
        backoff = sum(server.retry_backoff_seconds * (2**attempt) for attempt in range(retries))
        return server.timeout_seconds * (retries + 1) + backoff + CALL_BUDGET_GRACE_SECONDS

    def _token(
        self,
        tenant_id: str,
        user_id: str,
        request_id: str,
        role: str | None = None,
        context: ToolContext | None = None,
    ) -> str:
        return InternalToken.issue(
            secret=self._secret,
            tenant_id=tenant_id,
            user_id=user_id,
            request_id=request_id,
            scope=self._server.scope,
            ttl_seconds=60,
            role=role,
            actor_kind=context.actor_kind if context is not None else "main_assistant",
            actor_id=context.actor_id if context is not None else "main",
            allowed_tools=context.allowed_tools if context is not None else None,
            teammate_id=context.teammate_id if context is not None else None,
            session_id=context.session_id if context is not None else None,
        )

    async def list_tools(self) -> list[DiscoveredTool]:
        token = self._token("system", "system", "mcp-discovery")
        async with asyncio.timeout(self._server.timeout_seconds):
            client = self._client_factory(self._server, token)
            async with client:
                tools = await client.list_tools()
        return [
            DiscoveredTool(
                name=tool.name,
                description=tool.description or "",
                input_schema=dict(tool.input_schema or {}),
            )
            for tool in tools
        ]

    async def call_tool_observed(
        self, name: str, args: dict[str, Any], context: ToolContext
    ) -> ObservedToolResult:
        token = self._token(
            context.tenant_id,
            context.user_id,
            context.request_id,
            context.role,
            context,
        )
        attempt = 0
        attempts: list[dict[str, Any]] = []
        while True:
            payload = await self._attempt(name, args, token)
            attempts.append({"attempt": attempt + 1, "payload": payload})
            if not self._should_retry(payload) or attempt >= self._server.max_retries:
                return ObservedToolResult(payload, tuple(attempts))
            attempt += 1
            await self._sleep(self._server.retry_backoff_seconds * (2 ** (attempt - 1)))

    async def call_tool(
        self, name: str, args: dict[str, Any], context: ToolContext
    ) -> dict[str, Any]:
        return (await self.call_tool_observed(name, args, context)).payload

    async def _attempt(self, name: str, args: dict[str, Any], token: str) -> dict[str, Any]:
        try:
            async with asyncio.timeout(self._server.timeout_seconds):
                client = self._client_factory(self._server, token)
                async with client:
                    result = await client.call_tool_mcp(name, args)
        except TimeoutError:
            return self._error(MCPErrorCode.TIMEOUT, "该服务响应超时，请稍后重试", retryable=True)
        except Exception:
            logger.exception(
                "mcp call %s on %s failed",
                name,
                self._server.name,
                extra={"tool_name": name, "mcp_server": self._server.name},
            )
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE,
                "该服务暂不可用",
                retryable=True,
                details={"server": self._server.name, "tool": name},
            )
        return self._parse_result(result)

    def _parse_result(self, result: Any) -> dict[str, Any]:
        if getattr(result, "is_error", False):
            text = self._text_of(result)
            if self._is_validation_error(text):
                return self._error(MCPErrorCode.INVALID_INPUT, text or "查询参数不符合要求")
            return self._error(
                MCPErrorCode.UPSTREAM_UNAVAILABLE,
                text or "该服务暂不可用",
                retryable=True,
            )
        structured = getattr(result, "structured_content", None)
        meta = getattr(result, "meta", None)
        declaration_envelope = meta.get("sextans") if isinstance(meta, dict) else None
        if isinstance(structured, dict) and isinstance(declaration_envelope, dict):
            envelope = ToolResultEnvelope.model_validate(declaration_envelope)
            if envelope.data == structured:
                return envelope.model_dump(mode="json")
        if isinstance(structured, dict):
            return structured
        text = self._text_of(result)
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
        return {"ok": True, "content": text}

    @staticmethod
    def _text_of(result: Any) -> str:
        parts: list[str] = []
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
        return "\n".join(parts).strip()

    @staticmethod
    def _is_validation_error(text: str) -> bool:
        lowered = text.lower()
        return "validation error" in lowered or "invalid arguments" in lowered

    @staticmethod
    def _should_retry(payload: dict[str, Any]) -> bool:
        if payload.get("ok") is not False:
            return False
        error = payload.get("error")
        if not isinstance(error, dict):
            return False
        try:
            code = MCPErrorCode(str(error.get("code")))
        except ValueError:
            return False
        return code in RETRYABLE_ERROR_CODES and bool(error.get("retryable", False))

    @staticmethod
    def _error(
        code: MCPErrorCode,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        envelope = MCPErrorEnvelope(
            error=MCPError(code=code, message=message, retryable=retryable, details=details or {})
        )
        return envelope.model_dump(mode="json")


class McpToolResult:
    def __init__(self, payload: dict[str, Any], attempts: tuple[dict[str, Any], ...]) -> None:
        self.payload = payload
        self.attempts = attempts


class McpTool:
    """A discovered MCP tool exposed to the ReAct graph as a ToolInvoker."""

    def __init__(
        self,
        client: McpToolClient,
        name: str,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
    ) -> None:
        self._client = client
        self.name = name
        self.description = description
        self.input_schema = input_schema or {}

    @property
    def timeout_seconds(self) -> float:
        return self._client.call_budget_seconds

    @staticmethod
    def _args(args: dict[str, Any], name: str, context: ToolContext) -> dict[str, Any]:
        request_args = dict(args)
        if name in {"create_team_task", "send_team_message"}:
            request_args["idempotency_key"] = f"{context.session_id}:{context.tool_call_id}"
        if name == "create_teammate":
            request_args["idempotency_key"] = f"{context.session_id}:{context.tool_call_id}"
            request_args["tool_call_id"] = context.tool_call_id
        if name in {"validate_and_publish_formulation", "publish_ranked_candidates"}:
            request_args["operation_id"] = f"{context.session_id}:{context.tool_call_id}"
        return request_args

    async def invoke_observed(self, args: dict[str, Any], context: ToolContext) -> McpToolResult:
        result = await self._client.call_tool_observed(
            self.name, self._args(args, self.name, context), context
        )
        return McpToolResult(result.payload, result.attempts)

    async def invoke(self, args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        return (await self.invoke_observed(args, context)).payload


class McpToolRegistry:
    """Discovers tools via tools/list and exposes catalogued ones to the agent."""

    def __init__(self, clients: Sequence[McpToolClient], catalog: ToolCatalog) -> None:
        self._clients = {client.server_name: client for client in clients}
        self._catalog = catalog
        self._tools: dict[str, McpTool] = {}

    async def discover(self) -> dict[str, McpTool]:
        for server_name, client in self._clients.items():
            try:
                discovered = await client.list_tools()
            except Exception as exc:
                logger.warning("mcp tool discovery failed for %s: %s", server_name, exc)
                self._register_catalog_fallback(server_name, client)
                continue
            for tool in discovered:
                if self._catalog.get(tool.name) is None:
                    continue
                self._tools[tool.name] = McpTool(
                    client, tool.name, tool.description, tool.input_schema
                )
        return dict(self._tools)

    def _register_catalog_fallback(self, server_name: str, client: McpToolClient) -> None:
        for name in self._catalog.names():
            if self._catalog.mcp_server_for(name) == server_name and name not in self._tools:
                self._tools[name] = McpTool(client, name)

    @property
    def server_names(self) -> tuple[str, ...]:
        return tuple(self._clients)

    def invokers(self) -> dict[str, McpTool]:
        return dict(self._tools)
