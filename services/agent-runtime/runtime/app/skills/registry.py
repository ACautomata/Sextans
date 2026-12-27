from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from runtime.app.skills.catalog import ToolCatalog

SKILLS_DIRECTORY = Path(__file__).resolve().parent / "skills"
SKILL_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
VERSION_SUFFIX_PATTERN = re.compile(r"_v\d+$")
REQUIRED_FRONTMATTER = (
    "name",
    "description",
    "bound_tools",
    "input_conventions",
    "output_conventions",
)


@dataclass(frozen=True)
class SkillDefinition:
    id: str
    name: str
    description: str
    instructions: str
    bound_tools: tuple[str, ...]
    input_conventions: str = ""
    output_conventions: str = ""


class SkillRegistry:
    """Capability registry: each skill is a SKILL.md file declaring the tools it may call."""

    def __init__(self, skills: list[SkillDefinition] | tuple[SkillDefinition, ...]) -> None:
        self._skills: dict[str, SkillDefinition] = {}
        for skill in skills:
            self._validate_skill_id(skill.id)
            if skill.id in self._skills:
                raise ValueError(f"duplicate skill id: {skill.id}")
            self._skills[skill.id] = skill

    @staticmethod
    def _validate_skill_id(skill_id: str) -> None:
        if not SKILL_ID_PATTERN.match(skill_id) or VERSION_SUFFIX_PATTERN.search(skill_id):
            raise ValueError(
                f"invalid skill id {skill_id!r}: use lowercase snake_case without a version"
            )

    @classmethod
    def from_directory(cls, directory: Path) -> SkillRegistry:
        if not directory.is_dir():
            raise ValueError(f"skills directory not found: {directory}")
        skills: list[SkillDefinition] = []
        for child in sorted(directory.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name == "__pycache__":
                continue
            skill_file = child / "SKILL.md"
            if not skill_file.is_file():
                raise ValueError(f"skill directory {child.name} is missing SKILL.md")
            skills.append(cls._load_skill(child.name, skill_file))
        return cls(skills)

    @classmethod
    def _load_skill(cls, skill_id: str, skill_file: Path) -> SkillDefinition:
        cls._validate_skill_id(skill_id)
        text = skill_file.read_text(encoding="utf-8")
        metadata, body = cls._split_frontmatter(text, skill_file)
        missing = [key for key in REQUIRED_FRONTMATTER if key not in metadata]
        if missing:
            raise ValueError(f"skill {skill_id} missing metadata: {', '.join(missing)}")
        bound_tools = metadata["bound_tools"]
        if (
            not isinstance(bound_tools, list)
            or not bound_tools
            or not all(isinstance(tool, str) and tool.strip() for tool in bound_tools)
        ):
            raise ValueError(f"skill {skill_id} bound_tools must be a non-empty list of names")
        instructions = body.strip()
        if not instructions:
            raise ValueError(f"skill {skill_id} has no instructions in SKILL.md")
        for key in ("name", "description", "input_conventions", "output_conventions"):
            value = metadata[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"skill {skill_id} metadata {key} must be a non-empty string")
        return SkillDefinition(
            id=skill_id,
            name=metadata["name"].strip(),
            description=metadata["description"].strip(),
            instructions=instructions,
            bound_tools=tuple(tool.strip() for tool in bound_tools),
            input_conventions=metadata["input_conventions"].strip(),
            output_conventions=metadata["output_conventions"].strip(),
        )

    @staticmethod
    def _split_frontmatter(text: str, skill_file: Path) -> tuple[dict[str, Any], str]:
        if not text.startswith("---"):
            raise ValueError(f"{skill_file} is missing YAML frontmatter")
        parts = text.split("---", 2)
        if len(parts) < 3:
            raise ValueError(f"{skill_file} frontmatter is not closed")
        try:
            metadata = yaml.safe_load(parts[1])
        except yaml.YAMLError as exc:
            raise ValueError(f"{skill_file} frontmatter is invalid YAML") from exc
        if not isinstance(metadata, dict):
            raise ValueError(f"{skill_file} frontmatter must be a mapping")
        return metadata, parts[2]

    @classmethod
    def default(cls) -> SkillRegistry:
        return cls.from_directory(SKILLS_DIRECTORY)

    def get(self, skill_id: str) -> SkillDefinition | None:
        return self._skills.get(skill_id)

    def all(self) -> tuple[SkillDefinition, ...]:
        return tuple(self._skills.values())

    def tools_for(self, active_skills: tuple[str, ...] | list[str]) -> frozenset[str]:
        tools: set[str] = set()
        for skill_id in active_skills:
            skill = self._skills.get(skill_id)
            if skill is not None:
                tools.update(skill.bound_tools)
        return frozenset(tools)

    def default_for_stage(self, stage: str) -> tuple[str, ...]:
        defaults = {
            "molecule": ("molecule_screening", "literature_search"),
            "formulation": ("formulation_screening", "formulation_rules", "literature_search"),
            "material": ("material_writing",),
        }
        return defaults.get(stage, ())

    def validate_bound_tools(self, catalog: ToolCatalog) -> None:
        known = catalog.names()
        for skill in self._skills.values():
            missing = [tool for tool in skill.bound_tools if tool not in known]
            if missing:
                raise ValueError(f"skill {skill.id} binds unknown tools: {missing}")
