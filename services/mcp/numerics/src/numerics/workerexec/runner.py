from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import resource
import shutil
import signal
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from numerics.application.solving.model import (
    ERROR_TIMEOUT,
    EffectiveResources,
    JobSnapshot,
    RunStatus,
    SolverJobSpec,
)
from numerics.workerexec.result import SolverResultParser

ENV_WHITELIST_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "TZ",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


class OutputCapture:
    """Drains a pipe fully while bounding memory and hashing the full byte stream."""

    def __init__(self, limit_bytes: int = 65_536) -> None:
        self._limit_bytes = max(0, int(limit_bytes))
        self._buffer = bytearray()
        self._hasher = hashlib.sha256()
        self._total_bytes = 0

    async def pump(self, stream: asyncio.StreamReader) -> None:
        while True:
            chunk = await stream.read(65_536)
            if not chunk:
                break
            self._hasher.update(chunk)
            self._total_bytes += len(chunk)
            remaining = self._limit_bytes - len(self._buffer)
            if remaining > 0:
                self._buffer.extend(chunk[:remaining])

    def text(self) -> str:
        return self._buffer.decode("utf-8", errors="replace")

    def sha256(self) -> str:
        return self._hasher.hexdigest()

    def truncated(self) -> bool:
        return self._total_bytes > len(self._buffer)


class ProcessLimitPolicy:
    """Applies child rlimits inside the preexec hook of a new process session."""

    def __init__(
        self,
        cpus: float,
        memory_mb: int,
        walltime_seconds: float,
        result_max_bytes: int = 1_048_576,
        max_pids: int = 256,
    ) -> None:
        self.cpus = max(1.0, float(cpus))
        self.memory_mb = max(128, int(memory_mb))
        self.walltime_seconds = max(1.0, float(walltime_seconds))
        self.result_max_bytes = max(1024, int(result_max_bytes))
        self.max_pids = max(32, int(max_pids))

    def _apply_one(self, kind: int, soft: int) -> None:
        try:
            _current_soft, hard = resource.getrlimit(kind)
            if hard != resource.RLIM_INFINITY:
                soft = min(soft, hard)
                hard_value = hard
            else:
                hard_value = soft
            if soft <= 0:
                return
            resource.setrlimit(kind, (soft, hard_value))
        except (ValueError, OSError):
            return

    def apply(self) -> None:
        cpu_soft = max(
            2, int(math.ceil(self.walltime_seconds * self.cpus)) + 2
        )
        self._apply_one(resource.RLIMIT_CPU, cpu_soft)
        address_bytes = max(self.memory_mb * 4, 4096) * 1024 * 1024
        self._apply_one(resource.RLIMIT_AS, address_bytes)
        if sys.platform.startswith("linux"):
            self._apply_one(resource.RLIMIT_NPROC, self.max_pids)
        file_size = max(16 * 1024 * 1024, self.result_max_bytes * 4)
        self._apply_one(resource.RLIMIT_FSIZE, file_size)


class EnvironmentFingerprint:
    """Hashes scientific Python runtime versions to fingerprint locked env."""

    PACKAGES = ("numpy", "scipy", "sympy", "pandas")

    def lock_hash(self) -> str:
        parts = [f"python={sys.version.split()[0]}"]
        for name in self.PACKAGES:
            try:
                parts.append(f"{name}={version(name)}")
            except PackageNotFoundError:
                parts.append(f"{name}=missing")
        raw = "|".join(parts).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


