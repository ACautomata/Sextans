from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest
from numerics.application.solving.model import (
    EffectiveResources,
    RunStatus,
    SolverJobSpec,
)
from numerics.workerexec.result import SolverResultParser
from numerics.workerexec.runner import SubprocessJobExecutor


class SpecFactory:
    def make(
        self,
        run_id: str,
        code: str,
        params: dict | None = None,
        walltime_seconds: int = 30,
    ) -> SolverJobSpec:
        return SolverJobSpec(
            job_id=run_id,
            run_id=run_id,
            code=code,
            params=params or {},
            resources=EffectiveResources(
                cpus=1.0, memory_mb=2048, walltime_seconds=walltime_seconds
            ),
            image_digest="sha256:test-image",
            environment_lock_hash="f" * 64,
        )


spec_factory = SpecFactory()


class TestSolverResultParser:
    def write_result(self, directory: Path, content: bytes | str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "result.json"
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    def test_valid_result_with_finite_metrics(self, tmp_path: Path) -> None:
        parser = SolverResultParser()
        self.write_result(
            tmp_path, json.dumps({"metrics": {"energy": -1.25}, "note": "收敛"})
        )
        inspection = parser.parse_file(tmp_path / "result.json")
        assert inspection.ok is True
        assert inspection.metrics == {"energy": -1.25}
        assert inspection.error_kind is None
        assert len(inspection.result_sha256) == 64

    @pytest.mark.parametrize(
        ("payload", "expected_kind"),
        [
            ({"metrics": {"energy": float("nan")}}, "non_finite_value"),
            ({"metrics": {"energy": float("inf")}}, "non_finite_value"),
            ({"metrics": {"energy": 1.0}, "extra": float("-inf")}, "non_finite_value"),
            ({"metrics": {"energy": "1.2"}}, "invalid_result"),
            ({"metrics": {"energy": True}}, "invalid_result"),
            ({"metrics": "not-dict"}, "invalid_result"),
            ({"metrics": None}, "invalid_result"),
            ({"other": 1}, "invalid_result"),
            ([1, 2], "invalid_result"),
            ("not-json{", "invalid_result"),
        ],
    )
    def test_invalid_results_map_to_exact_error_kind(
        self, tmp_path: Path, payload, expected_kind: str
    ) -> None:
        parser = SolverResultParser()
        path = self.write_result(tmp_path, json.dumps(payload))
        inspection = parser.parse_file(path)
        assert inspection.ok is False
        assert inspection.error_kind == expected_kind
        assert inspection.metrics is None

    def test_nan_literal_in_json_maps_to_non_finite(self, tmp_path: Path) -> None:
        parser = SolverResultParser()
        path = self.write_result(tmp_path, '{"metrics": {"x": NaN}}')
        inspection = parser.parse_file(path)
        assert inspection.error_kind == "non_finite_value"

    def test_missing_and_oversize_and_empty_metrics(self, tmp_path: Path) -> None:
        parser = SolverResultParser(result_max_bytes=128)
        missing = parser.parse_file(tmp_path / "result.json")
        assert missing.error_kind == "missing_result"

        self.write_result(tmp_path, '{"metrics": {"pad": "' + "x" * 500 + '"}}')
        oversize = parser.parse_file(tmp_path / "result.json")
        assert oversize.ok is False
        assert oversize.error_kind == "invalid_result"

        small_dir = tmp_path / "small"
        self.write_result(small_dir, '{"metrics": {}}')
        ok = parser.parse_file(small_dir / "result.json")
        assert ok.ok is True
        assert ok.metrics == {}


class TestSubprocessJobExecutor:
    def make_executor(
        self, tmp_path: Path, base_env: dict[str, str] | None = None
    ) -> SubprocessJobExecutor:
        return SubprocessJobExecutor(
            scratch_root=tmp_path / "scratch",
            python_executable=sys.executable,
            base_env=base_env,
            clean_scratch_per_job=True,
        )

    async def test_real_scipy_equation_solve_reads_params_and_succeeds(
        self, tmp_path: Path
    ) -> None:
        executor = self.make_executor(tmp_path)
        code = (
            "import json\n"
            "import numpy as np\n"
            "from scipy.optimize import fsolve\n"
            "with open('params.json', encoding='utf-8') as fh:\n"
            "    p = json.load(fh)\n"
            "target = float(p['target'])\n"
            "root = float(fsolve(lambda x: x**2 - target, 1.0)[0])\n"
            "with open('result.json', 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'metrics': {'root': root, 'square': root * root}}, fh)\n"
            "print('solved square root')\n"
        )
        spec = spec_factory.make("run-scipy-1", code, {"target": 9.0})
        snapshot = await executor.execute(spec)
        assert snapshot.run_status == RunStatus.SUCCEEDED
        assert snapshot.exit_code == 0
        assert snapshot.metrics is not None
        assert snapshot.metrics["root"] == pytest.approx(3.0, abs=1e-9)
        assert snapshot.metrics["square"] == pytest.approx(9.0, abs=1e-8)
        assert "solved square root" in snapshot.stdout
        assert snapshot.image_digest == "sha256:test-image"
        assert snapshot.duration_ms is not None and snapshot.duration_ms >= 0
        assert not (tmp_path / "scratch" / "run-run-scipy-1").exists()

    async def test_child_env_whitelist_strips_worker_token_and_secrets(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("SOLVER_WORKER_TOKEN", "top-secret-worker-token")
        monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db:5432/sextans")
        monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
        monkeypatch.setenv("INTERNAL_JWT_SECRET", "super-secret-jwt")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "cloud-secret")
        executor = self.make_executor(tmp_path)
        code = (
            "import json, os\n"
            "keys = sorted(os.environ.keys())\n"
            "with open('result.json', 'w') as fh:\n"
            "    json.dump({'metrics': {'key_count': len(keys)}, 'env_keys': keys,\n"
            "               'env_dump': {k: os.environ[k] for k in keys}}, fh)\n"
        )
        snapshot = await executor.execute(spec_factory.make("run-env-1", code))
        assert snapshot.run_status == RunStatus.SUCCEEDED
        assert snapshot.result is not None
        keys = set(snapshot.result["env_keys"])
        allowed = {
            "PATH",
            "HOME",
            "LANG",
            "TZ",
            "OMP_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
        }
        # macOS dyld injects __CF_USER_TEXT_ENCODING post-exec; parent passes whitelist only.
        assert keys - {"__CF_USER_TEXT_ENCODING"} <= allowed
        assert "SOLVER_WORKER_TOKEN" not in keys
        dump_text = json.dumps(snapshot.result)
        assert "top-secret-worker-token" not in dump_text
        assert "super-secret-jwt" not in dump_text
        assert "cloud-secret" not in dump_text

    async def test_walltime_timeout_kills_process_group_and_orphans(
        self, tmp_path: Path
    ) -> None:
        executor = self.make_executor(tmp_path)
        marker = tmp_path / "orphan-survived.txt"
        code = (
            "import subprocess, sys, time, os\n"
            "child = subprocess.Popen([sys.executable, '-c',\n"
            "    \"import time; time.sleep(0.6); "
            "open(" + repr(str(marker)) + ", 'w').write('alive')\"])\n"
            "print('parent pid', os.getpid(), flush=True)\n"
            "time.sleep(60)\n"
        )
        spec = spec_factory.make("run-timeout-1", code, walltime_seconds=1)
        snapshot = await executor.execute(spec, walltime_seconds=0.5)
        assert snapshot.run_status == RunStatus.TIMEOUT
        assert snapshot.error_kind == "timeout"
        assert snapshot.metrics is None
        assert "parent pid" in snapshot.stdout
        assert snapshot.duration_ms < 5000
        # If the grandchild survived the process-group SIGKILL it would write this file.
        await asyncio.sleep(1.0)
        assert not marker.exists(), "orphan grandchild survived walltime process-group kill"

    async def test_busy_spin_hits_walltime_not_rlimit_cpu_misclassification(
        self, tmp_path: Path
    ) -> None:
        executor = self.make_executor(tmp_path)
        snapshot = await executor.execute(
            spec_factory.make("run-spin-1", "while True:\n    pass\n", walltime_seconds=1),
            walltime_seconds=0.5,
        )
        assert snapshot.run_status == RunStatus.TIMEOUT
        assert snapshot.error_kind == "timeout"

    async def test_non_zero_exit_overrides_result_file(self, tmp_path: Path) -> None:
        executor = self.make_executor(tmp_path)
        code = (
            "import json, sys\n"
            "json.dump({'metrics': {'x': 1.0}}, open('result.json', 'w'))\n"
            "sys.exit(7)\n"
        )
        snapshot = await executor.execute(spec_factory.make("run-nonzero-1", code))
        assert snapshot.run_status == RunStatus.FAILED
        assert snapshot.error_kind == "non_zero_exit"
        assert snapshot.exit_code == 7
        assert snapshot.metrics is None

    async def test_missing_nan_and_invalid_result_via_real_subprocess(
        self, tmp_path: Path
    ) -> None:
        executor = self.make_executor(tmp_path)
        missing = await executor.execute(
            spec_factory.make("run-missing-1", "print('no result written')\n")
        )
        assert missing.run_status == RunStatus.FAILED
        assert missing.error_kind == "missing_result"

        nan_run = await executor.execute(
            spec_factory.make(
                "run-nan-1",
                "import json\n"
                "json.dump({'metrics': {'x': float('nan')}}, open('result.json', 'w'))\n",
            )
        )
        assert nan_run.run_status == RunStatus.FAILED
        assert nan_run.error_kind == "non_finite_value"

    async def test_stdout_stderr_bounded_but_sha256_of_full_stream_and_drained(
        self, tmp_path: Path
    ) -> None:
        executor = SubprocessJobExecutor(
            scratch_root=tmp_path / "scratch",
            python_executable=sys.executable,
            max_output_bytes=4096,
            clean_scratch_per_job=True,
        )
        code = (
            "import sys\n"
            "sys.stdout.write('A' * 200000)\n"
            "sys.stdout.flush()\n"
            "sys.stderr.write('B' * 150000)\n"
            "sys.stderr.flush()\n"
            "open('result.json', 'w').write('{\"metrics\": {\"done\": 1}}')\n"
        )
        snapshot = await executor.execute(spec_factory.make("run-out-1", code))
        assert snapshot.run_status == RunStatus.SUCCEEDED
        assert snapshot.metrics == {"done": 1}
        assert snapshot.stdout_truncated is True
        assert snapshot.stderr_truncated is True
        assert len(snapshot.stdout.encode("utf-8")) <= 4096
        assert len(snapshot.stderr.encode("utf-8")) <= 4096
        assert snapshot.stdout_sha256 == hashlib.sha256(b"A" * 200000).hexdigest()
        assert snapshot.stderr_sha256 == hashlib.sha256(b"B" * 150000).hexdigest()

    async def test_scratch_cleaned_between_jobs(self, tmp_path: Path) -> None:
        executor = self.make_executor(tmp_path)
        first = await executor.execute(
            spec_factory.make(
                "run-clean-1",
                "open('leftover.txt', 'w').write('stale')\n"
                "open('result.json', 'w').write('{\"metrics\": {\"n\": 1}}')\n",
            )
        )
        assert first.run_status == RunStatus.SUCCEEDED
        second = await executor.execute(
            spec_factory.make(
                "run-clean-2",
                "import os\n"
                "assert 'leftover.txt' not in os.listdir('.')\n"
                "open('result.json', 'w').write('{\"metrics\": {\"n\": 2}}')\n",
            )
        )
        assert second.run_status == RunStatus.SUCCEEDED
        assert second.metrics == {"n": 2}
        scratch_entries = list((tmp_path / "scratch").iterdir())
        assert scratch_entries == []
