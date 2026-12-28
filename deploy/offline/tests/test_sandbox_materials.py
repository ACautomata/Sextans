from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from offline.manifest import PackageManifest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "deploy/offline/sandbox_materials.py"
BUILD_SCRIPT = ROOT / "deploy/offline/build_package.sh"
INSTALL_SCRIPT = ROOT / "deploy/offline/install.sh"
APPARMOR_PROFILE = ROOT / "deploy/sandbox/apparmor/sextans-draft-sandbox"


class OfflineMaterialBuilder:
    def make_docker_stub(self, bin_dir: Path) -> dict[str, str]:
        bin_dir.mkdir(parents=True, exist_ok=True)
        docker = bin_dir / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == save ]]; then while [[ "$1" != -o ]]; do shift; done; '
            'printf images > "$2"; fi\n',
            encoding="utf-8",
        )
        docker.chmod(0o755)
        return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    def write_runsc(self, path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"#!/bin/sh\necho fake-runsc\n")
        path.chmod(0o755)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def write_rootfs(self, path: Path, member: str = "bin/python3.12") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(path, "w:gz") as archive:
            data = b"#!/bin/sh\n"
            info = tarfile.TarInfo(member)
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
            link_info = tarfile.TarInfo("bin/python")
            link_info.type = tarfile.SYMTYPE
            link_info.linkname = "python3.12"
            archive.addfile(link_info)

    def write_msb_archive(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(path, "w") as archive:
            payload = b'{"schemaVersion":2}\n'
            info = tarfile.TarInfo("manifest.json")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))

    def material_env(self, root: Path) -> tuple[dict[str, str], str]:
        digest = self.write_runsc(root / "sources/runsc")
        rootfs = root / "sources/rootfs.tar.gz"
        oci = root / "sources/sandbox-image.tar"
        self.write_rootfs(rootfs)
        self.write_msb_archive(oci)
        env = {
            **os.environ,
            "DRAFT_RUNSC_BINARY": str(root / "sources/runsc"),
            "DRAFT_GVISOR_ROOTFS_ARCHIVE": str(rootfs),
            "DRAFT_MSB_OCI_ARCHIVE": str(oci),
            "DRAFT_RUNSC_SHA256": digest,
        }
        return env, digest

    def make_msb_stub(self, bin_dir: Path) -> tuple[Path, Path]:
        bin_dir.mkdir(parents=True, exist_ok=True)
        log = bin_dir / "msb-calls.log"
        msb = bin_dir / "msb"
        msb.write_text(
            "#!/usr/bin/env bash\n"
            f'printf \'%s\\n\' "$*" >> "{log}"\n'
            'if [[ "$1" == doctor ]]; then\n'
            '  exit "${MSB_STUB_DOCTOR_RC:-0}"\n'
            "fi\n"
            'if [[ "$1" == load ]]; then\n'
            '  exit "${MSB_STUB_LOAD_RC:-0}"\n'
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        msb.chmod(0o755)
        return msb, log

    def run_python(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def run_bash(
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


class TestSandboxOfflineMaterials:
    @pytest.fixture
    def builder(self) -> OfflineMaterialBuilder:
        return OfflineMaterialBuilder()

    def test_build_package_dry_run_lists_sandbox_materials(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        dist = tmp_path / "dist"
        result = builder.run_bash(
            BUILD_SCRIPT, "--dry-run", "--version", "9.9.9-test", "--output", str(dist)
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "sandbox-materials" in output
        assert "runsc" in output
        assert "msb" in output
        assert "sandbox_materials.py" in output
        assert output.index("sandbox_materials.py") < output.index("manifest.py generate")
        assert not dist.exists()

    def test_build_package_stages_materials_into_package_manifest(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        env, digest = builder.material_env(tmp_path)
        env = builder.make_docker_stub(tmp_path / "bin") | {
            key: value for key, value in env.items() if key.startswith("DRAFT_")
        }
        result = builder.run_bash(
            BUILD_SCRIPT,
            "--version",
            "9.9.9-test",
            "--skip-build",
            "--output",
            str(tmp_path / "dist"),
            env=env,
        )
        assert result.returncode == 0, result.stderr
        tarball = tmp_path / "dist/sextans-offline-9.9.9-test.tar.gz"
        extract_root = tmp_path / "extracted"
        with tarfile.open(tarball) as archive:
            archive.extractall(extract_root, filter="data")
        package = extract_root / "sextans-offline-9.9.9-test"
        manifest = PackageManifest.load(package / "manifest.json")
        assert manifest.verify(package) == []

        staged_runsc = package / "sandbox-materials/bin/runsc"
        assert staged_runsc.is_file()
        assert staged_runsc.stat().st_mode & stat.S_IXUSR
        assert hashlib.sha256(staged_runsc.read_bytes()).hexdigest() == digest

        info = json.loads(
            (package / "sandbox-materials/sandbox-materials.json").read_text(encoding="utf-8")
        )
        assert info["materials"]["runsc"]["sha256"] == digest
        assert info["materials"]["runsc"]["bundled"] is True
        assert info["materials"]["msb_archive"]["bundled"] is True
        assert info["materials"]["rootfs_archive"]["bundled"] is True

        checksum_lines = (
            (package / "sandbox-materials/SHA256SUMS").read_text(encoding="utf-8").splitlines()
        )
        assert f"{digest}  bin/runsc" in checksum_lines
        assert (package / "deploy/sandbox/apparmor/sextans-draft-sandbox").is_file()

    def test_build_package_rejects_runsc_hash_mismatch(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        env, _digest = builder.material_env(tmp_path)
        stub_env = builder.make_docker_stub(tmp_path / "bin")
        env = {**stub_env, **{k: v for k, v in env.items() if k.startswith("DRAFT_")}}
        env["DRAFT_RUNSC_SHA256"] = "0" * 64
        result = builder.run_bash(
            BUILD_SCRIPT,
            "--version",
            "9.9.9-test",
            "--skip-build",
            "--output",
            str(tmp_path / "dist"),
            env=env,
        )
        assert result.returncode != 0

    def test_stage_and_install_dry_run_prints_plan_without_writing(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        package = tmp_path / "pkg"
        package.mkdir()
        target = tmp_path / "target"
        result = builder.run_python(
            "install",
            "--package-dir",
            str(package),
            "--install-dir",
            str(target),
            "--dry-run",
        )
        assert result.returncode == 0, result.stderr
        assert "SHA256" in result.stdout or "SHA-256" in result.stdout
        assert "runsc" in result.stdout
        assert "msb load" in result.stdout
        assert str(target) in result.stdout
        assert not target.exists()

        install_script_dry = builder.run_bash(
            INSTALL_SCRIPT, "--dry-run", "--package", str(package), "--install-dir", str(target)
        )
        assert install_script_dry.returncode == 0, install_script_dry.stderr
        assert "msb load" in install_script_dry.stdout
        assert "sandbox_materials.py" in install_script_dry.stdout
        assert install_script_dry.stdout.index("msb load") < install_script_dry.stdout.index(
            "docker network create"
        )
        assert not target.exists()

    def test_install_verifies_checksums_installs_runsc_and_loads_msb_offline(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        env, digest = builder.material_env(tmp_path)
        package = tmp_path / "pkg"
        package.mkdir()
        staged = builder.run_python("stage", "--package-dir", str(package), env=env)
        assert staged.returncode == 0, staged.stderr

        msb, log = builder.make_msb_stub(tmp_path / "msb-bin")
        target = tmp_path / "install"
        installed = builder.run_python(
            "install",
            "--package-dir",
            str(package),
            "--install-dir",
            str(target),
            "--msb-bin",
            str(msb),
            env={**os.environ, "DRAFT_RUNSC_BINARY": "", "MSB_BIN": str(msb)},
        )
        assert installed.returncode == 0, installed.stderr

        runsc_target = target / "sandbox/bin/runsc"
        assert runsc_target.is_file()
        assert runsc_target.stat().st_mode & stat.S_IXUSR
        assert stat.S_IMODE(runsc_target.stat().st_mode) == 0o755
        assert hashlib.sha256(runsc_target.read_bytes()).hexdigest() == digest
        assert (target / "sandbox/rootfs/bin/python3.12").is_file()

        calls = log.read_text(encoding="utf-8")
        assert "doctor" in calls
        load_lines = [line for line in calls.splitlines() if line.startswith("load ")]
        assert len(load_lines) == 1
        assert "-i" in load_lines[0]
        assert str(package / "sandbox-materials/microsandbox/sandbox-image.tar") in load_lines[0]
        assert "pull" not in calls

    def test_install_rejects_tampered_material_before_any_write(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        env, _digest = builder.material_env(tmp_path)
        package = tmp_path / "pkg"
        package.mkdir()
        assert (
            builder.run_python("stage", "--package-dir", str(package), env=env).returncode == 0
        )
        runsc = package / "sandbox-materials/bin/runsc"
        runsc.write_bytes(runsc.read_bytes() + b"tampered")

        msb, log = builder.make_msb_stub(tmp_path / "msb-bin")
        target = tmp_path / "install"
        result = builder.run_python(
            "install",
            "--package-dir",
            str(package),
            "--install-dir",
            str(target),
            "--msb-bin",
            str(msb),
        )
        assert result.returncode != 0
        assert not (target / "sandbox/bin/runsc").exists()
        assert not log.exists() or "load " not in log.read_text(encoding="utf-8")

    def test_install_missing_host_capability_skips_msb_load_without_network(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        env, _digest = builder.material_env(tmp_path)
        package = tmp_path / "pkg"
        package.mkdir()
        assert (
            builder.run_python("stage", "--package-dir", str(package), env=env).returncode == 0
        )

        msb, log = builder.make_msb_stub(tmp_path / "msb-bin")
        target = tmp_path / "install"
        result = builder.run_python(
            "install",
            "--package-dir",
            str(package),
            "--install-dir",
            str(target),
            "--msb-bin",
            str(msb),
            env={**os.environ, "MSB_STUB_DOCTOR_RC": "1", "MSB_BIN": str(msb)},
        )
        assert result.returncode == 0, result.stderr
        assert (target / "sandbox/bin/runsc").is_file()
        calls = log.read_text(encoding="utf-8")
        assert "load " not in calls
        combined = result.stdout + result.stderr
        assert "能力" in combined
        assert "pull" not in combined

    def test_install_without_sandbox_materials_dir_is_clean_noop(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        package = tmp_path / "pkg"
        package.mkdir()
        target = tmp_path / "target"
        result = builder.run_python(
            "install", "--package-dir", str(package), "--install-dir", str(target)
        )
        assert result.returncode == 0, result.stderr
        assert not target.exists()
        assert "沙箱" in result.stdout + result.stderr

    def test_install_rejects_unsafe_rootfs_archive_member(
        self, builder: OfflineMaterialBuilder, tmp_path: Path
    ) -> None:
        env, _digest = builder.material_env(tmp_path)
        bad_rootfs = tmp_path / "bad-rootfs.tar.gz"
        with tarfile.open(bad_rootfs, "w:gz") as archive:
            info = tarfile.TarInfo("../escape.txt")
            data = b"bad"
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        env["DRAFT_GVISOR_ROOTFS_ARCHIVE"] = str(bad_rootfs)
        package = tmp_path / "pkg"
        package.mkdir()
        assert (
            builder.run_python("stage", "--package-dir", str(package), env=env).returncode == 0
        )
        target = tmp_path / "install"
        result = builder.run_python(
            "install", "--package-dir", str(package), "--install-dir", str(target)
        )
        assert result.returncode != 0
        assert not (tmp_path / "escape.txt").exists()

    def test_apparmor_profile_is_minimal_userns_profile(self) -> None:
        assert APPARMOR_PROFILE.is_file()
        text = APPARMOR_PROFILE.read_text(encoding="utf-8")
        assert "sextans-draft-sandbox" in text
        assert "userns," in text
        assert "abstractions/base" in text
        assert "unconfined" not in text
        assert "sysctl" not in text or "deny" in text
        for line in text.splitlines():
            stripped = line.strip()
            if "docker.sock" in stripped or "kvm" in stripped:
                assert stripped.startswith("#") or stripped.startswith("deny ")
