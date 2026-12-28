from __future__ import annotations

import logging
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token
from fastmcp.tools import FunctionTool
from sextans.common.mcp_auth import InternalJwtVerifier
from sextans.contracts import MCPErrorCode, MCPErrorEnvelope, ToolResultEnvelope

from numerics.application.solving.model import (
    InvalidSolveInput,
    RunNotFoundError,
    SolveForbidden,
)
from numerics.application.solving.use_case import (
    RunResultQuery,
    SolveOperation,
)
from numerics.config import Settings

logger = logging.getLogger(__name__)

SOLVE_MODEL_DESCRIPTION = (
    "在正式数值计算后端真实求解你定稿的 Python 数学模型脚本（传入代码内容字符串，不传草稿路径）。"
    "像 srun 前台附加一样默认在 timeout 秒（默认 60，最大 120）内等待："
    "窗口内完成直接返回 run_status 与结果；到点未完成或设置 run_in_background=true"
    "（像 sbatch 后台提交）会自动转后台并立即返回 pending=true、operation_id 和 run_id，"
    "不会判失败也不会终止计算。转入后台后，计算结束时系统会自动通知你并带回最终结果——"
    "等待期间不要反复调用 get_run_result 轮询，可先处理其他工作或向用户说明计算正在进行。"
    "get_run_result 仅供偶尔单次核对状态。草稿试跑请先用 Bash，Bash 试跑结果不能作为正式求解依据。"
)

GET_RUN_RESULT_DESCRIPTION = (
    "单次即时核对正式数值求解运行的状态与结果（非阻塞、不长轮询）。"
    "后台作业完成后系统会自动通知并带回最终结果，无需反复轮询；本工具仅供偶尔单次确认。"
)

SOLVE_MODEL_ARGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "code": {
            "type": "string",
            "minLength": 1,
            "maxLength": 100000,
            "description": "定稿 Python 模型脚本内容字符串（非草稿文件路径）",
        },
        "params": {"type": "object", "default": {}},
        "resources": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "cpus": {"type": "number", "exclusiveMinimum": 0},
                "memory_mb": {"type": "integer", "exclusiveMinimum": 0},
                "walltime_seconds": {
                    "type": "integer",
                    "exclusiveMinimum": 0,
                    "default": 600,
                },
                "queue": {"type": "string"},
            },
        },
        "timeout": {
            "type": "integer",
            "minimum": 1,
            "maximum": 120,
            "default": 60,
        },
        "run_in_background": {"type": "boolean", "default": False},
        "operation_id": {"type": "string"},
        "tool_call_id": {"type": "string"},
    },
    "required": ["code"],
}

GET_RUN_RESULT_ARGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "run_id": {"type": "string", "minLength": 1},
        "tool_call_id": {"type": "string"},
    },
    "required": ["run_id"],
}


class NumericsToolbox:
    """FastMCP tool handlers returning ToolResultEnvelope or MCPErrorEnvelope."""

    def __init__(
        self, solve_operation: SolveOperation, run_result_query: RunResultQuery
    ) -> None:
        self._solve = solve_operation
        self._results = run_result_query

    async def solve_model(
        self,
        code: str,
        params: dict[str, Any] | None = None,
        resources: dict[str, Any] | None = None,
        timeout: int = 60,
        run_in_background: bool = False,
        operation_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            data = await self._solve.execute(
                self._claims(),
                code=code,
                params=params,
                resources=resources,
                timeout=timeout,
                run_in_background=run_in_background,
                operation_id=operation_id,
                tool_call_id=tool_call_id,
            )
        except InvalidSolveInput as exc:
            return MCPErrorEnvelope.failure(
                MCPErrorCode.INVALID_INPUT, exc.message, details=exc.details
            )
        except SolveForbidden as exc:
            return MCPErrorEnvelope.failure(MCPErrorCode.FORBIDDEN, exc.message)
        except Exception:
            logger.exception("solve_model failed with infrastructure error")
            return MCPErrorEnvelope.failure(
                MCPErrorCode.UPSTREAM_UNAVAILABLE,
                "数值计算服务暂不可用，请稍后重试",
                retryable=True,
            )
        return ToolResultEnvelope.wrap(data).model_dump(mode="json")

    async def get_run_result(
        self, run_id: str, tool_call_id: str | None = None
    ) -> dict[str, Any]:
        try:
            data = await self._results.execute(self._claims(), run_id=run_id)
        except InvalidSolveInput as exc:
            return MCPErrorEnvelope.failure(
                MCPErrorCode.INVALID_INPUT, exc.message, details=exc.details
            )
        except RunNotFoundError as exc:
            return MCPErrorEnvelope.failure(MCPErrorCode.NOT_FOUND, exc.message)
        except SolveForbidden as exc:
            return MCPErrorEnvelope.failure(MCPErrorCode.FORBIDDEN, exc.message)
        except Exception:
            logger.exception("get_run_result failed with infrastructure error")
            return MCPErrorEnvelope.failure(
                MCPErrorCode.UPSTREAM_UNAVAILABLE,
                "数值计算服务暂不可用，请稍后重试",
                retryable=True,
            )
        return ToolResultEnvelope.wrap(data).model_dump(mode="json")

    @staticmethod
    def _claims() -> dict[str, Any]:
        access = get_access_token()
        return dict(access.claims or {}) if access is not None else {}


class NumericsMcpServer:
    def __init__(self, settings: Settings, toolbox: NumericsToolbox) -> None:
        self._settings = settings
        self._toolbox = toolbox

    def build(self) -> FastMCP:
        auth = InternalJwtVerifier(
            self._settings.internal_jwt_secret,
            required_scope=self._settings.required_scope,
        )
        mcp = FastMCP("Sextans Numerics", auth=auth)
        toolbox = self._toolbox
        solve_tool = FunctionTool.from_function(
            toolbox.solve_model,
            name="solve_model",
            description=SOLVE_MODEL_DESCRIPTION,
            output_schema=None,
        )
        solve_tool.parameters = dict(SOLVE_MODEL_ARGS_SCHEMA)
        mcp.add_tool(solve_tool)
        get_tool = FunctionTool.from_function(
            toolbox.get_run_result,
            name="get_run_result",
            description=GET_RUN_RESULT_DESCRIPTION,
            output_schema=None,
        )
        get_tool.parameters = dict(GET_RUN_RESULT_ARGS_SCHEMA)
        mcp.add_tool(get_tool)
        return mcp
