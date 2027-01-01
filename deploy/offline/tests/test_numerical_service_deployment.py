from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml
from runtime.app.skills.catalog import ToolCatalog

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_PATH = ROOT / "docker-compose.yml"
KVM_OVERRIDE_PATH = ROOT / "deploy/compose/docker-compose.kvm.yml"
ENV_EXAMPLE_PATH = ROOT / ".env.example"


class TestNumericalServiceDeployment:
    def compose(self) -> dict:
        return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))

    def run_script(
        self, script: Path, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    @pytest.mark.parametrize(
        ("service_name", "port", "package_name", "image_name"),
        [
            ("numerics", "8014", "sextans-mcp-numerics", "sextans-numerics"),
            ("planning", "8015", "sextans-mcp-planning", "sextans-planning"),
        ],
    )
    def test_mcp_dockerfiles_and_alembic_layout(
        self, service_name: str, port: str, package_name: str, image_name: str
    ) -> None:
        service = self.compose()["services"][service_name]
        assert service["image"].startswith(f"{image_name}:")
        dockerfile = (ROOT / service["build"]["dockerfile"]).read_text(encoding="utf-8")
        assert f"ENV PORT={port}" in dockerfile
        exposed = re.findall(r"^EXPOSE\s+(\d+)\s*$", dockerfile, re.M)
        assert exposed == [port]
        cmd_lines = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
        assert len(cmd_lines) == 1
        cmd = json.loads(cmd_lines[0].removeprefix("CMD "))
        assert isinstance(cmd, list)
        cmd_text = " ".join(cmd)
        assert f"--port {port}" in cmd_text
        assert "alembic" not in cmd_text
        entrypoint_lines = [
            line for line in dockerfile.splitlines() if line.startswith("ENTRYPOINT ")
        ]
        assert entrypoint_lines == [], "Dockerfile must not bake an alembic entrypoint"
        assert "USER root" not in dockerfile
        user_lines = [line.strip() for line in dockerfile.splitlines() if line.startswith("USER ")]
        assert user_lines and all("0:0" not in line and line != "USER 0" for line in user_lines)
        assert package_name in dockerfile
        assert "WORKDIR /app/services/mcp/" in dockerfile

        service_root = ROOT / "services" / "mcp" / service_name
        assert (service_root / "alembic.ini").is_file()
        assert (service_root / "migrations" / "env.py").is_file()
        versions = list((service_root / "migrations" / "versions").glob("0*.py"))
        assert versions

        workdir_lines = [line for line in dockerfile.splitlines() if line.startswith("WORKDIR ")]
        compose_workdir = workdir_lines[-1]
        assert service_root.name in compose_workdir
        health = " ".join(service["healthcheck"]["test"])
        assert f"http://localhost:{port}/healthz" in health
        assert service["healthcheck"]["test"][0] == "CMD"

    def test_compose_env_and_depends_on_wiring(self) -> None:
        services = self.compose()["services"]
        runtime = services["agent-runtime"]
        env = runtime["environment"]
        for key, fragment in (
            ("MCP_NUMERICS_URL", "http://numerics:8014/mcp"),
            ("MCP_NUMERICS_SCOPE", "mcp:numerics"),
            ("MCP_NUMERICS_TIMEOUT_SECONDS", "125"),
            ("MCP_NUMERICS_CALL_BUDGET_SECONDS", "130"),
            ("MCP_PLANNING_URL", "http://planning:8015/mcp"),
            ("MCP_PLANNING_SCOPE", "mcp:planning"),
            ("DRAFT_SANDBOX_PROVIDER", "microsandbox"),
        ):
            assert key in env, key
            assert fragment in str(env[key]), (key, env[key])
        for dep in ("numerics", "planning"):
            assert runtime["depends_on"][dep]["condition"] == "service_healthy"

        for service_name in ("control-plane", "control-plane-consumer"):
            cp_env = services[service_name]["environment"]
            assert "http://planning:8015/mcp" in str(cp_env["MCP_PLANNING_URL"])
            assert "mcp:planning" in str(cp_env["MCP_PLANNING_SCOPE"])
            assert services[service_name]["depends_on"]["planning"]["condition"] == (
                "service_healthy"
            )

        numerics_env = services["numerics"]["environment"]
        assert "mcp_numerics" in numerics_env["DATABASE_URL"]
        assert numerics_env["INTERNAL_JWT_SECRET"]
        assert "http://control-plane:8000" in str(numerics_env["CONTROL_PLANE_INTERNAL_URL"])
        assert "worker_pool" in str(numerics_env["SOLVER_BACKEND"])
        assert "SOLVER_MAX_WALLTIME_SECONDS" in numerics_env
        assert "SOLVER_WORKER_TOKEN" in numerics_env

        planning_env = services["planning"]["environment"]
        assert "mcp_planning" in planning_env["DATABASE_URL"]
        assert "INTERNAL_JWT_SECRET" in planning_env

    def test_env_example_documents_new_service_and_kvm_vars(self) -> None:
        text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        for expected in (
            "MCP_NUMERICS_URL=http://numerics:8014/mcp",
            "MCP_NUMERICS_SCOPE=mcp:numerics",
            "MCP_NUMERICS_TIMEOUT_SECONDS=125",
            "MCP_NUMERICS_CALL_BUDGET_SECONDS=130",
            "MCP_PLANNING_URL=http://planning:8015/mcp",
            "MCP_PLANNING_SCOPE=mcp:planning",
            "SOLVER_BACKEND=worker_pool",
            "SOLVER_MAX_WALLTIME_SECONDS=",
            "SOLVER_WORKER_TOKEN=",
            "SOLVER_WORKER_REPLICAS=",
            "DRAFT_SANDBOX_PROVIDER=microsandbox",
            "KVM_GID=",
        ):
            assert expected in text, expected

    def test_kvm_override_separates_linux_device_mapping_from_default_compose(self) -> None:
        raw_compose = COMPOSE_PATH.read_text(encoding="utf-8")
        assert "/dev/kvm" not in raw_compose
        default_runtime = self.compose()["services"]["agent-runtime"]
        assert "/dev/kvm" not in yaml.safe_dump(default_runtime)

        assert KVM_OVERRIDE_PATH.is_file()
        override = yaml.safe_load(KVM_OVERRIDE_PATH.read_text(encoding="utf-8"))
        runtime_override = override["services"]["agent-runtime"]
        devices = runtime_override.get("devices", [])
        assert any("/dev/kvm" in str(device) for device in devices)
        group_add = runtime_override.get("group_add", [])
        assert group_add and "KVM_GID" in str(group_add)
        assert not runtime_override.get("privileged")
        assert "privileged" not in KVM_OVERRIDE_PATH.read_text(encoding="utf-8")

        readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
        for phrase in (
            "docker-compose.kvm.yml",
            "KVM_GID",
            "DRAFT_SANDBOX_PROVIDER",
            "solver-net",
            "numerics",
            "planning",
            "solver-worker",
        ):
            assert phrase in readme, f"deploy/README.md missing {phrase}"

    def test_docker_compose_config_validates_default_and_kvm_override(self) -> None:
        if shutil.which("docker") is None:
            pytest.skip("docker CLI not available")
        default_result = subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE_PATH), "config", "-q"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert default_result.returncode == 0, default_result.stderr

        env = {**os.environ, "KVM_GID": "109"}
        override_result = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(COMPOSE_PATH),
                "-f",
                str(KVM_OVERRIDE_PATH),
                "config",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert override_result.returncode == 0, override_result.stderr
        merged = yaml.safe_load(override_result.stdout)
        runtime = merged["services"]["agent-runtime"]
        assert any("/dev/kvm" in str(item) for item in runtime.get("devices", []))
        assert any("109" in str(group) for group in runtime.get("group_add", []))
        for service_name in ("numerics", "planning", "solver-worker"):
            assert not merged["services"][service_name].get("ports"), service_name
        assert merged["networks"]["solver-net"]["internal"] is True

    def test_agent_runtime_sandbox_env_and_mounts_close_offline_loop(self) -> None:
        compose = self.compose()
        runtime = compose["services"]["agent-runtime"]
        env = runtime["environment"]
        assert env["DRAFT_SANDBOX_PROVIDER"] == "${DRAFT_SANDBOX_PROVIDER:-microsandbox}"
        assert "sextans-numerics:" in env["DRAFT_SANDBOX_IMAGE"]
        assert "SEXTANS_VERSION" in env["DRAFT_SANDBOX_IMAGE"]
        assert (
            env["DRAFT_GVISOR_RUNSC_PATH"]
            == "${DRAFT_GVISOR_RUNSC_PATH:-/opt/sextans-sandbox/bin/runsc}"
        )
        assert env["DRAFT_GVISOR_RUNSC_SHA256"] == "${DRAFT_GVISOR_RUNSC_SHA256:-}"
        assert (
            env["DRAFT_GVISOR_TEMPLATE_ROOTFS"]
            == "${DRAFT_GVISOR_TEMPLATE_ROOTFS:-/opt/sextans-sandbox/rootfs}"
        )
        assert (
            env["DRAFT_GVISOR_BUNDLE_ROOT"]
            == "${DRAFT_GVISOR_BUNDLE_ROOT:-/var/lib/sextans/draft-sandbox}"
        )
        assert env["MSB_HOME"] == "/var/lib/sextans/msb-home"

        volumes = runtime["volumes"]
        assert "./sandbox/bin:/opt/sextans-sandbox/bin:ro" in volumes
        assert "./sandbox/rootfs:/opt/sextans-sandbox/rootfs:ro" in volumes
        assert "./sandbox/msb-home:/var/lib/sextans/msb-home" in volumes
        assert not any("/dev/kvm" in str(v) or "docker.sock" in str(v) for v in volumes)
        assert not runtime.get("privileged")
        assert "devices" not in runtime

        example = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        for key in (
            "DRAFT_SANDBOX_IMAGE",
            "DRAFT_GVISOR_RUNSC_PATH",
            "DRAFT_GVISOR_RUNSC_SHA256",
            "DRAFT_GVISOR_TEMPLATE_ROOTFS",
            "DRAFT_GVISOR_BUNDLE_ROOT",
        ):
            assert re.search(rf"^{key}=", example, flags=re.M), key

    def test_compose_config_matches_installed_materials_closed_loop(
        self, tmp_path: Path
    ) -> None:
        if shutil.which("docker") is None:
            pytest.skip("docker CLI not available")
        script = ROOT / "deploy/offline/sandbox_materials.py"
        src = tmp_path / "src"
        src.mkdir()
        runsc = src / "runsc"
        runsc.write_bytes(b"#!/bin/sh\necho pinned\n")
        runsc.chmod(0o755)
        digest = hashlib.sha256(runsc.read_bytes()).hexdigest()
        rootfs = src / "rootfs.tar.gz"
        with tarfile.open(rootfs, "w:gz") as archive:
            data = b"#!/bin/sh\n"
            info = tarfile.TarInfo("bin/python3.12")
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
        msb_tar = src / "sandbox-image.tar"
        with tarfile.open(msb_tar, "w") as archive:
            payload = b'{"schemaVersion":2}\n'
            info = tarfile.TarInfo("manifest.json")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))

        msb_bin = tmp_path / "msb"
        msb_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        msb_bin.chmod(0o755)

        install_dir = tmp_path / "deployed"
        install_dir.mkdir()
        shutil.copyfile(COMPOSE_PATH, install_dir / "docker-compose.yml")
        image_ref = "sextans-numerics:7.7.7-test"
        stage_env = {
            **os.environ,
            "DRAFT_RUNSC_BINARY": str(runsc),
            "DRAFT_GVISOR_ROOTFS_ARCHIVE": str(rootfs),
            "DRAFT_MSB_OCI_ARCHIVE": str(msb_tar),
            "DRAFT_RUNSC_SHA256": digest,
        }
        staged = subprocess.run(
            [
                sys.executable,
                str(script),
                "stage",
                "--package-dir",
                str(install_dir),
                "--image-ref",
                image_ref,
            ],
            env=stage_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert staged.returncode == 0, staged.stderr
        installed = subprocess.run(
            [
                sys.executable,
                str(script),
                "install",
                "--package-dir",
                str(install_dir),
                "--install-dir",
                str(install_dir),
                "--msb-bin",
                str(msb_bin),
            ],
            env={**os.environ, "MSB_BIN": str(msb_bin)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert installed.returncode == 0, installed.stderr

        rendered = subprocess.run(
            ["docker", "compose", "--env-file", ".env", "config"],
            cwd=install_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        assert rendered.returncode == 0, rendered.stderr
        merged = yaml.safe_load(rendered.stdout)
        runtime = merged["services"]["agent-runtime"]
        assert "/dev/kvm" not in str(runtime)
        env = runtime["environment"]
        assert env["DRAFT_GVISOR_RUNSC_SHA256"] == digest
        assert env["DRAFT_GVISOR_RUNSC_PATH"] == "/opt/sextans-sandbox/bin/runsc"
        assert env["DRAFT_GVISOR_TEMPLATE_ROOTFS"] == "/opt/sextans-sandbox/rootfs"
        assert env["DRAFT_SANDBOX_IMAGE"] == image_ref
        assert env["MSB_HOME"] == "/var/lib/sextans/msb-home"

        mounts = {
            m["target"]: m for m in runtime.get("volumes", []) if isinstance(m, dict)
        }
        expected_mounts = {
            str(install_dir / "sandbox/bin"): "/opt/sextans-sandbox/bin",
            str(install_dir / "sandbox/rootfs"): "/opt/sextans-sandbox/rootfs",
            str(install_dir / "sandbox/msb-home"): env["MSB_HOME"],
        }
        for host_path, container_path in expected_mounts.items():
            assert container_path in mounts, (container_path, mounts)
            assert Path(mounts[container_path]["source"]).resolve() == Path(host_path).resolve()
        assert (install_dir / "sandbox/bin/runsc").is_file()
        assert (install_dir / "sandbox/msb-home").is_dir()

    def test_offline_dry_runs_migrate_mcps_but_never_worker(self, tmp_path: Path) -> None:
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "VERSION").write_text("0.3.3\n", encoding="utf-8")
        (pkg / "CHANGELOG.md").write_text("## [0.3.3] - 2026-12-29\n", encoding="utf-8")
        cases = [
            (
                ROOT / "deploy/offline/install.sh",
                ["--dry-run", "--package", str(pkg)],
            ),
            (
                ROOT / "deploy/upgrade/upgrade.sh",
                ["--dry-run", "--package", str(pkg)],
            ),
            (
                ROOT / "deploy/backup/restore.sh",
                ["--dry-run", "--target-time", "2026-12-19 08:30:00+00"],
            ),
            (
                ROOT / "deploy/upgrade/rollback.sh",
                ["--dry-run", "--package", str(pkg)],
            ),
        ]
        for script, args in cases:
            result = self.run_script(script, *args)
            assert result.returncode == 0, (script.name, result.stderr)
            lines = result.stdout.splitlines()
            for line in lines:
                if "alembic" in line:
                    assert "solver-worker" not in line, (script.name, line)
            if script.name != "rollback.sh":
                migrate_lines = [line for line in lines if "alembic upgrade head" in line]
                if script.name in {"install.sh", "upgrade.sh", "restore.sh"}:
                    assert any("numerics" in line for line in migrate_lines), script.name
                    assert any("planning" in line for line in migrate_lines), script.name

    def test_build_package_includes_both_new_images_in_offline_archive(
        self, tmp_path: Path
    ) -> None:
        script = (ROOT / "deploy/offline/build_package.sh").read_text(encoding="utf-8")
        block = re.search(r"BUILT_IMAGES=\((.*?)\)", script, re.S)
        assert block is not None
        assert "sextans-numerics:" in block.group(1)
        assert "sextans-planning:" in block.group(1)

        result = self.run_script(
            ROOT / "deploy/offline/build_package.sh",
            "--dry-run",
            "--version",
            "0.3.3",
            "--output",
            str(tmp_path / "dist"),
        )
        assert result.returncode == 0, result.stderr
        save_lines = [line for line in result.stdout.splitlines() if "docker save" in line]
        assert save_lines
        assert any("sextans-numerics:0.3.3" in line for line in save_lines)
        assert any("sextans-planning:0.3.3" in line for line in save_lines)

    def test_tool_catalog_registers_draft_bash_and_solver_tools_not_report_tools(self) -> None:
        catalog = ToolCatalog.default()
        names = set(catalog.names())
        report_tool_names = {
            "submit_experiment_planning_report",
            "search_experiment_planning_reports",
        }
        assert report_tool_names <= names
        assert "validate_experiment_planning_report" not in names
        assert "get_validation_report" not in names
        assert catalog.get("Bash").mcp_server == "sandbox-bash"
        solve = catalog.get("solve_model")
        assert solve is not None and solve.mcp_server == "numerics"
        assert solve.side_effecting is True
        get_result = catalog.get("get_run_result")
        assert get_result is not None and get_result.mcp_server == "numerics"
        assert get_result.side_effecting is False
        planning_tools = {
            name for name in names if catalog.mcp_server_for(name) == "planning"
        }
        assert planning_tools == report_tool_names
        other_servers = {
            catalog.get(name).mcp_server
            for name in names - {"Bash", "solve_model", "get_run_result"} - report_tool_names
        }
        assert "numerics" not in other_servers
        assert "planning" not in other_servers
        assert "sandbox-bash" not in other_servers
