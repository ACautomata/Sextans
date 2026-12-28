from __future__ import annotations

import hashlib
import os

SANDBOX_ENV: dict[str, str] = {
    "PATH": "/app/.venv/bin:/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp",
    "LANG": "C.UTF-8",
    "TZ": "UTC",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
}
ENV_WHITELIST = frozenset(SANDBOX_ENV)

BACKGROUND_TIMEOUT_MARKER = (
    "\n[草稿后台试跑超时，已终止全部子进程，未唤醒主会话，结果仅供探索参考]\n"
)
BACKGROUND_START_MARKER = "\n[草稿后台试跑已开始]\n"

BACKGROUND_SUPERVISOR_SCRIPT = (
    "import os, signal, subprocess, sys, time\n"
    "log_rel = sys.argv[1]\n"
    "hard = float(sys.argv[2])\n"
    "cmd = sys.argv[3]\n"
    "log_path = os.path.join(os.getcwd(), log_rel)\n"
    "os.makedirs(os.path.dirname(log_path) or os.getcwd(), exist_ok=True)\n"
    "with open(log_path, 'a', encoding='utf-8', buffering=1) as log:\n"
    f"    log.write({BACKGROUND_START_MARKER!r})\n"
    "    proc = subprocess.Popen(\n"
    "        ['/bin/sh', '-c', cmd],\n"
    "        stdin=subprocess.DEVNULL,\n"
    "        stdout=log,\n"
    "        stderr=subprocess.STDOUT,\n"
    "        start_new_session=True,\n"
    "    )\n"
    "    def forward(sig, frame):\n"
    "        try:\n"
    "            os.killpg(proc.pid, signal.SIGKILL)\n"
    "        except ProcessLookupError:\n"
    "            pass\n"
    "    signal.signal(signal.SIGTERM, forward)\n"
    "    signal.signal(signal.SIGINT, forward)\n"
    "    deadline = time.monotonic() + hard\n"
    "    while True:\n"
    "        rc = proc.poll()\n"
    "        if rc is not None:\n"
    "            log.write(f'\\n[草稿后台试跑已结束，退出码 {rc}]\\n')\n"
    "            break\n"
    "        remaining = deadline - time.monotonic()\n"
    "        if remaining <= 0:\n"
    "            try:\n"
    "                os.killpg(proc.pid, signal.SIGKILL)\n"
    "            except ProcessLookupError:\n"
    "                pass\n"
    "            try:\n"
    "                proc.wait(timeout=5)\n"
    "            except Exception:\n"
    "                pass\n"
    f"            log.write({BACKGROUND_TIMEOUT_MARKER!r})\n"
    "            break\n"
    "        time.sleep(min(0.1, max(0.01, remaining)))\n"
)


class StreamAccumulator:
    """Keeps bounded prefix bytes while hashing and counting the full stream."""

    def __init__(self, limit_bytes: int) -> None:
        if limit_bytes < 0:
            raise ValueError("stream limit must be non-negative")
        self._limit = limit_bytes
        self._buffer = bytearray()
        self._hasher = hashlib.sha256()
        self._total = 0

    def add(self, data: bytes) -> None:
        if not data:
            return
        self._total += len(data)
        self._hasher.update(data)
        remaining = self._limit - len(self._buffer)
        if remaining > 0:
            self._buffer.extend(data[:remaining])

    def feed_file(self, path: str) -> StreamAccumulator:
        if not os.path.isfile(path):
            return self
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                self.add(chunk)
        return self

    @property
    def text(self) -> str:
        return self._buffer.decode("utf-8", errors="replace")

    @property
    def sha256(self) -> str:
        return self._hasher.hexdigest()

    @property
    def truncated(self) -> bool:
        return self._total > self._limit

    @property
    def total_bytes(self) -> int:
        return self._total


class ExitState:
    """Mutable holder for the exit code observed by a stream pump task."""

    def __init__(self) -> None:
        self.code: int | None = None
