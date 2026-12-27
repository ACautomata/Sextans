from __future__ import annotations

import pytest
from sextans.llm.provider import ToolChoice, ToolSpec

SEARCH_TOOL = ToolSpec(
    name="search_compounds",
    description="按关键词检索化合物库",
    parameters={"type": "object", "properties": {}},
)


class TestToolChoice:
    @pytest.mark.parametrize(
        ("raw", "mode", "name"),
        [
            ("auto", "auto", None),
            ("none", "none", None),
            ("required", "required", None),
            ("any", "required", None),
            ("search_compounds", "named", "search_compounds"),
        ],
    )
    def test_from_value_parses_supported_choices(self, raw, mode, name) -> None:
        choice = ToolChoice.from_value(raw)

        assert choice.mode == mode
        assert choice.name == name

    @pytest.mark.parametrize("raw", [None, "", "   ", 123, {"type": "function"}])
    def test_from_value_rejects_invalid_values(self, raw) -> None:
        with pytest.raises(ValueError, match="tool_choice"):
            ToolChoice.from_value(raw)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"mode": "named"},
            {"mode": "named", "name": " "},
            {"mode": "auto", "name": "search_compounds"},
            {"mode": "bogus"},
        ],
    )
    def test_rejects_invalid_constructed_states(self, kwargs) -> None:
        with pytest.raises(ValueError, match="tool_choice"):
            ToolChoice(**kwargs)

    def test_validate_for_requires_offered_tools(self) -> None:
        with pytest.raises(ValueError, match="tool_choice"):
            ToolChoice.from_value("auto").validate_for(())

    def test_validate_for_rejects_unknown_named_tool(self) -> None:
        with pytest.raises(ValueError, match="missing_tool"):
            ToolChoice.from_value("missing_tool").validate_for((SEARCH_TOOL,))

    def test_validate_for_accepts_offered_named_tool(self) -> None:
        choice = ToolChoice.from_value("search_compounds")

        assert choice.validate_for((SEARCH_TOOL,)) is choice
