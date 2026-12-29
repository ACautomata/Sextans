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

# Shared in-guest supervisor runtime. PR_SET_CHILD_SUBREAPER (36) makes orphaned
# descendants (including double-forked setsid escapees on Linux) reparent to this
# supervisor, so /proc descendant walks plus killpg reach every child process.
_SUPERVISOR_RUNTIME = (
    "import ctypes, os, signal, subprocess, sys, time\n"
    "flags = {'stop': False}\n"
    "def _sig_handler(signum, frame):\n"
    "    flags['stop'] = True\n"
    "signal.signal(signal.SIGTERM, _sig_handler)\n"
    "signal.signal(signal.SIGINT, _sig_handler)\n"
    "try:\n"
    "    libc = ctypes.CDLL(None)\n"
    "    prctl = getattr(libc, 'prctl', None)\n"
    "    if prctl is not None:\n"
    "        prctl(36, 1, 0, 0, 0)\n"
    "except Exception:\n"
    "    pass\n"
    "def _table():\n"
    "    children = {}\n"
    "    try:\n"
    "        entries = os.listdir('/proc')\n"
    "    except OSError:\n"
    "        return children\n"
    "    for entry in entries:\n"
    "        if not entry.isdigit():\n"
    "            continue\n"
    "        try:\n"
    "            with open('/proc/' + entry + '/stat', 'rb') as fh:\n"
    "                data = fh.read().decode('utf-8', 'ignore')\n"
    "            idx = data.rfind(')')\n"
    "            if idx < 0:\n"
    "                continue\n"
    "            parts = data[idx + 2:].split()\n"
    "            ppid = int(parts[1])\n"
    "            children.setdefault(ppid, []).append(int(entry))\n"
    "        except Exception:\n"
    "            continue\n"
    "    return children\n"
    "def _descendants(root, table):\n"
    "    seen = {root}\n"
    "    stack = list(table.get(root, ()))\n"
    "    found = []\n"
    "    while stack:\n"
    "        pid = stack.pop()\n"
    "        if pid in seen:\n"
    "            continue\n"
    "        seen.add(pid)\n"
    "        found.append(pid)\n"
    "        stack.extend(table.get(pid, ()))\n"
    "    return found\n"
    "def _reap():\n"
    "    while True:\n"
    "        try:\n"
    "            pid, _st = os.waitpid(-1, os.WNOHANG)\n"
    "        except Exception:\n"
    "            return\n"
    "        if pid <= 0:\n"
    "            return\n"
    "def _kill_tree(root_pid):\n"
    "    quiet_rounds = 0\n"
    "    for _ in range(30):\n"
    "        try:\n"
    "            os.killpg(root_pid, signal.SIGKILL)\n"
    "        except Exception:\n"
    "            pass\n"
    "        desc = _descendants(os.getpid(), _table())\n"
    "        for pid in reversed(desc):\n"
    "            try:\n"
    "                os.kill(pid, signal.SIGKILL)\n"
    "            except Exception:\n"
    "                pass\n"
    "        _reap()\n"
    "        if desc:\n"
    "            quiet_rounds = 0\n"
    "        else:\n"
    "            quiet_rounds += 1\n"
    "            if quiet_rounds >= 2:\n"
    "                return\n"
    "        time.sleep(0.01)\n"
)

_FOREGROUND_SUPERVISOR_BODY = (
    "hard = max(1.0, float(sys.argv[1]))\n"
    "cmd = sys.argv[2]\n"
    "proc = subprocess.Popen(\n"
    "    ['/bin/sh', '-c', cmd],\n"
    "    stdin=subprocess.DEVNULL,\n"
    "    start_new_session=True,\n"
    ")\n"
    "deadline = time.monotonic() + hard + 2.0\n"
    "rc = 1\n"
    "while True:\n"
    "    polled = proc.poll()\n"
    "    if polled is not None:\n"
    "        rc = polled\n"
    "        _kill_tree(proc.pid)\n"
    "        break\n"
    "    if flags['stop'] or time.monotonic() >= deadline:\n"
    "        _kill_tree(proc.pid)\n"
    "        os._exit(137)\n"
    "    time.sleep(0.02)\n"
    "if rc < 0 and 1 <= -rc <= 31:\n"
    "    signal.signal(-rc, signal.SIG_DFL)\n"
    "    os.kill(os.getpid(), -rc)\n"
    "sys.exit(min(255, max(0, rc)))\n"
)

_BACKGROUND_SUPERVISOR_BODY = (
    "log_rel = sys.argv[1]\n"
    "hard = max(0.5, float(sys.argv[2]))\n"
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
    "    deadline = time.monotonic() + hard\n"
    "    while True:\n"
    "        rc = proc.poll()\n"
    "        if rc is not None:\n"
    "            _kill_tree(proc.pid)\n"
    "            log.write('\\n[草稿后台试跑已结束，退出码 ' + str(rc) + ']\\n')\n"
    "            break\n"
    "        if flags['stop'] or time.monotonic() >= deadline:\n"
    "            _kill_tree(proc.pid)\n"
    f"            log.write({BACKGROUND_TIMEOUT_MARKER!r})\n"
    "            break\n"
    "        time.sleep(min(0.05, max(0.01, deadline - time.monotonic())))\n"
    "    log.flush()\n"
)

FOREGROUND_SUPERVISOR_SCRIPT = _SUPERVISOR_RUNTIME + _FOREGROUND_SUPERVISOR_BODY
BACKGROUND_SUPERVISOR_SCRIPT = _SUPERVISOR_RUNTIME + _BACKGROUND_SUPERVISOR_BODY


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
