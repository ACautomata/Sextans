from typing import Annotated, Any, Literal, NotRequired
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing_extensions import TypedDict

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]


class GoalSnapshot(TypedDict):
    id: Text
    objective: Text
    revision: Annotated[int, Field(ge=1)]
    status: Literal["running", "waiting", "paused", "blocked", "completed", "cancelled"]
    original: NotRequired[Text]
    generation: NotRequired[int]
    notice: NotRequired[str]
    report: NotRequired[dict[str, Any]]
    progress: NotRequired[list[str]]
    budget: NotRequired[int | None]
    used: NotRequired[int]


class ReadGoal(BaseModel):
    """读取当前自主目标和状态。"""

    model_config = ConfigDict(extra="forbid")


class GoalProgress(BaseModel):
    """报告有实质进展的新发现。"""

    model_config = ConfigDict(extra="forbid")
    progress: Text
    tool_call_ids: list[Text] = Field(
        default_factory=list, description="新结论所依据的本任务成功查询编号"
    )


class GoalBlock(BaseModel):
    """无法继续时交付部分成果，列出尝试和缺少的条件。"""

    model_config = ConfigDict(extra="forbid")
    partial_results: Text
    attempts: Text
    missing: Text


class GoalRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requirement: Text
    satisfied: Literal[True]
    evidence: Text
    limitations: Text
    artifact_ids: list[UUID] = Field(default_factory=list)
    tool_call_ids: list[Text] = Field(default_factory=list)


class GoalCompletion(BaseModel):
    """逐项核对当前目标并结案。定性依据可用文字，产物必须列出已核验和批准的编号。"""

    model_config = ConfigDict(extra="forbid")
    summary: Text
    requirements: list[GoalRequirement] = Field(min_length=1)


GOAL_TOOLS = {
    "get_goal": ReadGoal,
    "update_goal_progress": GoalProgress,
    "block_goal": GoalBlock,
    "complete_goal": GoalCompletion,
}
