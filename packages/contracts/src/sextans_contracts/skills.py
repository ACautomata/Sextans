from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from sextans_contracts.version import SCHEMA_VERSION


class SkillActivationData(BaseModel):
    """Payload of skill.activated / skill.deactivated events."""

    schema_version: str = SCHEMA_VERSION
    tenant_id: str
    skill_id: str
    name: str
    action: Literal["activated", "deactivated"]
    active_skills: list[str] = Field(default_factory=list)


__all__ = ["SkillActivationData"]
