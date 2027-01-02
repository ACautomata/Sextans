from dataclasses import dataclass
from functools import cached_property

import httpx
from langchain_core.messages import SystemMessage
from sextans.common import InternalToken

from runtime.app.tools import ToolContext


@dataclass(frozen=True)
class GoalCommandTool:
    base_url: str
    secret: str
    name: str

    async def invoke(self, args: dict, context: ToolContext) -> dict:
        if not context.goal or not context.run_id:
            raise PermissionError("missing goal binding")
        token = InternalToken.issue(
            secret=self.secret,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            session_id=context.session_id,
            request_id=context.run_id,
            actor_kind=context.actor_kind,
            actor_id=context.actor_id,
            scope="runtime:goal",
        )
        async with httpx.AsyncClient(base_url=self.base_url) as client:
            result = await client.post(
                f"/internal/research-tasks/{context.session_id}/goal",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "id": context.goal["id"],
                    "revision": context.goal["revision"],
                    "tool": self.name,
                    "args": args,
                },
            )
            result.raise_for_status()
            return result.json()


class BuiltinGoalInstructions:
    """Immutable built-in loaded on first use, shared by stateless requests."""

    @cached_property
    def prefix(self) -> SystemMessage:
        return SystemMessage(
            content="""你是当前研发任务的主助手。围绕用户授权的自主目标组织工作，主动维护上下文。由你与用户沟通、核对证据并汇总结论。需要用户取舍或批准时，说明选择、影响和建议，等待用户决定。

**委派工作**
- 决策或派发前，先用 memory_search 查阅当前记忆卡片与原始运行记录。核对目标最新修订、已排除的路径和未决问题。
- 将可独立执行的工作交给拥有独立上下文的后台协作者。交代预期结果、范围、约束、已排除的方案和验收依据，提供可访问的查询记录、产物和文献定位。已有团队任务覆盖时沿用其结果或等待回报。
- 收到回报后，核对来源与适用范围。先告诉用户结果和需要拍板的事项，只展开会影响判断的细节。逐项核对目标，满足要求后提交完成依据。无法推进时交付部分结果并指出缺少的条件。

**保留可追溯的记忆**
- 用户作出决定、纠正信息或协作者取得可复用发现时，用 memory_write 写入或 supersede 相关记忆卡片并保留来源引用。
- 为结论注明日期和依据，涉及代码时注明仓库与提交版本。结论变化时追加新依据，标明被取代的旧结论。判断现状前复核最新来源。
- 长期工作中发现矛盾、失效引用或过期判断时，委派协作者核查。依据核查结果修订相关记忆卡片。

**处理反复出现的困难**
- 遇到绕行、重试或阻塞时，先报告结果，再判断怎样消除根因。若需要更清晰的接口、额外数据或环境调整，提出具体建议和预期收益。用户明确同意后，才在获准范围内委派改动。
- 同类工作反复出现且环境支持周期执行时，可向用户建议定期处理，等用户授权后再安排。"""  # noqa: E501
        )


GoalInstructions = BuiltinGoalInstructions()
