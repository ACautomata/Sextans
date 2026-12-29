from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from runtime.app.sandbox.gvisor import (
    GvisorCommandBuilder,
    GvisorConfig,
    GvisorSandboxProvider,
)
from runtime.app.sandbox.model import CommandLimits
from test_sandbox_adapters_contract import SandboxAdapterFactory


class TestGvisorScopeAndQuota192:
    def make_builder(self, tmp_path: Path) -> GvisorCommandBuilder:
        runsc = tmp_path / "runsc"
        runsc.write_bytes(b"pinned-runsc")
        runsc.chmod(0o755)
        rootfs = tmp_path / "rootfs"
        rootfs.mkdir(exist_ok=True)
        return GvisorCommandBuilder(
            GvisorConfig(
                runsc_path=str(runsc),
                runsc_sha256=hashlib.sha256(b"pinned-runsc").hexdigest(),
                template_rootfs=str(rootfs),
                bundle_root=str(tmp_path / "bundles"),
                cgroup_mount=str(tmp_path / "cgroup"),
            )
        )

    def test_scope_wraps_runsc_lifecycle_and_rejects_non_runsc(self, tmp_path: Path) -> None:
        builder = self.make_builder(tmp_path)
        cid = "cid12345"
        bundle = str(tmp_path / "bundle")
        create = builder.create_argv(cid, bundle)
        scoped = builder.scope_argv(cid, 60, create)
        assert scoped[0] == "systemd-run"
        assert "--scope" in scoped
        assert any("Delegate=yes" in tok for tok in scoped)
        assert any("KillMode=control-group" in tok for tok in scoped)
        assert "/bin/sleep" not in scoped
        assert scoped[-len(create) :] == create
        assert "--platform=systrap" in scoped
        assert "--network=none" in scoped

        with pytest.raises(ValueError):
            builder.scope_argv(cid, 60, ["/bin/sleep", "60"])

    def test_oci_workspace_mount_has_kernel_disk_and_inode_quota(self, tmp_path: Path) -> None:
        builder = self.make_builder(tmp_path)
        limits = CommandLimits(
            disk_quota_bytes=64 * 1024**2,
            inode_quota=1234,
            memory_bytes=256 * 1024**2,
            cpus=2,
        )
        spec = builder.oci_spec(
            cid="cid12345",
            workspace_dir=str(tmp_path / "ws"),
            io_dir=str(tmp_path / "io"),
            command="echo ok",
            limits=limits,
            cgroups_path="/sextans-draft/cid12345",
        )
        assert spec["root"]["readonly"] is True
        mounts = {m["destination"]: m for m in spec["mounts"]}
        ws_mount = mounts["/workspace"]
        assert ws_mount["type"] == "tmpfs"
        options = ws_mount["options"]
        assert f"size={limits.disk_quota_bytes}" in options
        assert f"nr_inodes={limits.inode_quota}" in options
        assert "rw" in options
        # Persistent seed mount is strictly read-only inside guest.
        assert mounts["/seed"]["type"] == "bind"
        assert mounts["/seed"]["source"] == str((tmp_path / "ws").resolve())
        assert "ro" in mounts["/seed"]["options"]
        assert "rw" not in mounts["/seed"]["options"]
        tmp_mount = mounts["/tmp"]
        assert tmp_mount["type"] == "tmpfs"
        assert f"size={limits.disk_quota_bytes}" in tmp_mount["options"]
        assert f"nr_inodes={limits.inode_quota}" in tmp_mount["options"]

    def test_background_log_mount_lives_outside_workspace_tmpfs(
        self, tmp_path: Path
    ) -> None:
        builder = self.make_builder(tmp_path)
        limits = CommandLimits(
            run_in_background=True,
            background_log_path="logs/bg.log",
        )
        spec = builder.oci_spec(
            cid="cid12345",
            workspace_dir=str(tmp_path / "ws"),
            io_dir=str(tmp_path / "io"),
            command="echo bg",
            limits=limits,
            cgroups_path="/sextans-draft/cid12345",
        )
        mounts = {m["destination"]: m for m in spec["mounts"]}
        log_mount = mounts["/draft-logs"]
        assert log_mount["type"] == "bind"
        assert log_mount["source"] == str(tmp_path / "ws" / "logs")
        assert all(
            not dest.startswith("/draft-logs")
            for dest in mounts
            if dest != "/draft-logs"
        )
        assert "/draft-logs/bg.log" in spec["process"]["args"]
        assert builder.log_bind(CommandLimits(), str(tmp_path / "ws")) is None

    async def test_all_runsc_lifecycle_calls_run_inside_scopes(self, tmp_path: Path) -> None:
        factory = SandboxAdapterFactory(tmp_path)
        runner = factory.gvisor_runner
        provider = factory.gvisor_provider
        ok = await provider.exec(
            "ws-scoped-ok",
            "echo scoped-ok > out.txt; cat out.txt",
            CommandLimits(walltime_seconds=5, cpu_seconds=5),
        )
        assert ok.exit_code == 0
        assert ok.stdout.strip() == "scoped-ok"
        assert ok.file_hashes

        timed = await provider.exec(
            "ws-scoped-timeout",
            "sleep 30",
            CommandLimits(walltime_seconds=1, cpu_seconds=5),
        )
        assert timed.timed_out is True
        assert timed.signal == 9

        assert runner.calls, "expected runsc lifecycle invocations"
        assert all(call[0] == "systemd-run" for call in runner.calls), runner.calls
        for required in ("create", "start", "wait", "kill", "delete"):
            assert required in runner.scoped_subcommands
        assert all(call[0] == "systemd-run" for call in runner.calls)
        assert runner.deleted, "containers were not deleted after exec"

    async def test_missing_cgroup_dir_fails_closed_and_cleans_container(
        self, tmp_path: Path
    ) -> None:
        factory = SandboxAdapterFactory(tmp_path)
        factory.gvisor_runner.cgroup_faults.missing_dir = True
        with pytest.raises(RuntimeError):
            await factory.gvisor_provider.exec(
                "ws-cg-missing",
                "echo should-not-run",
                CommandLimits(walltime_seconds=5, cpu_seconds=5),
            )
        runner = factory.gvisor_runner
        assert "start" not in runner.scoped_subcommands, "started container without cgroup limits"
        assert runner.procs == {}
        assert runner.deleted, "failed container was not deleted"

    async def test_missing_cgroup_controller_file_fails_closed(self, tmp_path: Path) -> None:
        factory = SandboxAdapterFactory(tmp_path)
        factory.gvisor_runner.cgroup_faults.omitted_files = {"memory.max"}
        with pytest.raises(RuntimeError):
            await factory.gvisor_provider.exec(
                "ws-cg-mem-missing",
                "echo should-not-run",
                CommandLimits(walltime_seconds=5, cpu_seconds=5),
            )
        assert "start" not in factory.gvisor_runner.scoped_subcommands
        assert factory.gvisor_runner.procs == {}

    async def test_workspace_persistence_and_disk_inode_quota_enforced(
        self, tmp_path: Path
    ) -> None:
        factory = SandboxAdapterFactory(tmp_path)
        provider: GvisorSandboxProvider = factory.gvisor_provider

        first = await provider.exec(
            "ws-persist",
            "printf 'alpha' > a.txt",
            CommandLimits(walltime_seconds=10, cpu_seconds=10),
        )
        assert first.exit_code == 0, first.stderr
        second = await provider.exec(
            "ws-persist",
            "cat a.txt",
            CommandLimits(walltime_seconds=10, cpu_seconds=10),
        )
        assert second.exit_code == 0
        assert second.stdout == "alpha"

        inode_limits = CommandLimits(
            walltime_seconds=10,
            cpu_seconds=10,
            inode_quota=2,
            disk_quota_bytes=64 * 1024**2,
        )
        res = await provider.exec(
            "ws-inode-cap",
            "echo one > f1.txt; echo two > f2.txt; echo three > f3.txt; echo four > f4.txt",
            inode_limits,
        )
        assert res.exit_code == 0, res.stderr
        ws_dir = Path(provider.workspace_host_dir("ws-inode-cap"))
        files = [p for p in ws_dir.rglob("*") if p.is_file()]
        assert 1 <= len(files) <= 2, files

        byte_limits = CommandLimits(
            walltime_seconds=10,
            cpu_seconds=10,
            disk_quota_bytes=600,
            inode_quota=100,
        )
        b_res = await provider.exec(
            "ws-byte-cap",
            "python3 -c \"open('a.bin','wb').write(b'a'*400); open('b.bin','wb').write(b'b'*400)\"",
            byte_limits,
        )
        assert b_res.exit_code == 0, b_res.stderr
        byte_ws = Path(provider.workspace_host_dir("ws-byte-cap"))
        byte_files = [p for p in byte_ws.rglob("*") if p.is_file()]
        assert byte_files, "expected at least one file synced within byte quota"
        assert sum(p.stat().st_size for p in byte_files) <= 600
