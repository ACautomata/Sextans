from __future__ import annotations

import hashlib
import os
import stat
from contextlib import suppress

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

# Runs inside the guest on a tmpfs /workspace (kernel size + nr_inodes limits).
# Restores seed files from read-only /seed within quotas, mirrors workspace files
# continuously into /io/workspace-out (survives abrupt SIGKILL of the container),
# and writes seeded/synced manifests for host-side quota-safe reconciliation.
# argv: seed_dir ws_dir io_dir work_rel max_file disk_bytes inode_quota bg_flag
#       log_guest_path hard log_ws_rel command
_WORKSPACE_WRAPPER_BODY = (
    "import json, os, shutil, stat, subprocess, sys, time\n"
    "seed_dir = sys.argv[1]\n"
    "ws_dir = sys.argv[2]\n"
    "io_dir = sys.argv[3]\n"
    "work_rel = sys.argv[4]\n"
    "max_file = int(sys.argv[5])\n"
    "disk_bytes = int(sys.argv[6])\n"
    "inode_quota = int(sys.argv[7])\n"
    "background = sys.argv[8] == '1'\n"
    "log_guest_path = sys.argv[9]\n"
    "hard = float(sys.argv[10])\n"
    "log_ws_rel = sys.argv[11]\n"
    "command = sys.argv[12]\n"
    "sync_dir = os.path.join(io_dir, 'workspace-out')\n"
    "base_rel = '' if work_rel in ('', '.') else work_rel\n"
    "work_dir = ws_dir if not base_rel else os.path.normpath(os.path.join(ws_dir, base_rel))\n"
    "known = {}\n"
    "def excluded(rel):\n"
    "    return bool(log_ws_rel) and rel == log_ws_rel\n"
    "def write_json(path, payload):\n"
    "    tmp = path + '.tmp'\n"
    "    with open(tmp, 'w', encoding='utf-8') as fh:\n"
    "        json.dump(payload, fh)\n"
    "    os.replace(tmp, path)\n"
    "def copy_file(src, dst):\n"
    "    parent = os.path.dirname(dst)\n"
    "    os.makedirs(parent, exist_ok=True)\n"
    "    with open(src, 'rb') as rf, open(dst, 'wb') as wf:\n"
    "        shutil.copyfileobj(rf, wf, 65536)\n"
    "    os.chmod(dst, 0o666)\n"
    "    os.chmod(parent, 0o777)\n"
    "def candidates_in(root):\n"
    "    items = []\n"
    "    if not os.path.isdir(root):\n"
    "        return items\n"
    "    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):\n"
    "        dirnames[:] = sorted(\n"
    "            d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))\n"
    "        )\n"
    "        for name in sorted(filenames):\n"
    "            full = os.path.join(dirpath, name)\n"
    "            rel = os.path.relpath(full, root).replace(os.sep, '/')\n"
    "            try:\n"
    "                st = os.lstat(full)\n"
    "            except OSError:\n"
    "                continue\n"
    "            if not stat.S_ISREG(st.st_mode):\n"
    "                continue\n"
    "            items.append((rel, full, st.st_size, st.st_mtime_ns))\n"
    "    items.sort(key=lambda item: item[0])\n"
    "    return items\n"
    "os.makedirs(work_dir, exist_ok=True)\n"
    "os.chmod(ws_dir, 0o777)\n"
    "os.chmod(work_dir, 0o777)\n"
    "seeded = []\n"
    "total = 0\n"
    "for rel, full, size, _mt in candidates_in(seed_dir):\n"
    "    if excluded(rel):\n"
    "        continue\n"
    "    if len(seeded) >= inode_quota or size > max_file or total + size > disk_bytes:\n"
    "        continue\n"
    "    try:\n"
    "        copy_file(full, os.path.join(ws_dir, rel))\n"
    "    except OSError:\n"
    "        continue\n"
    "    seeded.append(rel)\n"
    "    total += size\n"
    "write_json(os.path.join(io_dir, 'seeded.json'), seeded)\n"
    "def sync_once(complete):\n"
    "    wanted = []\n"
    "    seen = []\n"
    "    total = 0\n"
    "    for rel, full, size, mt in candidates_in(ws_dir):\n"
    "        if excluded(rel):\n"
    "            continue\n"
    "        seen.append(rel)\n"
    "        if len(wanted) >= inode_quota or size > max_file or total + size > disk_bytes:\n"
    "            continue\n"
    "        dst = os.path.join(sync_dir, rel)\n"
    "        try:\n"
    "            if known.get(rel) != (size, mt) or not os.path.isfile(dst):\n"
    "                copy_file(full, dst)\n"
    "        except OSError:\n"
    "            continue\n"
    "        known[rel] = (size, mt)\n"
    "        wanted.append(rel)\n"
    "        total += size\n"
    "    if complete and os.path.isdir(sync_dir):\n"
    "        keep = set(wanted)\n"
    "        for dirpath, _dirnames, filenames in os.walk(sync_dir, topdown=False):\n"
    "            for name in filenames:\n"
    "                full = os.path.join(dirpath, name)\n"
    "                rel = os.path.relpath(full, sync_dir).replace(os.sep, '/')\n"
    "                if rel not in keep:\n"
    "                    try:\n"
    "                        os.unlink(full)\n"
    "                    except OSError:\n"
    "                        pass\n"
    "    write_json(\n"
    "        os.path.join(io_dir, 'synced.json'),\n"
    "        {'complete': bool(complete), 'files': wanted, 'seen': seen},\n"
    "    )\n"
    f"bg_script = {BACKGROUND_SUPERVISOR_SCRIPT!r}\n"
    "if background:\n"
    "    child_argv = [\n"
    "        sys.executable, '-c', bg_script, log_guest_path, str(hard), command\n"
    "    ]\n"
    "else:\n"
    "    child_argv = ['/bin/sh', '-c', command]\n"
    "proc = subprocess.Popen(child_argv, cwd=work_dir, stdin=subprocess.DEVNULL)\n"
    "rc = 1\n"
    "while True:\n"
    "    rc = proc.poll()\n"
    "    if rc is not None:\n"
    "        sync_once(True)\n"
    "        break\n"
    "    sync_once(False)\n"
    "    time.sleep(0.15)\n"
    "if rc < 0:\n"
    "    sys.exit(min(255, 128 + (-rc)))\n"
    "sys.exit(min(255, max(0, rc)))\n"
)

GUEST_WORKSPACE_WRAPPER_SCRIPT = _WORKSPACE_WRAPPER_BODY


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

    def feed_file(self, path: str, max_read_bytes: int = 64 * 1024 * 1024) -> StreamAccumulator:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return self
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return self
            budget = max(0, min(max_read_bytes, st.st_size))
            while budget > 0:
                chunk = os.read(fd, min(65536, budget))
                if not chunk:
                    break
                self.add(chunk)
                budget -= len(chunk)
        finally:
            with suppress(OSError):
                os.close(fd)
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
