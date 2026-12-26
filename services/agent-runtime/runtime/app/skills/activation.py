from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sextans.contracts import (
    MCPError,
    MCPErrorCode,
    MCPErrorEnvelope,
    SkillActivationData,
    SSEEventType,
)

from runtime.app.skills.registry import SkillRegistry

BUILTIN_TOOL_NAMES = frozenset({"activate_skill", "deactivate_skill"})


@dataclass(frozen=True)
class SkillActivationOutcome:
    payload: dict[str, Any]
    active_skills: list[str]
    available_tools: list[str] | None = None
    event: SkillActivationData | None = None
    event_type: SSEEventType | None = None


class SkillActivationCommands:
    """Built-in (non-MCP) tools that switch the session's active capabilities."""

    def __init__(self, skills: SkillRegistry) -> None:
        self._skills = skills

    def available_tools(self, active_skills: list[str]) -> list[str]:
        return sorted(self._skills.tools_for(active_skills))

    def handles(self, tool_name: str) -> bool:
        return tool_name in BUILTIN_TOOL_NAMES

    def available_for_delegation(
        self,
        active_skills: list[str],
        available_tools: list[str],
        allowed_tools: list[str] | None,
    ) -> list[str]:
        """Current skill tools, unless the caller supplied an immutable whitelist."""
        if allowed_tools is not None:
            return list(allowed_tools)
        return sorted({*available_tools, *self._skills.tools_for(active_skills)})

    @staticmethod
    def tool_schemas() -> list[dict[str, Any]]:
        parameters = {
            "type": "object",
            "properties": {"skill_id": {"type": "string", "minLength": 1}},
            "required": ["skill_id"],
            "additionalProperties": False,
        }
        return [
            {
                "name": "activate_skill",
                "description": "启用一项能力，使当前会话可以使用该能力绑定的工具",
                "parameters": {
                    **parameters,
                    "properties": dict(parameters["properties"]),
                },
            },
            {
                "name": "deactivate_skill",
                "description": "停用一项能力",
                "parameters": {
                    **parameters,
                    "properties": dict(parameters["properties"]),
                },
            },
        ]

    def execute(
        self, tool_name: str, args: dict[str, Any], active_skills: list[str]
    ) -> SkillActivationOutcome:
        skill_id = args.get("skill_id")
        if not isinstance(skill_id, str) or not skill_id.strip():
            return SkillActivationOutcome(
                payload=self._error(MCPErrorCode.INVALID_INPUT, "缺少能力标识 skill_id"),
                active_skills=list(active_skills),
            )
        skill = self._skills.get(skill_id)
        if skill is None:
            return SkillActivationOutcome(
                payload=self._error(
                    MCPErrorCode.INVALID_INPUT,
                    "未找到该能力",
                    details={"skill_id": skill_id},
                ),
                active_skills=list(active_skills),
            )
        if tool_name == "activate_skill":
            return self._activate(skill, list(active_skills))
        return self._deactivate(skill, list(active_skills))

    def _activate(self, skill, active_skills: list[str]) -> SkillActivationOutcome:
        if skill.id in active_skills:
            return SkillActivationOutcome(
                payload=self._success(skill.id, skill.name, active_skills, "该能力已启用"),
                active_skills=active_skills,
            )
        active_skills.append(skill.id)
        event = SkillActivationData(
            tenant_id="",
            skill_id=skill.id,
            name=skill.name,
            action="activated",
            active_skills=list(active_skills),
        )
        return SkillActivationOutcome(
            payload=self._success(skill.id, skill.name, active_skills, f"已启用能力：{skill.name}"),
            active_skills=active_skills,
            available_tools=self.available_tools(active_skills),
            event=event,
            event_type=SSEEventType.SKILL_ACTIVATED,
        )

    def _deactivate(self, skill, active_skills: list[str]) -> SkillActivationOutcome:
        if skill.id not in active_skills:
            return SkillActivationOutcome(
                payload=self._success(skill.id, skill.name, active_skills, "该能力未启用"),
                active_skills=active_skills,
            )
        active_skills.remove(skill.id)
        event = SkillActivationData(
            tenant_id="",
            skill_id=skill.id,
            name=skill.name,
            action="deactivated",
            active_skills=list(active_skills),
        )
        return SkillActivationOutcome(
            payload=self._success(skill.id, skill.name, active_skills, f"已停用能力：{skill.name}"),
            active_skills=active_skills,
            event=event,
            event_type=SSEEventType.SKILL_DEACTIVATED,
        )

    @staticmethod
    def _success(
        skill_id: str, name: str, active_skills: list[str], message: str
    ) -> dict[str, Any]:
        return {
            "ok": True,
            "skill_id": skill_id,
            "name": name,
            "active_skills": list(active_skills),
            "message": message,
        }

    @staticmethod
    def _error(
        code: MCPErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        envelope = MCPErrorEnvelope(
            error=MCPError(code=code, message=message, retryable=False, details=details or {})
        )
        return envelope.model_dump(mode="json")


# Legacy import alias retained for test modules and older call sites.
SkillActivationTools = SkillActivationCommands
