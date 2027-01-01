from __future__ import annotations

import copy
import logging
from typing import Any, Protocol

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from fastmcp.tools import FunctionTool
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.common.mcp_declarations import DeclarativeToolResultMiddleware
from sextans.contracts import (
    ExperimentPlanningReportPayload,
    MCPErrorCode,
    MCPErrorEnvelope,
    SubmitExperimentPlanningReportOutput,
    ToolResultEnvelope,
)

from planning.application.reporting.model import (
    PlanningActor,
    PlanningForbiddenError,
    PlanningIdentityError,
    PlanningInputError,
    SearchPage,
)
from planning.config import Settings

logger = logging.getLogger(__name__)


class SubmitReportUseCase(Protocol):
    async def execute(
        self,
        actor: PlanningActor,
        report: dict[str, Any],
        operation_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> SubmitExperimentPlanningReportOutput: ...


class SearchReportsUseCase(Protocol):
    async def execute(
        self,
        actor: PlanningActor,
        query: str | None = None,
        limit: int = 10,
        offset: int = 0,
        artifact_id: str | None = None,
    ) -> SearchPage: ...


class PlanningToolbox:
    """MCP controller for the two experiment-planning report tools."""

    def __init__(
        self,
        submit: SubmitReportUseCase | None = None,
        search: SearchReportsUseCase | None = None,
    ) -> None:
        self._submit = submit
        self._search = search

    @staticmethod
    def _actor() -> PlanningActor:
        access = get_access_token()
        claims = dict(access.claims or {}) if access is not None else {}
        session = claims.get("session_id")
        return PlanningActor(
            tenant_id=str(claims.get("tenant_id") or ""),
            user_id=str(claims.get("user_id") or "unknown"),
            session_id=str(session) if session else None,
            role=str(claims.get("role") or ""),
            actor_kind=str(claims.get("actor_kind") or "main_assistant"),
            actor_id=str(claims.get("actor_id") or "main"),
        )

    @staticmethod
    def _failure(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, PlanningForbiddenError):
            return MCPErrorEnvelope.failure(MCPErrorCode.FORBIDDEN, str(exc))
        if isinstance(exc, PlanningIdentityError):
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, str(exc))
        if isinstance(exc, PlanningInputError):
            return MCPErrorEnvelope.failure(
                MCPErrorCode.INVALID_INPUT, str(exc), details=exc.details
            )
        logger.exception("planning MCP tool failed")
        return MCPErrorEnvelope.failure(
            MCPErrorCode.UPSTREAM_UNAVAILABLE,
            "实验规划服务暂不可用，请稍后重试",
            retryable=True,
        )

    def _not_ready(self) -> dict[str, Any]:
        return MCPErrorEnvelope.failure(
            MCPErrorCode.UPSTREAM_UNAVAILABLE,
            "实验规划服务尚未就绪，请稍后重试",
            retryable=True,
        )

    async def submit_experiment_planning_report(
        self,
        report: dict[str, Any],
        operation_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, Any]:
        """预检并提交实验规划报告；结构校验通过后保存提交记录并发布普通产物卡片。"""
        if self._submit is None:
            return self._not_ready()
        try:
            output = await self._submit.execute(
                self._actor(),
                report,
                operation_id=operation_id,
                tool_call_id=tool_call_id,
            )
        except Exception as exc:
            return self._failure(exc)
        return ToolResultEnvelope.wrap(output.model_dump(mode="json")).model_dump(mode="json")

    async def search_experiment_planning_reports(
        self,
        query: str | None = None,
        limit: int = 10,
        offset: int = 0,
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        """检索本租户已发布的实验规划报告，供思路参考。"""
        if self._search is None:
            return self._not_ready()
        try:
            page = await self._search.execute(
                self._actor(),
                query=query,
                limit=limit,
                offset=offset,
                artifact_id=artifact_id,
            )
        except Exception as exc:
            return self._failure(exc)
        return ToolResultEnvelope.wrap(
            {"ok": True, "items": page.items, "total": page.total}
        ).model_dump(mode="json")


class PlanningMcpServer:
    def __init__(self, settings: Settings, toolbox: PlanningToolbox | None = None) -> None:
        self._settings = settings
        self._toolbox = toolbox or PlanningToolbox()
        self._mcp: FastMCP | None = None

    def build(self) -> FastMCP:
        mcp = FastMCP(
            "Sextans Experiment Planning",
            auth=InternalJwtVerifier(
                self._settings.internal_jwt_secret,
                required_scope=self._settings.required_scope,
            ),
        )
        mcp.add_middleware(DeclarativeToolResultMiddleware())
        self._add_report_tool(
            mcp,
            name="submit_experiment_planning_report",
            description=(
                "按结构规则预检并提交实验规划报告，通过后发布普通产物卡片。"
            ),
            handler=self._toolbox.submit_experiment_planning_report,
        )
        search_tool = FunctionTool.from_function(
            self._toolbox.search_experiment_planning_reports,
            name="search_experiment_planning_reports",
            description="检索本租户已发布的实验规划报告，支持关键词、条数、偏移与产物编号。",
        )
        search_params = copy.deepcopy(search_tool.parameters)
        search_params["additionalProperties"] = False
        search_tool.parameters = search_params
        mcp.add_tool(search_tool)
        self._mcp = mcp
        return mcp

    def _add_report_tool(
        self,
        mcp: FastMCP,
        name: str,
        description: str,
        handler: Any,
    ) -> None:
        tool = FunctionTool.from_function(handler, name=name, description=description)
        params = copy.deepcopy(tool.parameters)
        params["properties"]["report"] = self.report_schema()
        params["additionalProperties"] = False
        params["required"] = ["report"]
        tool.parameters = params
        mcp.add_tool(tool)

    def report_schema(self) -> dict[str, Any]:
        schema = ExperimentPlanningReportPayload.model_json_schema()
        defs = schema.pop("$defs", {})
        return self._inline_refs(schema, defs)

    def _inline_refs(self, node: Any, defs: dict[str, Any]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                target = defs[ref.split("/")[-1]]
                merged = {
                    **target,
                    **{k: v for k, v in node.items() if k != "$ref"},
                }
                return self._inline_refs(merged, defs)
            return {k: self._inline_refs(v, defs) for k, v in node.items()}
        if isinstance(node, list):
            return [self._inline_refs(item, defs) for item in node]
        return node
