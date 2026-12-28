from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import microsandbox
import pytest
from runtime.app.sandbox.gvisor import GvisorConfig, GvisorSandboxProvider
from runtime.app.sandbox.microsandbox import (
    MicrosandboxConfig,
    MicrosandboxSandboxProvider,
)
from runtime.app.sandbox.model import CommandLimits


class RealMicrosandboxChecks:
    async def run_suite(self, provider: MicrosandboxSandboxProvider) -> None:
        limits = CommandLimits(walltime_seconds=20, cpu_seconds=15)
        try:
            await provider.write_file("smoke-main", "draft.py", b"print(6 * 7)\n")
            run = await provider.exec("smoke-main", "python3 draft.py", limits)
            assert run.exit_code == 0, run.stderr
            assert "42" in run.stdout

            uid = await provider.exec("smoke-main", "id -u", limits)
            assert uid.exit_code == 0
            assert uid.stdout.strip() == "10001"

            uid_file = await provider.exec(
                "smoke-other", "cat draft.py", limits
            )
            assert uid_file.exit_code != 0

            net = await provider.exec(
                "smoke-main",
                "python3 -c 'import socket; socket.create_connection((\"1.1.1.1\", 443), 2)'",
                limits,
            )
            assert net.exit_code != 0

            big_code = "import sys; sys.stdout.write('Z' * 100000)"
            big = await provider.exec(
                "smoke-main", f"python3 -c \"{big_code}\"", limits
            )
            assert big.stdout_truncated is True
            assert big.stdout_sha256 == hashlib.sha256(b"Z" * 100000).hexdigest()

            killed = await provider.exec(
                "smoke-main",
                "echo partial; sleep 30",
                CommandLimits(walltime_seconds=1),
            )
            assert killed.timed_out is True
            assert "partial" in killed.stdout

            bg = await provider.exec(
                "smoke-main",
                "echo bg-start; sleep 30",
                CommandLimits(
                    run_in_background=True,
                    background_hard_seconds=2,
                    background_log_path="logs/smoke.log",
                ),
            )
            assert bg.exit_code is None
            marker_seen = False
            for _ in range(50):
                await asyncio.sleep(0.1)
                try:
                    raw = await provider.read_file(
                        "smoke-main", "logs/smoke.log"
                    )
                except FileNotFoundError:
                    continue
                if "超时" in raw.decode("utf-8", errors="replace"):
                    marker_seen = True
                    break
            assert marker_seen
        finally:
            await provider.close()


class RealGvisorChecks:
    async def run_suite(self, provider: GvisorSandboxProvider) -> None:
        limits = CommandLimits(walltime_seconds=20, cpu_seconds=15)
        try:
            await provider.write_file("smoke-gv", "hello.txt", b"draft-value\n")
            first = await provider.exec("smoke-gv", "cat hello.txt", limits)
            assert first.exit_code == 0, first.stderr
            assert "draft-value" in first.stdout
            uid = await provider.exec("smoke-gv", "id -u", limits)
            assert uid.stdout.strip() == "10001"
            killed = await provider.exec(
                "smoke-gv",
                "echo pre; sleep 30",
                CommandLimits(walltime_seconds=1),
            )
            assert killed.timed_out is True
            assert killed.signal == 9
        finally:
            await provider.close()


@pytest.mark.sandbox_microsandbox
class TestMicrosandboxRealSmoke:
    def provider_or_skip(self) -> MicrosandboxSandboxProvider:
        bundled = (
            Path(microsandbox.__file__).parent / "_bundled" / "bin" / "msb"
        )
        msb = str(bundled) if bundled.is_file() else shutil.which("msb")
        if msb is None or not os.path.isfile(msb):
            pytest.skip("未找到 microsandbox 运行时 CLI，跳过真实微虚拟机测试")
        doctor = subprocess.run(
            [msb, "doctor"], capture_output=True, text=True, timeout=30, check=False
        )
        if doctor.returncode != 0:
            pytest.skip(f"宿主机 microsandbox 虚拟化能力未就绪：{doctor.stdout[-200:]}")
        image = os.environ.get("DRAFT_SANDBOX_SMOKE_IMAGE", "sextans-numerics:0.3.2")
        inspect = subprocess.run(
            [msb, "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if inspect.returncode != 0:
            pytest.skip(
                "本地未缓存草稿试跑离线镜像（PullPolicy.NEVER 禁止网络拉取，已干净跳过）"
            )
        return MicrosandboxSandboxProvider(MicrosandboxConfig(image=image))

    async def test_real_microvm_contract_smoke(self) -> None:
        provider = self.provider_or_skip()
        await RealMicrosandboxChecks().run_suite(provider)


@pytest.mark.sandbox_gvisor
class TestGvisorRealSmoke:
    def provider_or_skip(self) -> GvisorSandboxProvider:
        if not sys.platform.startswith("linux"):
            pytest.skip("gVisor runsc 真实集成测试需要 Linux 宿主机，当前平台干净跳过")
        runsc = os.environ.get("DRAFT_GVISOR_RUNSC_PATH") or shutil.which("runsc")
        if not runsc or not os.path.isfile(runsc):
            pytest.skip("宿主机未安装固定版本 runsc 二进制，干净跳过")
        rootfs = os.environ.get("DRAFT_GVISOR_ROOTFS", "")
        if not rootfs or not os.path.isdir(rootfs):
            pytest.skip("未提供已离线安装且含科学栈的 gVisor 固定模板 rootfs，干净跳过")
        systemd_run = shutil.which("systemd-run")
        if not systemd_run or not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
            pytest.skip("宿主机缺少 cgroup v2 或 systemd-run，干净跳过")
        scope_probe = subprocess.run(
            [systemd_run, "--scope", "--quiet", "--property=Delegate=yes", "/bin/true"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if scope_probe.returncode != 0:
            pytest.skip("宿主机未委派 systemd cgroup v2 Delegate=yes 作用域，干净跳过")
        bundle_root = tempfile.mkdtemp(prefix="sextans-gvisor-smoke-")
        return GvisorSandboxProvider(
            GvisorConfig(
                runsc_path=runsc,
                runsc_sha256=hashlib.sha256(Path(runsc).read_bytes()).hexdigest(),
                template_rootfs=rootfs,
                bundle_root=bundle_root,
            )
        )

    async def test_real_gvisor_contract_smoke(self) -> None:
        provider = self.provider_or_skip()
        await RealGvisorChecks().run_suite(provider)
