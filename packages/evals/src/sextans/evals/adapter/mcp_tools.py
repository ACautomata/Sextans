from __future__ import annotations

from typing import Any

from runtime.app.config import Settings
from runtime.app.mcp.client import McpServerConfig, McpToolClient, McpToolRegistry
from runtime.app.skills.catalog import ToolCatalog


class McpToolProvider:
    """Discovers the real MCP services configured in the environment for eval runs."""

    def __init__(self, settings: Settings, catalog: ToolCatalog | None = None) -> None:
        self._settings = settings
        self._catalog = catalog or ToolCatalog.default()
        self._tools: dict[str, Any] = {}

    @classmethod
    def from_env(cls) -> McpToolProvider:
        return cls(Settings.from_env())

    def _clients(self) -> list[McpToolClient]:
        settings = self._settings
        specs = (
            (
                "compound",
                settings.mcp_compound_url,
                settings.mcp_compound_scope,
                settings.mcp_timeout_seconds,
            ),
            (
                "properties",
                settings.mcp_properties_url,
                settings.mcp_properties_scope,
                settings.mcp_properties_timeout_seconds,
            ),
            (
                "knowledge",
                settings.mcp_knowledge_url,
                settings.mcp_knowledge_scope,
                settings.mcp_knowledge_timeout_seconds,
            ),
            (
                "formulation",
                settings.mcp_formulation_url,
                settings.mcp_formulation_scope,
                settings.mcp_timeout_seconds,
            ),
            (
                "templates",
                settings.mcp_templates_url,
                settings.mcp_templates_scope,
                settings.mcp_timeout_seconds,
            ),
        )
        clients: list[McpToolClient] = []
        for name, url, scope, timeout in specs:
            if not url:
                continue
            clients.append(
                McpToolClient(
                    McpServerConfig(
                        name=name,
                        url=url,
                        scope=scope,
                        timeout_seconds=timeout,
                        max_retries=settings.mcp_max_retries,
                        retry_backoff_seconds=settings.mcp_retry_backoff_seconds,
                        call_budget_seconds=settings.mcp_call_budget_seconds,
                    ),
                    settings.internal_jwt_secret,
                )
            )
        return clients

    async def prepare(self) -> None:
        registry = McpToolRegistry(self._clients(), self._catalog)
        await registry.discover()
        self._tools = dict(registry.invokers())

    def tools(self) -> dict[str, Any]:
        return dict(self._tools)
