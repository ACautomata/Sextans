from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillDefinition, SkillRegistry

SHIPPED_SKILLS = Path(__file__).resolve().parents[1] / "runtime.app" / "skills" / "skills"

class TestSkillRegistry:
    def write_skill(self, root: Path, skill_id: str, **overrides: str) -> Path:
        directory = root / skill_id
        directory.mkdir(parents=True, exist_ok=True)
        fields = {
            "name": "测试能力",
            "description": "用于测试的能力描述",
            "bound_tools": "\n  - search_compounds",
            "input_conventions": "输入为查询条件",
            "output_conventions": "输出为候选列表",
        }
        body = overrides.pop("_body", "# 测试能力\n\n按步骤执行。")
        fields.update(overrides)
        frontmatter = "\n".join(f"{key}: {value}" for key, value in fields.items())
        (directory / "SKILL.md").write_text(
            f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8"
        )
        return directory

    def test_shipped_skills_load_from_skill_md_files(self) -> None:
        registry = SkillRegistry.default()
        ids = {skill.id for skill in registry.all()}
        assert {
            "molecule_screening",
            "formulation_screening",
            "literature_search",
            "material_writing",
        } <= ids
        molecule = registry.get("molecule_screening")
        assert molecule is not None
        assert molecule.name == "分子筛查"
        assert molecule.description
        assert "候选分子" in molecule.instructions
        assert "rank_candidates" in molecule.bound_tools
        assert molecule.input_conventions
        assert molecule.output_conventions
        assert "@" not in molecule.id
        assert not molecule.id.endswith("_v1")

    def test_shipped_skills_validate_against_default_tool_catalog(self) -> None:
        SkillRegistry.default().validate_bound_tools(ToolCatalog.default())

    def test_skill_registry_rejects_bound_tools_missing_from_catalog(self) -> None:
        registry = SkillRegistry.default()
        catalog = ToolCatalog([])
        with pytest.raises(ValueError) as excinfo:
            registry.validate_bound_tools(catalog)
        assert "unknown tools" in str(excinfo.value)
        assert "validate_formulation" in str(excinfo.value)

    def test_skill_ids_must_not_carry_versions(self, tmp_path: Path) -> None:
        for bad_id in ("molecule_screening_v2", "molecule_screening@1", "Molecule-Screening"):
            root = tmp_path / bad_id.replace("@", "_at_")
            self.write_skill(root, bad_id)
            with pytest.raises(ValueError):
                SkillRegistry.from_directory(root)

    def test_skill_md_requires_metadata_and_instructions(self, tmp_path: Path) -> None:
        root = tmp_path / "missing"
        directory = self.write_skill(root, "broken")
        (directory / "SKILL.md").write_text("---\nname: 缺少字段\n---\n正文\n", encoding="utf-8")
        with pytest.raises(ValueError):
            SkillRegistry.from_directory(root)

        root2 = tmp_path / "empty_body"
        directory2 = self.write_skill(root2, "empty_body", _body="")
        (directory2 / "SKILL.md").write_text(
            (directory2 / "SKILL.md").read_text(encoding="utf-8").replace("按步骤执行。", ""),
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            SkillRegistry.from_directory(root2)

        root3 = tmp_path / "no_frontmatter"
        directory3 = root3 / "plain"
        directory3.mkdir(parents=True)
        (directory3 / "SKILL.md").write_text("# 没有元数据\n", encoding="utf-8")
        with pytest.raises(ValueError):
            SkillRegistry.from_directory(root3)

    def test_customers_can_add_remove_and_replace_skills(self, tmp_path: Path) -> None:
        root = tmp_path / "skills"
        self.write_skill(root, "custom_skill", name="自定义能力")
        registry = SkillRegistry.from_directory(root)
        assert registry.get("custom_skill") is not None
        assert registry.get("custom_skill").name == "自定义能力"

        self.write_skill(root, "custom_skill", name="替换后的能力", _body="# 替换\n\n新的说明。")
        replaced = SkillRegistry.from_directory(root)
        assert replaced.get("custom_skill").name == "替换后的能力"
        assert "新的说明" in replaced.get("custom_skill").instructions

        shutil.rmtree(root / "custom_skill")
        removed = SkillRegistry.from_directory(root)
        assert removed.get("custom_skill") is None

    def test_registry_rejects_duplicate_skill_ids(self) -> None:
        skill = SkillDefinition(
            id="dup",
            name="重复",
            description="d",
            instructions="i",
            bound_tools=("search_compounds",),
            input_conventions="in",
            output_conventions="out",
        )
        with pytest.raises(ValueError):
            SkillRegistry([skill, skill])

    def test_tools_for_unions_active_skill_bound_tools(self) -> None:
        registry = SkillRegistry.default()
        tools = registry.tools_for(["molecule_screening", "literature_search"])
        assert "rank_candidates" in tools
        assert "search_knowledge" in tools
        assert "validate_formulation" not in tools
