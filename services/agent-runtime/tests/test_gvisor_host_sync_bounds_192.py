from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from runtime.app.sandbox.gvisor import WorkspaceFileStore
from runtime.app.sandbox.model import CommandLimits
from runtime.app.sandbox.process import StreamAccumulator
from test_sandbox_adapters_contract import SandboxAdapterFactory


@dataclass(frozen=True)
class HashEntryStub:
    path: str
    kind: str
    size: int


class StubbornHashFs:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.cancel_seen = False
        self.finished = False

    async def list(self, path: str) -> list[HashEntryStub]:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancel_seen = True
        await self.release.wait()
        self.finished = True
        return []

    async def read(self, path: str) -> bytes:
        return b""


class StubbornHashSandbox:
    def __init__(self, fs: StubbornHashFs) -> None:
        self.fs = fs


class OsReadTracker:
    def __init__(self) -> None:
        self.bytes_by_fd: dict[int, int] = {}
        self.fd_names: dict[int, str] = {}
        self.names_by_fd: dict[int, str] = {}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> OsReadTracker:
        orig_open = os.open
        orig_read = os.read
        orig_close = os.close
        tracker = self

        def tracked_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            fd = orig_open(path, flags, *args, **kwargs)
            tracker.fd_names[fd] = str(path)
            return fd

        def tracked_read(fd: int, count: int) -> bytes:
            data = orig_read(fd, count)
            name = tracker.fd_names.get(fd, "")
            tracker.names_by_fd[fd] = name
            tracker.bytes_by_fd[fd] = tracker.bytes_by_fd.get(fd, 0) + len(data)
            return data

        def tracked_close(fd: int) -> None:
            orig_close(fd)

        monkeypatch.setattr(os, "open", tracked_open)
        monkeypatch.setattr(os, "read", tracked_read)
        monkeypatch.setattr(os, "close", tracked_close)
        return self

    def total_bytes(self) -> int:
        return sum(self.bytes_by_fd.values())

    def bytes_for_name(self, name: str) -> int:
        return sum(
            amount
            for fd, amount in self.bytes_by_fd.items()
            if os.path.basename(self.names_by_fd.get(fd, "")) == name
        )


