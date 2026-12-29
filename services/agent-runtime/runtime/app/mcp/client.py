from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sextans.common import InternalToken
from sextans.contracts import MCPError, MCPErrorCode, MCPErrorEnvelope, ToolResultEnvelope

from runtime.app.skills.catalog import ToolCatalog
from runtime.app.tools import ToolContext

logger = logging.getLogger(__name__)

RETRYABLE_ERROR_CODES = frozenset({MCPErrorCode.TIMEOUT, MCPErrorCode.UPSTREAM_UNAVAILABLE})
CALL_BUDGET_GRACE_SECONDS = 1.0
MAX_MCP_RETRIES = 10
MIN_RETRY_ATTEMPT_RATIO = 0.5


class McpCallBudgetConfigError(ValueError):
    """Raised when MCP timeout, retry or whole-call budget settings are invalid."""


class FailureKind(StrEnum):
    """Why an MCP attempt failed, which decides how it may be retried."""

    CONNECTION = "connection"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    REJECTED = "rejected"


@dataclass(frozen=True)
class AttemptOutcome:
    payload: dict[str, Any]
    failure: FailureKind | None = None


class TransportFailureClassifier:
    """Maps transport exceptions to failure kinds without leaking raw errors."""

    CONNECTION_EXCEPTION_NAMES = frozenset(
        {
            "ConnectError",
            "ConnectTimeout",
            "NewConnectionError",
            "ConnectionError",
            "ConnectionRefusedError",
            "ConnectionResetError",
            "ConnectionAbortedError",
            "BrokenPipeError",
        }
    )
    TIMEOUT_EXCEPTION_NAMES = frozenset(
        {"TimeoutError", "TimeoutException", "ReadTimeout", "WriteTimeout", "PoolTimeout"}
    )

    def classify(self, exc: BaseException) -> FailureKind:
        names = {base.__name__ for base in type(exc).__mro__}
        if isinstance(exc, ConnectionError) or names & self.CONNECTION_EXCEPTION_NAMES:
            return FailureKind.CONNECTION
        if isinstance(exc, TimeoutError) or names & self.TIMEOUT_EXCEPTION_NAMES:
            return FailureKind.TIMEOUT
        if isinstance(exc, OSError):
            return FailureKind.CONNECTION
        status = self._status_code(exc)
        if status is not None:
            if status >= 500 or status in {408, 429}:
                return FailureKind.SERVER_ERROR
            if 400 <= status < 500:
                return FailureKind.REJECTED
        return FailureKind.SERVER_ERROR

    @staticmethod
    def _status_code(exc: BaseException) -> int | None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        return status if isinstance(status, int) else None


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    url: str
    scope: str
    timeout_seconds: float = 10.0
    max_retries: int = 2
    retry_backoff_seconds: float = 0.2
    call_budget_seconds: float | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise McpCallBudgetConfigError(
                f"MCP {self.name} timeout_seconds must be a positive finite number, "
                f"got {self.timeout_seconds!r}"
            )
        if not 0 <= self.max_retries <= MAX_MCP_RETRIES:
            raise McpCallBudgetConfigError(
                f"MCP {self.name} max_retries must be between 0 and {MAX_MCP_RETRIES}, "
                f"got {self.max_retries!r}"
            )
        if not math.isfinite(self.retry_backoff_seconds) or self.retry_backoff_seconds < 0:
            raise McpCallBudgetConfigError(
                f"MCP {self.name} retry_backoff_seconds must be a non-negative finite number, "
                f"got {self.retry_backoff_seconds!r}"
            )
        if self.call_budget_seconds is not None:
            if not math.isfinite(self.call_budget_seconds) or self.call_budget_seconds <= 0:
                raise McpCallBudgetConfigError(
                    f"MCP {self.name} call_budget_seconds must be a positive finite number, "
                    f"got {self.call_budget_seconds!r}"
                )
            if self.call_budget_seconds < self.timeout_seconds:
                raise McpCallBudgetConfigError(
                    f"MCP {self.name} call_budget_seconds ({self.call_budget_seconds}) must be "
                    f">= timeout_seconds ({self.timeout_seconds})"
                )

    @property
    def worst_case_seconds(self) -> float:
        retries = self.max_retries
        backoff = sum(
            self.retry_backoff_seconds * (2**attempt) for attempt in range(retries)
        )
        return self.timeout_seconds * (retries + 1) + backoff

    @property
    def resolved_call_budget_seconds(self) -> float:
        if self.call_budget_seconds is not None:
            return self.call_budget_seconds
        return self.worst_case_seconds + CALL_BUDGET_GRACE_SECONDS

    @property
    def minimum_attempt_seconds(self) -> float:
        return self.timeout_seconds * MIN_RETRY_ATTEMPT_RATIO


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
    """Discovers and calls tools on one MCP server within a shared call deadline."""

    def __init__(
        self,
        server: McpServerConfig,
        secret: str,
        *,
        client_factory: McpClientFactory | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._server = server
        self._secret = secret
        self._client_factory: McpClientFactory = client_factory or FastMcpClientFactory()
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic
        self._failure_classifier = TransportFailureClassifier()

    @property
    def server_name(self) -> str:
        return self._server.name

    @property
    def config(self) -> McpServerConfig:
        return self._server

    @property
    def call_budget_seconds(self) -> float:
        """Outer tool timeout: whole-call deadline plus scheduling grace for the caller."""
        return self._server.resolved_call_budget_seconds + CALL_BUDGET_GRACE_SECONDS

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
        self,
        name: str,
        args: dict[str, Any],
        context: ToolContext,
        *,
        replay_safe: bool = True,
    ) -> ObservedToolResult:
        token = self._token(
            context.tenant_id,
            context.user_id,
            context.request_id,
            context.role,
            context,
        )
        deadline = self._clock() + self._server.resolved_call_budget_seconds
        attempt = 0
        attempts: list[dict[str, Any]] = []
        while True:
            remaining = deadline - self._clock()
            if not self._can_start_attempt(remaining, attempt):
                return ObservedToolResult(self._terminal_payload(attempts, name), tuple(attempts))
            outcome = await self._attempt(
                name, args, token, min(self._server.timeout_seconds, remaining)
            )
            attempts.append({"attempt": attempt + 1, "payload": outcome.payload})
            if not self._should_retry(outcome, replay_safe=replay_safe, attempt=attempt):
                return ObservedToolResult(outcome.payload, tuple(attempts))
            delay = self._backoff_delay(attempt)
            if not self._retry_fits(deadline - self._clock(), delay):
                return ObservedToolResult(outcome.payload, tuple(attempts))
            if delay > 0:
                await self._sleep(delay)
            attempt += 1

    async def call_tool(
        self,
        name: str,
        args: dict[str, Any],
        context: ToolContext,
        *,
        replay_safe: bool = True,
    ) -> dict[str, Any]:
        return (
            await self.call_tool_observed(name, args, context, replay_safe=replay_safe)
        ).payload

    def _can_start_attempt(self, remaining: float, attempt: int) -> bool:
        if attempt == 0:
            return remaining > 0
        return remaining >= self._server.minimum_attempt_seconds

    def _retry_fits(self, remaining: float, delay: float) -> bool:
        return delay <= remaining and remaining - delay >= self._server.minimum_attempt_seconds

    def _backoff_delay(self, attempt: int) -> float:
        return self._server.retry_backoff_seconds * (2**attempt)

    def _terminal_payload(
        self, attempts: list[dict[str, Any]], name: str
    ) -> dict[str, Any]:
        if attempts:
            payload = attempts[-1]["payload"]
            if isinstance(payload, dict):
                return payload
        return self._transport_error(FailureKind.TIMEOUT, name)

    async def _attempt(
        self, name: str, args: dict[str, Any], token: str, timeout_seconds: float
    ) -> AttemptOutcome:
        try:
            async with asyncio.timeout(timeout_seconds):
                client = self._client_factory(self._server, token)
                async with client:
                    result = await client.call_tool_mcp(name, args)
        except TimeoutError:
            return AttemptOutcome(
                self._error(MCPErrorCode.TIMEOUT, "该服务响应超时，请稍后重试", retryable=True),
                FailureKind.TIMEOUT,
            )
        except Exception as exc:
            kind = self._failure_classifier.classify(exc)
            logger.exception(
                "mcp call %s on %s failed",
                name,
                self._server.name,
                extra={"tool_name": name, "mcp_server": self._server.name},
            )
            return AttemptOutcome(self._transport_error(kind, name), kind)
        return self._parse_result(result)

    def _transport_error(self, kind: FailureKind, name: str) -> dict[str, Any]:
        if kind is FailureKind.TIMEOUT:
            return self._error(MCPErrorCode.TIMEOUT, "该服务响应超时，请稍后重试", retryable=True)
        return self._error(
            MCPErrorCode.UPSTREAM_UNAVAILABLE,
            "该服务暂不可用",
            retryable=kind is not FailureKind.REJECTED,
            details={"server": self._server.name, "tool": name},
        )

    def _parse_result(self, result: Any) -> AttemptOutcome:
        if getattr(result, "is_error", False):
            text = self._text_of(result)
            if self._is_validation_error(text):
                return AttemptOutcome(
                    self._error(MCPErrorCode.INVALID_INPUT, text or "查询参数不符合要求"),
                    FailureKind.REJECTED,
                )
            return AttemptOutcome(
                self._error(
                    MCPErrorCode.UPSTREAM_UNAVAILABLE,
                    text or "该服务暂不可用",
                    retryable=True,
                ),
                FailureKind.SERVER_ERROR,
            )
        structured = getattr(result, "structured_content", None)
        meta = getattr(result, "meta", None)
        declaration_envelope = meta.get("sextans") if isinstance(meta, dict) else None
        payload: dict[str, Any] | None = None
        if isinstance(structured, dict) and isinstance(declaration_envelope, dict):
            envelope = ToolResultEnvelope.model_validate(declaration_envelope)
            if envelope.data == structured:
                payload = envelope.model_dump(mode="json")
        if payload is None and isinstance(structured, dict):
            payload = structured
        if payload is None:
            text = self._text_of(result)
            if text:
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    payload = parsed
            if payload is None:
                payload = {"ok": True, "content": text}
        return AttemptOutcome(payload, self._payload_failure(payload))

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
    def _payload_failure(payload: dict[str, Any]) -> FailureKind | None:
        if payload.get("ok") is not False:
            return None
        error = payload.get("error")
        if not isinstance(error, dict):
            return FailureKind.REJECTED
        try:
            code = MCPErrorCode(str(error.get("code")))
        except ValueError:
            return FailureKind.REJECTED
        if code not in RETRYABLE_ERROR_CODES or not bool(error.get("retryable", False)):
            return FailureKind.REJECTED
        if code is MCPErrorCode.TIMEOUT:
            return FailureKind.TIMEOUT
        return FailureKind.SERVER_ERROR

    def _should_retry(
        self, outcome: AttemptOutcome, *, replay_safe: bool, attempt: int
    ) -> bool:
        if outcome.failure is None:
            return False
        if attempt >= self._server.max_retries:
            return False
        if outcome.failure is FailureKind.CONNECTION:
            return True
        if outcome.failure is FailureKind.REJECTED:
            return False
        return replay_safe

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

    IDEMPOTENCY_ARGUMENTS = ("idempotency_key", "operation_id")

    def __init__(
        self,
        client: McpToolClient,
        name: str,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
        *,
        side_effecting: bool = False,
    ) -> None:
        self._client = client
        self.name = name
        self.description = description
        self.input_schema = input_schema or {}
        self._side_effecting = side_effecting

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
        if name in {"solve_model", "submit_experiment_planning_report"}:
            request_args["operation_id"] = f"{context.session_id}:{context.tool_call_id}"
            request_args["tool_call_id"] = context.tool_call_id
        if name in {"get_run_result", "validate_experiment_planning_report"}:
            request_args["tool_call_id"] = context.tool_call_id
        return request_args

    def _replay_safe(self, args: dict[str, Any]) -> bool:
        if not self._side_effecting:
            return True
        return any(
            isinstance(args.get(key), str) and bool(args.get(key))
            for key in self.IDEMPOTENCY_ARGUMENTS
        )

    async def invoke_observed(self, args: dict[str, Any], context: ToolContext) -> McpToolResult:
        request_args = self._args(args, self.name, context)
        result = await self._client.call_tool_observed(
            self.name, request_args, context, replay_safe=self._replay_safe(request_args)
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
                definition = self._catalog.get(tool.name)
                if definition is None:
                    continue
                self._tools[tool.name] = McpTool(
                    client,
                    tool.name,
                    tool.description,
                    tool.input_schema,
                    side_effecting=definition.side_effecting,
                )
        return dict(self._tools)

    def _register_catalog_fallback(self, server_name: str, client: McpToolClient) -> None:
        for name in self._catalog.names():
            definition = self._catalog.get(name)
            if (
                definition is not None
                and definition.mcp_server == server_name
                and name not in self._tools
            ):
                self._tools[name] = McpTool(
                    client, name, side_effecting=definition.side_effecting
                )

    @property
    def server_names(self) -> tuple[str, ...]:
        return tuple(self._clients)

    def invokers(self) -> dict[str, McpTool]:
        return dict(self._tools)
