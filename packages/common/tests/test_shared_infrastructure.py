from __future__ import annotations

from sextans.common import DatabaseUrl, InternalToken, RequestIdMiddleware, ServiceMetrics
from sextans.common.mcp_auth import InternalJwtVerifier
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient


class TestSharedInfrastructure:
    def test_database_url_builds_schema_scoped_conninfo(self) -> None:
        conninfo = DatabaseUrl.conninfo(
            "postgresql://mcp_compound:secret@db.internal:5433/sextans", "mcp_compound"
        )
        assert "host=db.internal" in conninfo
        assert "port=5433" in conninfo
        assert "dbname=sextans" in conninfo
        assert "user=mcp_compound" in conninfo
        assert "password=secret" in conninfo
        assert "options='-c search_path=mcp_compound'" in conninfo

        with_public = DatabaseUrl.conninfo(
            "postgresql://mcp_knowledge:pw@localhost/sextans",
            "mcp_knowledge",
            include_public=True,
        )
        assert "options='-c search_path=mcp_knowledge,public'" in with_public

    def test_database_url_decodes_percent_encoded_credentials_and_quotes_values(self) -> None:
        conninfo = DatabaseUrl.conninfo(
            "postgresql://user%20name:p%27a%40ss%3Bword@db.internal:5433/sextans",
            "mcp_compound",
        )
        assert "host=db.internal" in conninfo
        assert "port=5433" in conninfo
        assert "dbname=sextans" in conninfo
        assert "user='user name'" in conninfo
        assert "password='p\\'a@ss;word'" in conninfo
        assert "options='-c search_path=mcp_compound'" in conninfo

    def test_database_url_keeps_url_safe_password_unquoted(self) -> None:
        conninfo = DatabaseUrl.conninfo(
            "postgresql://mcp_compound:Sextans-Db_2026~acme@postgres:5432/sextans",
            "mcp_compound",
        )
        assert "password=Sextans-Db_2026~acme" in conninfo

    def test_request_id_middleware_propagates_and_records_http_metrics(self) -> None:
        metrics = ServiceMetrics(service="test-service")

        async def healthz(request):
            return JSONResponse({"status": "ok"})

        app = Starlette(
            routes=[Route("/healthz", healthz)],
            middleware=[Middleware(RequestIdMiddleware, metrics=metrics)],
        )
        client = TestClient(app)
        propagated = client.get("/healthz", headers={"X-Request-ID": "req-abc"})
        assert propagated.headers["X-Request-ID"] == "req-abc"
        generated = client.get("/healthz")
        assert generated.headers["X-Request-ID"]
        assert generated.headers["X-Request-ID"] != "req-abc"
        rendered = metrics.render()
        assert (
            'sextans_http_requests_total{method="GET",route="/healthz",'
            'service="test-service",status="200"}'
        ) in rendered

    async def test_internal_jwt_verifier_accepts_matching_scope_and_rejects_others(self) -> None:
        secret = "shared-secret-for-mcp-verifier-tests"
        verifier = InternalJwtVerifier(secret=secret, required_scope="mcp:compound")
        token = InternalToken.issue(
            secret=secret,
            tenant_id="tenant-1",
            user_id="user-1",
            request_id="req-1",
            scope="mcp:compound",
        )
        access = await verifier.verify_token(token)
        assert access is not None
        assert access.client_id == "user-1"
        assert access.scopes == ["mcp:compound"]
        assert access.claims["tenant_id"] == "tenant-1"

        wrong_scope = InternalToken.issue(
            secret=secret,
            tenant_id="tenant-1",
            user_id="user-1",
            request_id="req-1",
            scope="mcp:knowledge",
        )
        assert await verifier.verify_token(wrong_scope) is None
        assert await verifier.verify_token("not-a-jwt") is None
        assert await verifier.verify_token(
            InternalToken.issue(
                secret="different-secret",
                tenant_id="tenant-1",
                user_id="user-1",
                request_id="req-1",
                scope="mcp:compound",
            )
        ) is None
