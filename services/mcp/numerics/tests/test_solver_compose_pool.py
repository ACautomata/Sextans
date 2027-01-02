from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]


class SolverComposePoolScenario:
    """Builds a self-contained two-replica solver pool Compose stack for Docker CI."""

    def __init__(self) -> None:
        self.project = f"sextans-pool196-{uuid4().hex[:8]}"
        self._temp_dir: Path | None = None
        self._env_file: Path | None = None
        self._compose_file: Path | None = None
        self.jwt_secret = f"pool-test-jwt-secret-{uuid4().hex}{uuid4().hex}"
        self.worker_token = f"pool-test-worker-{uuid4().hex}"

    def available(self) -> bool:
        if shutil.which("docker") is None:
            return False
        probe = subprocess.run(
            ["docker", "info"], capture_output=True, text=True, timeout=20
        )
        if probe.returncode != 0:
            return False
        compose = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        return compose.returncode == 0

    def write_files(self) -> None:
        self._temp_dir = Path(
            tempfile.mkdtemp(prefix="sextans-pool196-compose-", dir="/tmp")
        )
        self._env_file = self._temp_dir / ".env"
        self._env_file.write_text(
            "\n".join(
                [
                    f"SOLVER_WORKER_TOKEN={self.worker_token}",
                    f"INTERNAL_JWT_SECRET={self.jwt_secret}",
                    "SOLVER_WORKER_CPUS=1.0",
                    "SOLVER_WORKER_MEM_LIMIT=1g",
                    "SOLVER_LEASE_SECONDS=15",
                    "SEXTANS_VERSION=0.1.0",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        spec = {
            "services": {
                "postgres": {
                    "image": "postgres:16-alpine",
                    "environment": {
                        "POSTGRES_DB": "sextans_mcp_numerics",
                        "POSTGRES_USER": "postgres",
                        "POSTGRES_PASSWORD": "postgres",
                    },
                    "networks": ["edge"],
                    "healthcheck": {
                        "test": ["CMD-SHELL", "pg_isready -U postgres"],
                        "interval": "2s",
                        "timeout": "3s",
                        "retries": 30,
                    },
                },
                "migrate": {
                    "image": "sextans-numerics:pool196",
                    "build": {
                        "context": str(REPO_ROOT),
                        "dockerfile": "services/mcp/numerics/Dockerfile",
                    },
                    "entrypoint": [],
                    "command": ["alembic", "upgrade", "head"],
                    "environment": {
                        "DATABASE_URL": "postgresql://postgres:postgres@postgres:5432/sextans_mcp_numerics",
                        "NUMERICS_DATABASE_URL": "postgresql://postgres:postgres@postgres:5432/sextans_mcp_numerics",
                    },
                    "depends_on": {
                        "postgres": {"condition": "service_healthy"}
                    },
                    "networks": ["edge"],
                    "restart": "no",
                },
                "numerics": {
                    "image": "sextans-numerics:pool196",
                    "depends_on": {
                        "migrate": {"condition": "service_completed_successfully"}
                    },
                    "environment": {
                        "DATABASE_URL": "postgresql://postgres:postgres@postgres:5432/sextans_mcp_numerics",
                        "INTERNAL_JWT_SECRET": self.jwt_secret,
                        "MCP_NUMERICS_SCOPE": "mcp:numerics",
                        "SOLVER_WORKER_TOKEN": self.worker_token,
                        "SOLVER_BACKEND": "worker_pool",
                        "SOLVER_WORKER_CPUS": "1.0",
                        "SOLVER_WORKER_MEM_LIMIT": "1g",
                        "SOLVER_LEASE_SECONDS": "15",
                        "CONTROL_PLANE_INTERNAL_URL": "http://127.0.0.1:9",
                        "PORT": "8014",
                    },
                    "networks": ["edge", "solver-net"],
                    "healthcheck": {
                        "test": [
                            "CMD",
                            "python",
                            "-c",
                            "import urllib.request; urllib.request.urlopen('http://localhost:8014/healthz')",
                        ],
                        "interval": "2s",
                        "timeout": "3s",
                        "retries": 40,
                    },
                },
                "solver-worker": {
                    "image": "sextans-numerics:pool196",
                    "entrypoint": [],
                    "command": [
                        "uvicorn",
                        "numerics.worker:app",
                        "--host",
                        "0.0.0.0",
                        "--port",
                        "8016",
                    ],
                    "user": "10001:10001",
                    "read_only": True,
                    "cap_drop": ["ALL"],
                    "security_opt": ["no-new-privileges:true"],
                    "cpus": 1.0,
                    "mem_limit": "1g",
                    "pids_limit": 256,
                    "tmpfs": [
                        "/scratch:rw,nosuid,nodev,size=268435456,uid=10001,gid=10001,mode=1777",
                        "/tmp:rw,nosuid,nodev,size=67108864,mode=1777",
                    ],
                    "deploy": {"replicas": 2},
                    "environment": {
                        "SERVICE_NAME": "solver-worker",
                        "SOLVER_WORKER_TOKEN": self.worker_token,
                        "NUMERICS_INTERNAL_URL": "http://numerics:8014",
                        "SOLVER_LEASE_SECONDS": "15",
                        "SOLVER_SCRATCH_ROOT": "/scratch",
                        "PORT": "8016",
                    },
                    "depends_on": {
                        "numerics": {"condition": "service_healthy"}
                    },
                    "networks": ["solver-net"],
                    "healthcheck": {
                        "test": [
                            "CMD",
                            "python",
                            "-c",
                            "import urllib.request; urllib.request.urlopen('http://localhost:8016/healthz')",
                        ],
                        "interval": "2s",
                        "timeout": "3s",
                        "retries": 40,
                    },
                },
            },
            "networks": {
                "edge": {},
                "solver-net": {"internal": True},
            },
        }
        self._compose_file = self._temp_dir / "docker-compose.yml"
        self._compose_file.write_text(
            yaml.safe_dump(spec, sort_keys=False), encoding="utf-8"
        )

    def compose(self, *args: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
        assert self._compose_file is not None and self._env_file is not None
        return subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                str(self._env_file),
                "-f",
                str(self._compose_file),
                "-p",
                self.project,
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def cleanup(self) -> None:
        if self._compose_file is not None:
            self.compose("down", "-v", "--remove-orphans", timeout=120)
        if self._temp_dir is not None and self._temp_dir.exists():
            shutil.rmtree(self._temp_dir, ignore_errors=True)


class TestSolverComposePool:
    @pytest.mark.solver_pool
    def test_multi_replica_pool_isolated_execution_and_parallel_claims(self) -> None:
        scenario = SolverComposePoolScenario()
        if not scenario.available():
            pytest.skip("Docker daemon or Compose v2 unavailable; solver_pool skipped")
        try:
            scenario.write_files()
            up = scenario.compose(
                "up",
                "-d",
                "--build",
                "--scale",
                "solver-worker=2",
                "numerics",
                "solver-worker",
                timeout=600,
            )
            assert up.returncode == 0, up.stderr[-3000:]

            worker_ids = scenario.compose("ps", "-q", "solver-worker").stdout.split()
            assert len(worker_ids) == 2, worker_ids

            for container_id in worker_ids:
                raw = subprocess.run(
                    ["docker", "inspect", container_id],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                info = json.loads(raw)[0]
                assert info["Config"]["User"].startswith("10001")
                assert info["HostConfig"]["ReadonlyRootfs"] is True
                assert "ALL" in (info["HostConfig"]["CapDrop"] or [])
                env = info["Config"]["Env"]
                assert not any(
                    e.startswith(
                        ("DATABASE_URL=", "REDIS_URL=", "INTERNAL_JWT_SECRET=")
                    )
                    for e in env
                ), env
                networks = info["NetworkSettings"]["Networks"]
                assert len(networks) == 1
                assert next(iter(networks)).endswith("_solver-net")

            net_ls = json.loads(
                subprocess.run(
                    [
                        "docker",
                        "network",
                        "inspect",
                        f"{scenario.project}_solver-net",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
            )[0]
            assert net_ls["Internal"] is True

            probe_script = """
import asyncio, json
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from sextans.common.tokens import InternalToken

async def main():
    token = InternalToken.issue(
        secret=__import__('os').environ['INTERNAL_JWT_SECRET'],
        tenant_id='11111111-1111-1111-1111-111111111111',
        user_id='22222222-2222-2222-2222-222222222222',
        session_id='33333333-3333-3333-3333-333333333333',
        request_id='pool-probe',
        scope='mcp:numerics',
    )
    code = (
        "import json, time, os\\n"
        "time.sleep(1.5)\\n"
        "open('result.json', 'w').write(json.dumps({"
        "'metrics': {'ok': 1.0}, 'worker_pid': os.getpid()}))\\n"
    )
    async with Client(StreamableHttpTransport(
        'http://localhost:8014/mcp',
        headers={'Authorization': f'Bearer {token}'},
    )) as c:
        tasks = [
            c.call_tool('solve_model', {
                'code': code, 'timeout': 30,
                'operation_id': f'pool-par-{i}',
            })
            for i in range(2)
        ]
        results = await asyncio.gather(*tasks)
    out = [r.structured_content['data'] for r in results]
    print('RESULT_JSON=' + json.dumps(out))

asyncio.run(main())
"""
            exec_res = scenario.compose(
                "exec",
                "-T",
                "numerics",
                "python",
                "-c",
                probe_script,
                timeout=90,
            )
            assert exec_res.returncode == 0, exec_res.stderr[-2000:]
            line = next(
                line
                for line in exec_res.stdout.splitlines()
                if line.startswith("RESULT_JSON=")
            )
            payloads = json.loads(line.removeprefix("RESULT_JSON="))
            assert all(p["run_status"] == "succeeded" for p in payloads), payloads
            workers_used = {p["worker_id"] for p in payloads}
            assert len(workers_used) == 2, f"expected parallel pool workers, got {workers_used}"
        finally:
            scenario.cleanup()