class SubprocessJobExecutor:
    """Executes one job in a fresh session/process group with zero business secrets."""

    def __init__(
        self,
        scratch_root: str | Path = "/scratch",
        result_max_bytes: int = 1_048_576,
        max_output_bytes: int = 65_536,
        clean_scratch_per_job: bool = True,
        python_executable: str | None = None,
        base_env: Mapping[str, str] | None = None,
        image_digest: str = "",
        environment_lock_hash: str = "",
    ) -> None:
        self._scratch_root = Path(scratch_root)
        self._python_executable = python_executable or sys.executable
        self._base_env = dict(os.environ if base_env is None else base_env)
        self._clean_scratch_per_job = clean_scratch_per_job
        self._max_output_bytes = max_output_bytes
        self._parser = SolverResultParser(result_max_bytes)
        self._image_digest = image_digest
        self._environment_lock_hash = environment_lock_hash or EnvironmentFingerprint().lock_hash()

    def child_environment(self, job_dir: Path) -> dict[str, str]:
        source = self._base_env
        defaults = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "TZ": "UTC",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
        }
        env: dict[str, str] = {}
        for key in ENV_WHITELIST_KEYS:
            if key == "HOME":
                env[key] = str(job_dir)
            else:
                value = source.get(key, defaults.get(key, ""))
                env[key] = str(value)
        return env

    def _prepare_scratch(self, run_id: str) -> Path:
        if self._clean_scratch_per_job and self._scratch_root.exists():
            for entry in self._scratch_root.iterdir():
                if entry.is_symlink() or entry.is_file():
                    entry.unlink(missing_ok=True)
                elif entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
        self._scratch_root.mkdir(parents=True, exist_ok=True)
        job_dir = self._scratch_root / f"job-{Path(run_id).name}"
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        job_dir.mkdir(parents=True, exist_ok=False)
        return job_dir

    def _kill_group(self, process: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            with contextlib.suppress(ProcessLookupError):
                process.kill()

    async def execute(
        self,
        spec: SolverJobSpec,
        walltime_seconds: float | None = None,
    ) -> JobSnapshot:
        resources = spec.resources or EffectiveResources(
            cpus=1.0, memory_mb=1024, walltime_seconds=600
        )
        hard_walltime = (
            float(walltime_seconds)
            if walltime_seconds is not None
            else float(resources.walltime_seconds)
        )
        hard_walltime = max(0.05, hard_walltime)
        image_digest = self._image_digest or spec.image_digest
        environment_lock_hash = self._environment_lock_hash or spec.environment_lock_hash
        job_dir = self._prepare_scratch(spec.run_id)
        process: asyncio.subprocess.Process | None = None
        pump_tasks: list[asyncio.Task[None]] = []
        timed_out = False
        started_at = datetime.now(UTC)
        started_monotonic = time.monotonic()
        exit_code: int | None = None
        try:
            (job_dir / "solution.py").write_text(spec.code, encoding="utf-8")
            (job_dir / "params.json").write_text(
                json.dumps(spec.params, ensure_ascii=False, allow_nan=False),
                encoding="utf-8",
            )
            limits = ProcessLimitPolicy(
                resources.cpus,
                resources.memory_mb,
                hard_walltime,
                self._parser.result_max_bytes,
            )
            process = await asyncio.create_subprocess_exec(
                self._python_executable,
                "solution.py",
                cwd=str(job_dir),
                env=self.child_environment(job_dir),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                preexec_fn=limits.apply,
            )
            out_capture = OutputCapture(self._max_output_bytes)
            err_capture = OutputCapture(self._max_output_bytes)
            assert process.stdout is not None
            assert process.stderr is not None
            pump_out = asyncio.create_task(out_capture.pump(process.stdout))
            pump_err = asyncio.create_task(err_capture.pump(process.stderr))
            pump_tasks = [pump_out, pump_err]
            group = asyncio.gather(process.wait(), pump_out, pump_err)
            try:
                await asyncio.wait_for(asyncio.shield(group), timeout=hard_walltime)
            except TimeoutError:
                timed_out = True
                self._kill_group(process)
                try:
                    await asyncio.wait_for(asyncio.shield(group), timeout=5.0)
                except TimeoutError:
                    pump_out.cancel()
                    pump_err.cancel()
                    group.cancel()
                    await asyncio.gather(pump_out, pump_err, return_exceptions=True)
            exit_code = process.returncode
            if exit_code is None:
                self._kill_group(process)
                exit_code = await asyncio.wait_for(process.wait(), timeout=5.0)
            finished_at = datetime.now(UTC)
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            if timed_out:
                return JobSnapshot(
                    job_id=spec.job_id,
                    run_id=spec.run_id,
                    run_status=RunStatus.TIMEOUT,
                    exit_code=exit_code,
                    metrics=None,
                    result=None,
                    stdout=out_capture.text(),
                    stderr=err_capture.text(),
                    stdout_truncated=out_capture.truncated(),
                    stderr_truncated=err_capture.truncated(),
                    stdout_sha256=out_capture.sha256(),
                    stderr_sha256=err_capture.sha256(),
                    stdout_ref=f"numerical_run:{spec.run_id}:stdout",
                    stderr_ref=f"numerical_run:{spec.run_id}:stderr",
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=duration_ms,
                    error_kind=ERROR_TIMEOUT,
                    error_message="正式计算超过硬墙钟时间上限，已被强制终止",
                    image_digest=image_digest,
                    environment_lock_hash=environment_lock_hash,
                )
            if exit_code != 0:
                return JobSnapshot(
                    job_id=spec.job_id,
                    run_id=spec.run_id,
                    run_status=RunStatus.FAILED,
                    exit_code=exit_code,
                    metrics=None,
                    result=None,
                    stdout=out_capture.text(),
                    stderr=err_capture.text(),
                    stdout_truncated=out_capture.truncated(),
                    stderr_truncated=err_capture.truncated(),
                    stdout_sha256=out_capture.sha256(),
                    stderr_sha256=err_capture.sha256(),
                    stdout_ref=f"numerical_run:{spec.run_id}:stdout",
                    stderr_ref=f"numerical_run:{spec.run_id}:stderr",
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=duration_ms,
                    error_kind="non_zero_exit",
                    error_message=f"正式脚本以非零退出码 {exit_code} 结束",
                    image_digest=image_digest,
                    environment_lock_hash=environment_lock_hash,
                )
            inspection = self._parser.parse_file(job_dir / "result.json")
            return JobSnapshot(
                job_id=spec.job_id,
                run_id=spec.run_id,
                run_status=RunStatus.SUCCEEDED if inspection.ok else RunStatus.FAILED,
                exit_code=exit_code,
                result=inspection.result if inspection.ok else None,
                metrics=inspection.metrics,
                result_sha256=inspection.result_sha256,
                result_truncated=inspection.result_truncated,
                stdout=out_capture.text(),
                stderr=err_capture.text(),
                stdout_truncated=out_capture.truncated(),
                stderr_truncated=err_capture.truncated(),
                stdout_sha256=out_capture.sha256(),
                stderr_sha256=err_capture.sha256(),
                stdout_ref=f"numerical_run:{spec.run_id}:stdout",
                stderr_ref=f"numerical_run:{spec.run_id}:stderr",
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
                error_kind=inspection.error_kind,
                error_message=inspection.error_message,
                image_digest=image_digest,
                environment_lock_hash=environment_lock_hash,
            )
        except Exception as exc:
            finished_at = datetime.now(UTC)
            if process is not None and process.returncode is None:
                self._kill_group(process)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=5.0)
            return JobSnapshot(
                job_id=spec.job_id,
                run_id=spec.run_id,
                run_status=RunStatus.FAILED,
                exit_code=process.returncode if process is not None else None,
                stdout="",
                stderr="",
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=max(0, int((time.monotonic() - started_monotonic) * 1000)),
                error_kind="interrupted",
                error_message=f"作业执行器异常中断：{type(exc).__name__}",
                image_digest=image_digest,
                environment_lock_hash=environment_lock_hash,
            )
        finally:
            for task in pump_tasks:
                if not task.done():
                    task.cancel()
            if pump_tasks:
                await asyncio.gather(*pump_tasks, return_exceptions=True)
            if process is not None and process.returncode is None:
                self._kill_group(process)
            shutil.rmtree(job_dir, ignore_errors=True)
