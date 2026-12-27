from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "packages" / "api-client" / "generator.py"
GENERATED_PATH = REPO_ROOT / "packages" / "api-client" / "src" / "generated.ts"


class TestApiClientSchema:
    def load_generator_module(self):
        spec = importlib.util.spec_from_file_location("generate_api_client", SCRIPT_PATH)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_committed_api_client_matches_control_plane_openapi_schema(self) -> None:
        module = self.load_generator_module()
        writer = module.GeneratedClientWriter(GENERATED_PATH)
        assert GENERATED_PATH.is_file()
        assert writer.check() is True

    def test_generated_client_contains_operations_and_schemas(self) -> None:
        content = GENERATED_PATH.read_text(encoding="utf-8")
        assert "export interface paths" in content
        assert '"/api/sessions": {' in content
        assert "export interface components" in content
        assert '"ErrorResponse": {' in content
        assert '"Session": {' in content
        assert "export interface operations" in content
        assert 'export type ApiSchemas = components["schemas"];' in content

    def test_openapi_describes_retry_hints_and_distinct_429_codes(self) -> None:
        schema = self.load_generator_module().ControlPlaneSchemaLoader().load()
        for path, method in (
            ("/api/auth/login", "post"),
            ("/api/auth/oidc/callback", "get"),
            ("/api/sessions/{session_id}/messages", "post"),
            ("/api/sessions/{session_id}/interrupts/{interrupt_id}/resume", "post"),
            ("/api/sessions/{session_id}/stop", "post"),
        ):
            response = schema["paths"][path][method]["responses"]["429"]
            assert "Retry-After" in response["headers"]
            assert response["content"]["application/json"]["schema"] == {
                "$ref": "#/components/schemas/ErrorResponse"
            }
        schemas = schema["components"]["schemas"]
        code = schemas["ErrorResponse"]["properties"]["code"]
        if "$ref" in code:
            code = schemas[code["$ref"].split("/")[-1]]
        assert {"RATE_LIMITED", "ACCOUNT_LOCKED", "RUNTIME_CAPACITY_EXCEEDED"} <= set(code["enum"])
