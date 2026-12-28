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
    DomainDeclarations,
    ExperimentPlanningReportPayload,
    MCPErrorCode,
    MCPErrorEnvelope,
    SubmitExperimentPlanningReportOutput,
    ToolResultEnvelope,
    ValidateExperimentPlanningReportOutput,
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


class ValidateReportUseCase(Protocol):
    async def execute(
        self,
        actor: PlanningActor,
        report: dict[str, Any],
        tool_call_id: str | None = None,
    ) -> ValidateExperimentPlanningReportOutput: ...


class SearchReportsUseCase(Protocol):
    async def execute(
        self,
        actor: PlanningActor,
        query: str | None = None,
        limit: int = 10,
        offset: int = 0,
        artifact_id: str | None = None,
    ) -> SearchPage: ...


class ReadValidationReportUseCase(Protocol):
    async def execute(self, actor: PlanningActor, validation_id: str) -> dict[str, Any] | None: ...


class PlanningToolbox:
    """MCP controller for the four experiment-planning report tools."""

    def __init__(
        self,
        submit: SubmitReportUseCase | None = None,
        validate: ValidateReportUseCase | None = None,
        search: SearchReportsUseCase | None = None,
        get_report: ReadValidationReportUseCase | None = None,
    ) -> None:
        self._submit = submit
        self._validate = validate
        self._search = search
        self._get_report = get_report
        self._declarations = DomainDeclarations()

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
            "实验规划核验服务尚未就绪，请稍后重试",
            retryable=True,
        )

    async def submit_experiment_planning_report(
        self,
        report: dict[str, Any],
        operation_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, Any]:
        """核验并提交实验规划报告；通过时发布产物卡片，未通过只留审计记录。"""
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
        return self._declarations.validation(output.model_dump(mode="json")).model_dump(mode="json")

    async def validate_experiment_planning_report(
        self,
        report: dict[str, Any],
        operation_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, Any]:
        """预检实验规划报告；只写预检审计，不发布正式产物，也不做幂等返回。"""
        if self._validate is None:
            return self._not_ready()
        try:
            output = await self._validate.execute(self._actor(), report, tool_call_id=tool_call_id)
        except Exception as exc:
            return self._failure(exc)
        return self._declarations.validation(output.model_dump(mode="json")).model_dump(mode="json")

    async def search_experiment_planning_reports(
        self,
        query: str | None = None,
        limit: int = 10,
        offset: int = 0,
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        """检索本租户已发布的实验规划报告；仅供思路参考，不能替代本会话正式求解。"""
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

    async def get_validation_report(self, validation_id: str) -> dict[str, Any]:
        """读取当前租户已发布的权威核验产物卡片，供控制面回查。"""
        if self._get_report is None:
            return self._not_ready()
        try:
            card = await self._get_report.execute(self._actor(), validation_id)
        except Exception as exc:
            return self._failure(exc)
        if card is None:
            return MCPErrorEnvelope.failure(
                MCPErrorCode.NOT_FOUND, "核验报告不存在或不属于当前租户"
            )
        return {"ok": True, "artifact_card": card}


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
                "核验并提交实验规划报告：核验通过时发布正式产物卡片，未通过时仅保留提交审计。"
            ),
            handler=self._toolbox.submit_experiment_planning_report,
        )
        self._add_report_tool(
            mcp,
            name="validate_experiment_planning_report",
            description="预检实验规划报告能否通过核验；只留预检记录，不发布正式产物。",
            handler=self._toolbox.validate_experiment_planning_report,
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

        get_tool = FunctionTool.from_function(
            self._toolbox.get_validation_report,
            name="get_validation_report",
            description="读取当前租户的权威核验产物卡片，仅供控制面回查。",
        )
        get_params = copy.deepcopy(get_tool.parameters)
        get_params["additionalProperties"] = False
        get_tool.parameters = get_params
        mcp.add_tool(get_tool)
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
