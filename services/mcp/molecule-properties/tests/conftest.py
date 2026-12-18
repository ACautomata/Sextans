from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
import uvicorn

os.environ.setdefault("INTERNAL_JWT_SECRET", "test-internal-jwt-secret")
os.environ.setdefault("ALLOW_DEV_DEFAULTS", "true")

TEST_JWT_SECRET = "test-internal-jwt-secret-for-molecule-properties"
TENANT_A = UUID("0190f000-0000-7000-8000-0000000000a1")
USER_ID = UUID("0190f000-0000-7000-8000-0000000000b1")


class LiveServer:
    """Runs the Starlette app on an ephemeral localhost port for protocol-level tests."""

    def __init__(self, app) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self.base_url = ""

    async def start(self) -> None:
        config = uvicorn.Config(
            self._app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"
        )
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve())
        for _ in range(500):
            if self._server.started:
                break
            await asyncio.sleep(0.01)
        if not self._server.started:
            raise RuntimeError("server did not start")
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await self._task


@pytest.fixture
async def mcp_server() -> AsyncIterator[LiveServer]:
    from properties.config import Settings
    from properties.main import PropertiesApplication

    settings = Settings(
        internal_jwt_secret=TEST_JWT_SECRET,
        required_scope="mcp:properties",
    )
    server = LiveServer(PropertiesApplication(settings).app)
    await server.start()
    yield server
    await server.stop()


@asynccontextmanager
async def _open_client(base_url: str, token: str | None):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = StreamableHttpTransport(f"{base_url}/mcp", headers=headers)
    async with Client(transport) as client:
        yield client


def _issue_token(
    tenant_id: UUID = TENANT_A,
    *,
    scope: str = "mcp:properties",
    secret: str = TEST_JWT_SECRET,
    ttl_seconds: int = 60,
) -> str:
    from sextans_common import InternalToken

    return InternalToken.issue(
        secret=secret,
        tenant_id=str(tenant_id),
        user_id=str(USER_ID),
        request_id="req-test",
        scope=scope,
        ttl_seconds=ttl_seconds,
    )


@pytest.fixture
def issue_token():
    return _issue_token


@pytest.fixture
def open_client():
    return _open_client
