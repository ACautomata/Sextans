from __future__ import annotations

from collaboration.config import Settings
from collaboration.main import CollaborationApplication
from starlette.testclient import TestClient


class UnreadyControlPlaneGateway:
    """Control-plane gateway double that reports the dependency unavailable."""

    async def ready(self) -> bool:
        return False


class TestCollaborationReadiness:
    """Collaboration service health and readiness behavior."""

    def test_collaboration_readiness_reports_control_plane_dependency(self) -> None:
        app = CollaborationApplication(Settings(internal_jwt_secret="test-secret"))
        app._gateway = UnreadyControlPlaneGateway()
        response = TestClient(app.app).get("/readyz")
        assert response.status_code == 503
        assert response.json() == {
            "status": "degraded",
            "checks": {"control_plane": "error"},
        }

    def test_collaboration_liveness_does_not_require_the_control_plane(self) -> None:
        app = CollaborationApplication(Settings(internal_jwt_secret="test-secret"))
        response = TestClient(app.app).get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
