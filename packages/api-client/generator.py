"""Generate packages/api-client/src/generated.ts from the control-plane OpenAPI schema."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import re
import sys
import warnings
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_PLANE_DIR = REPO_ROOT / "services" / "control-plane"
GENERATED_PATH = REPO_ROOT / "packages" / "api-client" / "src" / "generated.ts"
ADMIN_GENERATED_PATH = REPO_ROOT / "packages" / "admin-api-client" / "src" / "generated.ts"
ADMIN_PATH_PREFIX = "/api/admin/"
HTTP_METHODS = ("get", "post", "put", "patch", "delete")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ.setdefault("DJANGO_DEBUG", "true")
if str(CONTROL_PLANE_DIR) not in sys.path:
    sys.path.insert(0, str(CONTROL_PLANE_DIR))

import django  # noqa: E402
from django.apps import apps  # noqa: E402
from drf_spectacular.generators import SchemaGenerator  # noqa: E402


class ControlPlaneSchemaLoader:
    """Loads the drf-spectacular OpenAPI schema without requiring a database."""

    def load(self) -> dict[str, Any]:
        if not apps.ready:
            django.setup()
        logging.getLogger("drf_spectacular").setLevel(logging.ERROR)
        with warnings.catch_warnings(), contextlib.redirect_stderr(io.StringIO()):
            warnings.simplefilter("ignore")
            return SchemaGenerator().get_schema(public=True)


class OpenApiSchemaPartitioner:
    """Splits the control-plane schema into workbench and admin-portal halves.

    Admin routes live under ``/api/admin/``; every other route belongs to the
    workbench client. Component schemas are pruned to those reachable from the
    kept paths so neither generated package leaks the other side's contract.
    """

    SCHEMA_REF_PREFIX = "#/components/schemas/"

    def partition(self, schema: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        paths = schema.get("paths") or {}
        admin_paths = {
            path: item for path, item in paths.items() if path.startswith(ADMIN_PATH_PREFIX)
        }
        workbench_paths = {
            path: item for path, item in paths.items() if not path.startswith(ADMIN_PATH_PREFIX)
        }
        return (
            self._subset(schema, workbench_paths),
            self._subset(schema, admin_paths),
        )

    def _subset(self, schema: dict[str, Any], paths: dict[str, Any]) -> dict[str, Any]:
        schemas = (schema.get("components") or {}).get("schemas") or {}
        names = self._reachable_names(paths, schemas)
        subset = {
            key: value for key, value in schema.items() if key not in {"paths", "components"}
        }
        subset["paths"] = paths
        subset["components"] = {"schemas": {name: schemas[name] for name in sorted(names)}}
        return subset

    def _reachable_names(
        self, paths: dict[str, Any], schemas: dict[str, Any]
    ) -> set[str]:
        pending = list(self._refs(paths))
        seen: set[str] = set()
        while pending:
            name = pending.pop()
            if name in seen or name not in schemas:
                continue
            seen.add(name)
            pending.extend(self._refs(schemas[name]))
        return seen

    def _refs(self, node: Any) -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith(self.SCHEMA_REF_PREFIX):
                found.append(ref.removeprefix(self.SCHEMA_REF_PREFIX))
            for value in node.values():
                found.extend(self._refs(value))
        elif isinstance(node, list):
            for item in node:
                found.extend(self._refs(item))
        return found


class TypeScriptTypeRenderer:
    """Renders OpenAPI/JSON Schema fragments as TypeScript type expressions."""

    def render(self, schema: Any, indent: int = 0) -> str:
        if not isinstance(schema, dict) or not schema:
            return "unknown"
        if "$ref" in schema:
            return self._ref(str(schema["$ref"]))
        if "enum" in schema:
            return self._union([self._literal(item) for item in schema["enum"]])
        if "const" in schema:
            return self._literal(schema["const"])
        for keyword in ("oneOf", "anyOf"):
            if keyword in schema:
                rendered = self._union(
                    [self.render(item, indent) for item in schema[keyword]]
                )
                return f"{rendered} | null" if schema.get("nullable") else rendered
        if "allOf" in schema:
            rendered = " & ".join(
                self._parenthesize(self.render(item, indent)) for item in schema["allOf"]
            )
            return f"{rendered} | null" if schema.get("nullable") else rendered
        schema_type = schema.get("type")
        if isinstance(schema_type, list):
            parts = [
                self.render({**schema, "type": item}, indent)
                for item in schema_type
                if item != "null"
            ]
            if "null" in schema_type:
                parts.append("null")
            return self._union(parts)
        rendered = self._render_typed(schema, schema_type, indent)
        if schema.get("nullable") and "null" not in rendered:
            return f"{rendered} | null"
        return rendered

    def _render_typed(self, schema: dict[str, Any], schema_type: Any, indent: int) -> str:
        if schema_type == "object" or "properties" in schema or "additionalProperties" in schema:
            return self._object(schema, indent)
        if schema_type == "array":
            items = schema.get("items")
            item_type = self.render(items, indent) if items else "unknown"
            return f"{self._parenthesize(item_type)}[]"
        if schema_type in ("integer", "number"):
            return "number"
        if schema_type == "boolean":
            return "boolean"
        if schema_type == "string":
            return "string"
        if schema_type == "null":
            return "null"
        return "unknown"

    def _object(self, schema: dict[str, Any], indent: int) -> str:
        properties = schema.get("properties")
        additional = schema.get("additionalProperties")
        if not isinstance(properties, dict) or not properties:
            if isinstance(additional, dict):
                value_type = self.render(additional, indent)
                return f"Record<string, {value_type}>"
            if additional is False:
                return "Record<string, never>"
            return "Record<string, unknown>"
        required = set(schema.get("required") or [])
        lines = ["{"]
        child_indent = indent + 2
        for name in sorted(properties):
            optional = "" if name in required else "?"
            key = name if IDENTIFIER_PATTERN.match(name) else json.dumps(name)
            rendered = self.render(properties[name], child_indent)
            lines.append(f"{' ' * child_indent}{key}{optional}: {rendered};")
        if isinstance(additional, dict):
            value_type = self.render(additional, child_indent)
            lines.append(f"{' ' * child_indent}[key: string]: {value_type};")
        elif additional is True:
            lines.append(f"{' ' * child_indent}[key: string]: unknown;")
        lines.append(f"{' ' * indent}}}")
        return "\n".join(lines)

    @staticmethod
    def _ref(ref: str) -> str:
        prefix = "#/components/schemas/"
        if ref.startswith(prefix):
            name = ref[len(prefix) :]
            return f'components["schemas"][{json.dumps(name)}]'
        return "unknown"

    @staticmethod
    def _literal(value: Any) -> str:
        if isinstance(value, str):
            return json.dumps(value, ensure_ascii=False)
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    @staticmethod
    def _union(parts: list[str]) -> str:
        unique: list[str] = []
        for part in parts:
            if part not in unique:
                unique.append(part)
        return " | ".join(unique) if unique else "unknown"

    @staticmethod
    def _parenthesize(rendered: str) -> str:
        if " | " in rendered or " & " in rendered:
            return f"({rendered})"
        return rendered


class OpenApiTypeScriptGenerator:
    """Converts an OpenAPI document into a deterministic TypeScript types module."""

    HEADER = (
        "// Generated by packages/api-client/generator.py from the control-plane OpenAPI schema.\n"
        "// Do not edit by hand; run `make api-client` to regenerate.\n\n"
    )
    ADMIN_HEADER = (
        "// Generated by packages/api-client/generator.py from the control-plane admin "
        "OpenAPI schema.\n"
        "// Do not edit by hand; run `make api-client` to regenerate.\n\n"
    )

    def __init__(self, header: str | None = None) -> None:
        self._types = TypeScriptTypeRenderer()
        self._header = header if header is not None else self.HEADER

    def generate(self, schema: dict[str, Any]) -> str:
        operations = self._operations(schema)
        parts = [
            self._header,
            self._paths(schema, operations),
            "\n",
            self._components(schema),
            "\n",
            self._operations_interface(operations),
            "\n",
            'export type ApiPaths = paths;\n',
            'export type ApiSchemas = components["schemas"];\n',
        ]
        return "".join(parts)

    def _operation_id(self, method: str, path: str, operation: dict[str, Any]) -> str:
        raw = operation.get("operationId")
        if isinstance(raw, str) and raw:
            return raw
        slug = "".join(char if char.isalnum() else "_" for char in path).strip("_")
        return f"{method}_{slug}"

    def _operations(self, schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
        operations: dict[str, dict[str, Any]] = {}
        paths = schema.get("paths") or {}
        for path in sorted(paths):
            path_item = paths[path] or {}
            for method in HTTP_METHODS:
                operation = path_item.get(method)
                if not isinstance(operation, dict):
                    continue
                operation_id = self._operation_id(method, path, operation)
                operations[operation_id] = {
                    "method": method,
                    "path": path,
                    "operation": operation,
                }
        return operations

    def _paths(self, schema: dict[str, Any], operations: dict[str, dict[str, Any]]) -> str:
        lines = ["export interface paths {"]
        paths = schema.get("paths") or {}
        for path in sorted(paths):
            path_item = paths[path] or {}
            lines.append(f"  {json.dumps(path)}: {{")
            for method in HTTP_METHODS:
                operation = path_item.get(method)
                if not isinstance(operation, dict):
                    continue
                operation_id = self._operation_id(method, path, operation)
                lines.append(f'    {method}: operations[{json.dumps(operation_id)}];')
            lines.append("  };")
        lines.append("}\n")
        return "\n".join(lines)

    def _components(self, schema: dict[str, Any]) -> str:
        components = schema.get("components") or {}
        schemas = components.get("schemas") or {}
        lines = ["export interface components {", "  schemas: {"]
        for name in sorted(schemas):
            rendered = self._types.render(schemas[name], 4)
            lines.append(f"    {json.dumps(name)}: {rendered};")
        lines.append("  };")
        lines.append("}\n")
        return "\n".join(lines)

    def _operations_interface(self, operations: dict[str, dict[str, Any]]) -> str:
        lines = ["export interface operations {"]
        for operation_id in sorted(operations):
            entry = operations[operation_id]
            operation = entry["operation"]
            lines.append(f"  {json.dumps(operation_id)}: {{")
            parameters = self._parameters(operation.get("parameters") or [])
            if parameters:
                lines.append("    parameters: {")
                for location in ("path", "query", "header", "cookie"):
                    if location not in parameters:
                        continue
                    lines.append(f"      {location}: {{")
                    for name, required, rendered in parameters[location]:
                        optional = "" if required else "?"
                        lines.append(f"        {name}{optional}: {rendered};")
                    lines.append("      };")
                lines.append("    };")
            request_body = operation.get("requestBody")
            if isinstance(request_body, dict):
                optional = "" if request_body.get("required") else "?"
                content = self._content(request_body.get("content") or {})
                lines.append(f"    requestBody{optional}: {{")
                lines.append("      content: {")
                for media_type, rendered in content:
                    lines.append(f"        {json.dumps(media_type)}: {rendered};")
                lines.append("      };")
                lines.append("    };")
            lines.append("    responses: {")
            responses = operation.get("responses") or {}
            for status in sorted(responses, key=str):
                response = responses[status] or {}
                key = status if str(status).isdigit() else json.dumps(str(status))
                content = self._content(response.get("content") or {})
                if content:
                    lines.append(f"      {key}: {{")
                    lines.append("        content: {")
                    for media_type, rendered in content:
                        lines.append(f"          {json.dumps(media_type)}: {rendered};")
                    lines.append("        };")
                    lines.append("      };")
                else:
                    lines.append(f"      {key}: {{}};")
            lines.append("    };")
            lines.append("  };")
        lines.append("}\n")
        return "\n".join(lines)

    def _parameters(
        self, parameters: list[dict[str, Any]]
    ) -> dict[str, list[tuple[str, bool, str]]]:
        grouped: dict[str, list[tuple[str, bool, str]]] = {}
        for parameter in parameters:
            location = parameter.get("in")
            name = parameter.get("name")
            if not isinstance(location, str) or not isinstance(name, str):
                continue
            schema = parameter.get("schema") or {}
            rendered = self._types.render(schema, 8)
            key = name if IDENTIFIER_PATTERN.match(name) else json.dumps(name)
            grouped.setdefault(location, []).append(
                (key, bool(parameter.get("required")), rendered)
            )
        for items in grouped.values():
            items.sort(key=lambda item: item[0])
        return grouped

    def _content(self, content: dict[str, Any]) -> list[tuple[str, str]]:
        rendered: list[tuple[str, str]] = []
        for media_type in sorted(content):
            entry = content[media_type]
            schema = entry.get("schema") if isinstance(entry, dict) else {}
            rendered.append((media_type, self._types.render(schema, 8)))
        return rendered


class GeneratedClientWriter:
    """Writes or verifies the committed generated TS client file."""

    PARTITION = "workbench"

    def __init__(self, output: Path = GENERATED_PATH, partition: str | None = None) -> None:
        self._output = output
        self._partition = partition if partition is not None else self.PARTITION

    def render(self) -> str:
        schema = ControlPlaneSchemaLoader().load()
        workbench, admin = OpenApiSchemaPartitioner().partition(schema)
        if self._partition == "admin":
            return OpenApiTypeScriptGenerator(
                header=OpenApiTypeScriptGenerator.ADMIN_HEADER
            ).generate(admin)
        return OpenApiTypeScriptGenerator().generate(workbench)

    def write(self) -> Path:
        content = self.render()
        self._output.parent.mkdir(parents=True, exist_ok=True)
        self._output.write_text(content, encoding="utf-8")
        return self._output

    def check(self) -> bool:
        if not self._output.is_file():
            print(f"missing generated client: {self._output}")
            return False
        expected = self.render()
        actual = self._output.read_text(encoding="utf-8")
        if actual != expected:
            print(
                f"{self._output} is out of date; run `make api-client` to regenerate"
            )
            return False
        return True


class AdminGeneratedClientWriter(GeneratedClientWriter):
    """Writes or verifies the management-portal generated TS client file."""

    PARTITION = "admin"

    def __init__(self, output: Path = ADMIN_GENERATED_PATH) -> None:
        super().__init__(output=output, partition="admin")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify the committed generated client matches the current OpenAPI schema",
    )
    args = parser.parse_args()
    writers = (
        GeneratedClientWriter(),
        AdminGeneratedClientWriter(),
    )
    if args.check:
        if not all(writer.check() for writer in writers):
            raise SystemExit(1)
        print("api-client generated files are up to date")
        return
    for writer in writers:
        print(f"wrote {writer.write()}")


if __name__ == "__main__":
    main()
