"""Agent processes this worker started, kept in a small JSON state file, so a worker that was
killed hard (kill -9, crash) can end its orphaned agents the next time it starts.

Every agent runs in its own process group (start_new_session), so its pgid is its pid.
One row per running task: {task_id: {pgid, task_id, started_at, leader_start, workdir, repo, persistent}}.
The row is written when the agent process starts and removed once it has exited. Writes are atomic
(temp file in the same dir + fsync + rename), so a crash never leaves a half-written file.

On start, before registering, the worker calls reap_leftovers(): for each recorded group that still
exists, SIGTERM the group, SIGKILL it if it is still there after the grace period, check it is gone,
and delete the task's work dir. Only pgids from the file are touched, never the worker's own group,
and never a pgid whose leader is a different process now (the recorded start time no longer matches).
Nothing in here raises out: a group that cannot be ended is logged and the worker starts anyway.
"""
import asyncio
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from common import config
from worker.cleanup import remove_dir

Log = Callable[[str], None]


def proc_start(pid: int) -> Optional[str]:
    """Start time of a process as ps prints it (Linux and macOS), None if there is no such process."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    s = out.stdout.strip()
    return s if out.returncode == 0 and s else None


def group_alive(pgid: int) -> bool:
    """True while any process of the group exists (EPERM means it exists but is not ours)."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def work_paths():
    """The launcher and worker must lock the same path, including mount fallback."""
    root = Path(config.get("AGENT_RUNTIME_WORK_ROOT")).expanduser()
    default_root = Path(config.DEFAULTS["AGENT_RUNTIME_WORK_ROOT"])
    warning = None
    if root != default_root:
        try:
            # Never create a missing mount point on the system disk.
            with tempfile.TemporaryFile(dir=root):
                pass
        except OSError:
            root = default_root
            warning = "工作目录回落到系统盘"
    return root, Path(config.get("AGENT_RUNTIME_STATE_DIR") or root / ".state"), warning


def state_file(state_dir: Path, worker_name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", worker_name) or "worker"
    return state_dir / f"agents-{safe}.json"


class ProcState:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._writing = threading.Lock()   # orders start and end in threads of their own

    def claim(self) -> None:
        """Keep exclusive ownership until process exit. Another worker's agents are not orphans."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise RuntimeError("worker state already in use; refusing startup cleanup") from None
        self._lock = lock

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except ValueError:  # unreadable: treat as empty (rename makes this very unlikely)
            return {}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A fresh temp file per write: two threads writing at once must not share (and rename away
        # from under) each other's temp file.
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def add(self, task_id: str, pgid: int, workdir: str, repo: Optional[str] = None,
            persistent: bool = False) -> None:
        row = {"pgid": int(pgid), "task_id": task_id,
               "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "leader_start": proc_start(pgid), "workdir": str(workdir), "repo": repo,
               "persistent": bool(persistent)}
        with self._writing:
            data = self.load()
            data[task_id] = row
            self._write(data)

    def remove(self, task_id: str) -> None:
        with self._writing:
            data = self.load()
            if data.pop(task_id, None) is not None:
                self._write(data)

    def clear(self) -> None:
        with self._writing:
            self._write({})


async def _wait_gone(pgids: list[int], timeout: float) -> list[int]:
    end = time.monotonic() + timeout
    left = [p for p in pgids if group_alive(p)]
    while left and time.monotonic() < end:
        await asyncio.sleep(0.1)
        left = [p for p in left if group_alive(p)]
    return left


def _signal(pgid: int, sig: int, tag: str, log: Log) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return True  # gone in between: that is what we want
    except Exception as e:
        log(f"leftover agent {tag}: cannot send {signal.Signals(sig).name} ({e!r}); starting anyway")
        return False


async def _remove_workdir(e: dict, work_root: Path, tag: str, log: Log) -> None:
    """Delete a plain task's dir (git worktree first if it was one). Session dirs are kept for the next step."""
    if e.get("persistent") or not e.get("workdir"):
        return
    wd = Path(e["workdir"])
    try:
        if await asyncio.to_thread(lambda: wd.resolve().parent != Path(work_root).resolve()):
            log(f"leftover agent {tag}: work dir {wd} not directly under {work_root}, left alone")
            return
    except Exception:
        return
    if not await asyncio.to_thread(wd.exists):
        return
    if await asyncio.to_thread(remove_dir, work_root, wd):
        log(f"leftover agent {tag}: work dir {wd.name} removed")



async def reap_leftovers(state: ProcState, work_root: Path, log: Log, grace: float = 5.0,
                         own_pgid: Optional[int] = None) -> dict:
    """End the agent process groups a previous run of this worker left behind. Returns {task_id: outcome}."""
    own = os.getpgrp() if own_pgid is None else own_pgid
    entries = await asyncio.to_thread(state.load)
    outcome: dict[str, str] = {}
    termed: dict[int, str] = {}
    if entries:
        log(f"startup cleanup: {len(entries)} agent(s) recorded by the previous run")
    for tid, e in entries.items():
        try:
            pgid = int(e.get("pgid"))
        except (TypeError, ValueError):
            log(f"leftover agent task {tid}: bad pgid {e.get('pgid')!r}, skipped")
            outcome[tid] = "skipped"
            continue
        tag = f"pgid {pgid} task {tid}"
        if pgid <= 1 or pgid == own:
            log(f"leftover agent {tag}: is this worker's own group (or invalid), not touched")
            outcome[tid] = "skipped"
            continue
        if not group_alive(pgid):
            log(f"leftover agent {tag}: already gone")
            outcome[tid] = "gone"
            continue
        now_start, rec_start = await asyncio.to_thread(proc_start, pgid), e.get("leader_start")
        if now_start and rec_start and now_start != rec_start:
            log(f"leftover agent {tag}: pgid now belongs to another process (started {now_start}), not touched")
            outcome[tid] = "skipped"
            continue
        if _signal(pgid, signal.SIGTERM, tag, log):
            log(f"leftover agent {tag}: SIGTERM sent to the group")
            termed[pgid] = tid
        else:
            outcome[tid] = "failed"
    left = await _wait_gone(list(termed), grace)
    for pgid, tid in termed.items():
        if pgid not in left:
            log(f"leftover agent pgid {pgid} task {tid}: ended by SIGTERM")
            outcome[tid] = "terminated"
    for pgid in left:
        tid = termed[pgid]
        tag = f"pgid {pgid} task {tid}"
        if _signal(pgid, signal.SIGKILL, tag, log):
            log(f"leftover agent {tag}: still there after {grace:.0f}s, SIGKILL sent")
        still = await _wait_gone([pgid], 2.0)
        if still:
            log(f"leftover agent {tag}: could not be ended, still running; starting anyway")
            outcome[tid] = "failed"
        else:
            log(f"leftover agent {tag}: ended by SIGKILL")
            outcome[tid] = "killed"
    for tid, e in entries.items():
        if outcome.get(tid) in ("gone", "terminated", "killed"):
            await _remove_workdir(e, work_root, f"pgid {e.get('pgid')} task {tid}", log)
    try:
        await asyncio.to_thread(state.clear)
    except Exception as ex:
        log(f"startup cleanup: cannot clear {state.path} ({ex!r})")
    if entries:
        log(f"startup cleanup done: {outcome}")
    return outcome
