from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    mcp_server: str
    args_schema: dict[str, Any]


class ToolCatalog:
    """Registry of MCP tools with their server name and argument JSON Schema."""

    def __init__(self, tools: list[ToolDefinition] | tuple[ToolDefinition, ...]) -> None:
        self._tools: dict[str, ToolDefinition] = {tool.name: tool for tool in tools}

    @classmethod
    def default(cls) -> ToolCatalog:
        return cls(
            [
                ToolDefinition(
                    name="search_compounds",
                    mcp_server="compound",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "minLength": 1},
                            "filters": {"type": "object"},
                            "top_k": {"type": "integer", "minimum": 1, "maximum": 100},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="get_compound",
                    mcp_server="compound",
                    args_schema={
                        "type": "object",
                        "properties": {"compound_id": {"type": "string", "minLength": 1}},
                        "required": ["compound_id"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="compute_properties",
                    mcp_server="properties",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "smiles": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                                "maxItems": 200,
                            },
                            "properties": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                            },
                        },
                        "required": ["smiles", "properties"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="rank_candidates",
                    mcp_server="properties",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "candidates": {"type": "array", "items": {"type": "object"}},
                            "criteria": {"type": "object"},
                        },
                        "required": ["candidates", "criteria"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="validate_formulation",
                    mcp_server="formulation",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "components": {
                                "type": "array",
                                "items": {"type": "object"},
                                "minItems": 1,
                            },
                            "process_params": {"type": "object"},
                            "name": {"type": "string", "minLength": 1, "maxLength": 100},
                        },
                        "required": ["components"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="find_similar_formulations",
                    mcp_server="formulation",
                    args_schema={
                        "type": "object",
                        "properties": {"spec": {"type": "object"}},
                        "required": ["spec"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="list_corpora",
                    mcp_server="knowledge",
                    args_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="search_knowledge",
                    mcp_server="knowledge",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "minLength": 1},
                            "corpus_ids": {"type": "array", "items": {"type": "string"}},
                            "source_types": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "enum": ["literature", "patent", "internal_report"],
                                },
                            },
                            "filters": {"type": "object"},
                            "top_k": {"type": "integer", "minimum": 1, "maximum": 50},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="fetch_passage",
                    mcp_server="knowledge",
                    args_schema={
                        "type": "object",
                        "properties": {"passage_id": {"type": "string", "minLength": 1}},
                        "required": ["passage_id"],
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="list_templates",
                    mcp_server="templates",
                    args_schema={
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                ),
                ToolDefinition(
                    name="render_experiment_plan",
                    mcp_server="templates",
                    args_schema={
                        "type": "object",
                        "properties": {
                            "template_id": {"type": "string", "minLength": 1},
                            "params": {"type": "object"},
                        },
                        "required": ["template_id", "params"],
                        "additionalProperties": False,
                    },
                ),
            ]
        )

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def schema_for(self, name: str) -> dict[str, Any] | None:
        tool = self._tools.get(name)
        return tool.args_schema if tool is not None else None

    def mcp_server_for(self, name: str) -> str:
        tool = self._tools.get(name)
        return tool.mcp_server if tool is not None else "unknown"

    def names(self) -> frozenset[str]:
        return frozenset(self._tools)