class TestGvisorHostSyncBounds192:
    def test_read_rejects_oversize_sparse_files_without_reading_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "ws"
        root.mkdir()
        sparse = root / "huge.bin"
        with sparse.open("wb") as handle:
            handle.truncate(512 * 1024**2)
        medium = root / "medium.bin"
        with medium.open("wb") as handle:
            handle.truncate(32 * 1024**2)

        store = WorkspaceFileStore(max_file_bytes=16 * 1024**2)
        tracker = OsReadTracker().install(monkeypatch)
        start = time.monotonic()
        with pytest.raises(ValueError):
            store.read(str(root), "huge.bin", max_bytes=64 * 1024)
        assert tracker.bytes_for_name("huge.bin") == 0

        with pytest.raises(ValueError):
            store.read(str(root), "medium.bin")
        assert tracker.bytes_for_name("medium.bin") == 0
        assert time.monotonic() - start < 1.0

    def test_read_loop_cap_stops_file_growing_after_fstat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "ws"
        root.mkdir()
        target = root / "race.bin"
        target.write_bytes(b"x" * (1024 * 1024))

        orig_fstat = os.fstat
        target_ino = target.stat().st_ino

        def fake_fstat(fd: int) -> Any:
            st = orig_fstat(fd)
            if st.st_ino == target_ino:
                return SimpleNamespace(st_mode=st.st_mode, st_size=100)
            return st

        store = WorkspaceFileStore(max_file_bytes=64 * 1024)
        tracker = OsReadTracker().install(monkeypatch)
        monkeypatch.setattr(os, "fstat", fake_fstat)
        with pytest.raises(ValueError):
            store.read(str(root), "race.bin")
        read_bytes = tracker.bytes_for_name("race.bin")
        assert read_bytes <= 64 * 1024 + 1, read_bytes

    def test_read_rejects_fifo_symlink_nonregular_and_traversal_without_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "ws"
        root.mkdir()
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"secret-bytes")
        os.symlink(outside, root / "link.bin")
        fifo = root / "pipe.fifo"
        os.mkfifo(fifo)
        (root / "adir").mkdir()

        orig_open = os.open

        def checked_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if os.path.basename(str(path)) == "pipe.fifo":
                assert flags & os.O_NONBLOCK, "FIFO open must be non-blocking"
            return orig_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", checked_open)
        store = WorkspaceFileStore(max_file_bytes=1024 * 1024)
        for bad in ("link.bin", "pipe.fifo", "adir", "../outside.txt", "adir/../../outside.txt"):
            with pytest.raises(ValueError):
                store.read(str(root), bad, max_bytes=1024 * 1024)
        assert outside.read_bytes() == b"secret-bytes"

    def test_sync_forged_oversize_blob_not_read_or_persisted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = SandboxAdapterFactory(tmp_path).gvisor_provider
        ws_dir = tmp_path / "host-ws"
        io_dir = tmp_path / "io"
        sync_dir = io_dir / "workspace-out"
        sync_dir.mkdir(parents=True)
        ws_dir.mkdir()

        blob = sync_dir / "giant.bin"
        with blob.open("wb") as handle:
            handle.truncate(512 * 1024**2)
        (io_dir / "synced.json").write_text(
            json.dumps({"complete": False, "files": ["giant.bin"], "seen": ["giant.bin"]}),
            encoding="utf-8",
        )
        limits = CommandLimits(
            max_file_bytes=256 * 1024,
            disk_quota_bytes=1024 * 1024,
            inode_quota=16,
        )
        tracker = OsReadTracker().install(monkeypatch)
        provider._apply_workspace_sync(str(ws_dir), str(io_dir), limits)
        assert not (ws_dir / "giant.bin").exists()
        assert tracker.bytes_for_name("giant.bin") == 0
        assert tracker.total_bytes() < 64 * 1024

    def test_sync_enforces_disk_and_inode_budget_before_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = SandboxAdapterFactory(tmp_path).gvisor_provider
        ws_dir = tmp_path / "host-ws"
        io_dir = tmp_path / "io"
        sync_dir = io_dir / "workspace-out"
        sync_dir.mkdir(parents=True)
        ws_dir.mkdir()
        (ws_dir / "existing.txt").write_bytes(b"e" * 60)

        (sync_dir / "too-big-for-remaining.txt").write_bytes(b"a" * 80)
        (sync_dir / "fits.txt").write_bytes(b"b" * 20)
        (sync_dir / "over-inode.txt").write_bytes(b"c" * 5)
        names = ["too-big-for-remaining.txt", "fits.txt", "over-inode.txt"]
        (io_dir / "synced.json").write_text(
            json.dumps({"complete": False, "files": names, "seen": names}),
            encoding="utf-8",
        )
        limits = CommandLimits(
            max_file_bytes=1024 * 1024,
            disk_quota_bytes=100,
            inode_quota=2,
        )
        tracker = OsReadTracker().install(monkeypatch)
        provider._apply_workspace_sync(str(ws_dir), str(io_dir), limits)

        assert not (ws_dir / "too-big-for-remaining.txt").exists()
        assert tracker.bytes_for_name("too-big-for-remaining.txt") == 0
        assert not (ws_dir / "over-inode.txt").exists()
        assert tracker.bytes_for_name("over-inode.txt") == 0
        assert (ws_dir / "fits.txt").read_bytes() == b"b" * 20

    def test_sync_rejects_symlink_fifo_traversal_and_manifest_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = SandboxAdapterFactory(tmp_path).gvisor_provider
        ws_dir = tmp_path / "host-ws"
        io_dir = tmp_path / "io"
        sync_dir = io_dir / "workspace-out"
        sync_dir.mkdir(parents=True)
        ws_dir.mkdir()

        outside_dir = tmp_path / "outside-dir"
        outside_dir.mkdir()
        (outside_dir / "loot.txt").write_bytes(b"do-not-touch")
        secret = tmp_path / "secret.txt"
        secret.write_bytes(b"SECRET-CONTENT")

        os.symlink(secret, sync_dir / "link.txt")
        os.symlink(outside_dir, sync_dir / "dirlink")
        os.mkfifo(sync_dir / "pipe")
        (sync_dir / "good.txt").write_bytes(b"legit-output")

        forged = {
            "complete": True,
            "files": ["../escape.txt", "link.txt", "dirlink/loot.txt", "pipe", "good.txt"],
            "seen": ["good.txt"],
        }
        (io_dir / "real-manifest.json").write_text(json.dumps(forged), encoding="utf-8")
        os.symlink(io_dir / "real-manifest.json", io_dir / "synced.json")
        (io_dir / "seeded.json").write_text(json.dumps(["../escape.txt"]), encoding="utf-8")

        orig_open = os.open

        def checked_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if os.path.basename(str(path)) == "pipe":
                assert flags & os.O_NONBLOCK, "sync FIFO open must be non-blocking"
            return orig_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", checked_open)
        limits = CommandLimits(max_file_bytes=4096, disk_quota_bytes=8192, inode_quota=16)
        provider._apply_workspace_sync(str(ws_dir), str(io_dir), limits)
        assert not (ws_dir / "good.txt").exists(), "symlink manifest must not be trusted"

        (io_dir / "synced.json").unlink()
        (io_dir / "synced.json").write_text(json.dumps(forged), encoding="utf-8")
        tracker = OsReadTracker().install(monkeypatch)
        provider._apply_workspace_sync(str(ws_dir), str(io_dir), limits)
        assert tracker.bytes_for_name("pipe") == 0
        assert (ws_dir / "good.txt").read_bytes() == b"legit-output"
        assert not (ws_dir / "escape.txt").exists()
        assert not (tmp_path / "escape.txt").exists()
        assert not (ws_dir / "link.txt").exists()
        assert not (ws_dir / "pipe").exists()
        assert not (ws_dir / "dirlink").exists()
        assert secret.read_bytes() == b"SECRET-CONTENT"
        assert (outside_dir / "loot.txt").read_bytes() == b"do-not-touch"

    def test_sync_rejects_oversized_manifest_without_full_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = SandboxAdapterFactory(tmp_path).gvisor_provider
        ws_dir = tmp_path / "host-ws"
        io_dir = tmp_path / "io"
        sync_dir = io_dir / "workspace-out"
        sync_dir.mkdir(parents=True)
        ws_dir.mkdir()
        (sync_dir / "ok.txt").write_bytes(b"ok")
        manifest = {
            "complete": False,
            "files": ["ok.txt"] * (12 * 1024 * 1024),
            "seen": ["ok.txt"],
        }
        (io_dir / "synced.json").write_text(json.dumps(manifest), encoding="utf-8")
        limits = CommandLimits(max_file_bytes=4096, disk_quota_bytes=8192, inode_quota=4)
        tracker = OsReadTracker().install(monkeypatch)
        provider._apply_workspace_sync(str(ws_dir), str(io_dir), limits)
        assert tracker.bytes_for_name("synced.json") < 16 * 1024 * 1024

    def test_io_mount_options_narrowed_and_normal_io_intact(self, tmp_path: Path) -> None:
        bundle = SandboxAdapterFactory(tmp_path)
        builder = bundle.gvisor_provider._builder
        limits = CommandLimits(walltime_seconds=5, cpu_seconds=5)
        spec = builder.oci_spec(
            cid="cidmounts",
            workspace_dir=str(tmp_path / "ws"),
            io_dir=str(tmp_path / "io"),
            command="echo ok",
            limits=limits,
            cgroups_path="/sextans-draft/cidmounts",
        )
        mounts = {m["destination"]: m for m in spec["mounts"]}
        io_mount = mounts["/io"]
        for option in ("rw", "nosuid", "nodev", "noexec"):
            assert option in io_mount["options"]
        assert "rbind" not in io_mount["options"]
        assert "bind" in io_mount["options"]

    async def test_normal_exec_stdout_stderr_and_workspace_sync_still_work(
        self, tmp_path: Path
    ) -> None:
        provider = SandboxAdapterFactory(tmp_path).gvisor_provider
        res = await provider.exec(
            "ws-sync-ok",
            "printf 'file-body' > out.txt; echo out-line; echo err-line >&2",
            CommandLimits(walltime_seconds=5, cpu_seconds=5),
        )
        assert res.exit_code == 0, res.stderr
        assert "out-line" in res.stdout
        assert "err-line" in res.stderr
        assert await provider.read_file("ws-sync-ok", "out.txt") == b"file-body"

    def test_feed_file_refuses_symlink_and_nonregular(self, tmp_path: Path) -> None:
        real = tmp_path / "real.log"
        real.write_bytes(b"real-log-data")
        link = tmp_path / "stdout"
        os.symlink(real, link)
        out = StreamAccumulator(65536).feed_file(str(link))
        assert out.text == ""
        assert out.total_bytes == 0
        assert not stat.S_ISREG(os.lstat(link).st_mode)
        normal = StreamAccumulator(65536).feed_file(str(real))
        assert normal.text == "real-log-data"

    async def test_hash_collect_timeout_uses_bounded_cancel_task(
        self, tmp_path: Path
    ) -> None:
        provider = SandboxAdapterFactory(tmp_path).micro_provider
        fs = StubbornHashFs()
        sandbox = StubbornHashSandbox(fs)
        start = time.monotonic()
        try:
            hashes = await asyncio.wait_for(
                provider._collect_file_hashes_bounded(
                    sandbox, "/tmp", CommandLimits(), budget=0.05
                ),
                timeout=3.0,
            )
            elapsed = time.monotonic() - start
            assert hashes == {}
            assert elapsed < 2.0, f"cancel waited unboundedly: {elapsed:.2f}s"
            assert fs.cancel_seen is True
        finally:
            fs.release.set()
            for _ in range(100):
                if fs.finished:
                    break
                await asyncio.sleep(0.01)
