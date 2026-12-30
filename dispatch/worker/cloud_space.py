"""an earlier change, worker side.

After a task's result has been accepted by the server, what the task leaves behind is uploaded in a low-priority
background: deliverables (outputs/), attachments (attachments/), unpushed commits and uncommitted changes (the
existing salvage bundle), other files and the agent session records a continuation needs. Files of 64 MiB or
more are uploaded one by one (multipart above 32 MiB, resumable part by part); smaller files are packed into
compressed zip archives first. Credential-like files follow the existing cleanup rules and are never uploaded.

Ordinary release waits for the server to verify every uploaded object (size and multipart ETag) and mark it
ready. When local space is sufficient a finished task stays for 24 hours (a continuation is faster); below the
configured free-space threshold larger directories go first. Under pressure an independent check of the
remote commits, worktree and delivery hashes can also release a stalled archive (cloud_cleanup). Running tasks and
session directories in use are never touched.

Before a continuation, retry or a task on another machine starts, missing files are fetched back and verified
(a file still present with the same SHA-256 is not downloaded again). A server-authorized ordinary continuation
can start in an independent directory if recovery fails. Strict restore contracts still fail closed.

Upload concurrency and rate are configurable (AGENT_RUNTIME_CLOUD_CONCURRENCY, default 2;
AGENT_RUNTIME_CLOUD_RATE_MBPS, default adaptive up to 20 MiB/s) and run in their own thread pool, never on the lease/heartbeat path.
When the space is full or the network is down the files stay locally and the existing cleanup rules apply; the
upload goes on once it recovers. Logs carry codes, counts and sizes only: never a signed URL, a key or file
content.
"""
from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import socket
import stat
import sys
import threading
import time
import tempfile
import uuid
import zipfile
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx

from common import cloud_git, config, exec_model_report, session_usage, signed_logs  # noqa: F401
from adapters.base import own_secrets, scan_patterns, secret_scope
from worker import clean_policy, cleanup, cleanup_audit, cloud_legacy, evict, machine_type, managed_checkout, pace, prep, salvage, threads
from worker.clean_policy import PRIVATE, REAL, SECRET, Keep, opened

BIG = 64 << 20              # files at least this large are uploaded on their own
PACK_LIMIT = 64 << 20       # one packed zip stays below this
CHUNK = 1 << 20
PART_DEFAULT = 32 << 20
FEATURE = "cloud_space_v1"
UPLOAD_FEATURE = "cloud_upload_v1"
START_RATE = 256_000
MAX_RATE = 20 << 20
BASE_WINDOW = 600
PAUSE = 60
TARGET = 0.100
SALVAGE_NAME = "rescue.bundle"
SKIP_TOP = {"repo", "outputs", "attachments", "salvage", ".ar-meta", ".ar-withheld", ".ar-session-slim",
            ".ar-render", ".git", cleanup.RESUME_FILE}
STATUS_INTERVAL = 30.0
SCAN_INTERVAL = 20.0
ARCHIVE_RECHECK = (10, 30, 60, 120, 300)
RETRYABLE_SALVAGE = frozenset({
    "salvage:git_error", "salvage:salvage_deferred", "salvage:OSError",
    "salvage:TimeoutError", "salvage:PermissionError", "salvage:BlockingIOError",
})
RESTORE_RECHECK = (0.1, 0.3, 0.6, 1.0)
MIRROR_RECHECK = (0.1, 0.3)           # upload and Git receipt checks, outside the pool
REMOTE_RECHECK = (2.0, 4.0, 8.0, 15.0)  # repeat the last interval, not the initial burst
REMOTE_WAIT_S = 300.0                  # strict restore contracts only
CONTINUATION_WAIT_S = 10.0
SNAPSHOT_PENDING = "前序归档尚未整份发布（CLOUD_SNAPSHOT_PENDING）"
MIRROR_BUSY = "归档 Git 镜像正忙，请稍后重试（CLOUD_SNAPSHOT_PENDING）"

# Keep the existing refusal codes for old journals. Only these fixed stages
# may accompany them, never Git's diagnostics, config keys or filenames.
FINISH_CHECKS = ("FINISH_INVENTORY", "FINISH_DIRECTORY", "FINISH_SESSION")
GIT_CHECKS = {
    "GIT_DELIVERY": "推送证明",
    "GIT_RECEIPT": "上游证明与任务代次",
    "GIT_CACHE": "镜像来源、权限域或配置",
    "GIT_METADATA": "工作副本元数据",
    "GIT_DISK_FULL": "本机磁盘剩余空间",
    "GIT_BASE": "镜像基线提交",
    "GIT_ANCESTRY": "提交继承关系",
}


class CloudRefused(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


class CloudRestoreError(Exception):
    """Archive unavailable. Only a server-issued optional continuation may use a clean checkout."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.code = "CLOUD_RESTORE_FAILED"
        self.reason = reason


# ---- configuration (worker side)

def _float_env(name: str, default: float, lo: float = 0.0) -> float:
    try:
        v = float(config.get(name) or default)
    except (TypeError, ValueError):
        return default
    return v if v >= lo else default


def concurrency() -> int:
    return max(1, min(16, int(_float_env("AGENT_RUNTIME_CLOUD_CONCURRENCY", 2, 1))))


def rate_bps() -> Optional[float]:
    rate = _float_env("AGENT_RUNTIME_CLOUD_RATE_MBPS", -1) * (1 << 20)
    return rate if math.isfinite(rate) and rate >= 0 else None


def keep_seconds() -> float:
    return _float_env("AGENT_RUNTIME_CLOUD_KEEP_HOURS", 24.0) * 3600


def low_free_bytes() -> float:
    return _float_env("AGENT_RUNTIME_CLOUD_LOW_FREE_MB", 2048.0) * (1 << 20)


# ---- state cache and rate limiting

def _state(worker) -> dict:
    st = getattr(worker, "_cloud_space", None)
    if st is None:
        st = worker._cloud_space = {"state": "off", "quota_bytes": 0, "used_bytes": 0, "reserved_bytes": 0,
                                    "available_bytes": 0, "at": 0.0}
    return st


def note(worker, reply):
    if reply.get(FEATURE) in ("off", "active", "readonly", "closed"):
        _state(worker)["state"] = reply[FEATURE]
        _state(worker)["negotiated"] = True
    if type(reply.get("cloud_upload")) is bool:
        st = _state(worker)
        changed = st.get("upload", True) != reply["cloud_upload"]
        st["upload"] = reply["cloud_upload"]
        if changed:
            wake(worker)


def enabled(worker):
    return _state(worker)["state"] != "off"


def active(worker) -> bool:
    return _state(worker).get("state") == "active"


def readable(worker) -> bool:
    return _state(worker).get("state") in ("active", "readonly")


# The scheduler's children inherit its owner so they can see a cancellation
# before its finally block runs. Each writer thread gets its own stop signal.
_upload_owner = ContextVar("cloud_upload_owner", default=None)
_put_halt = ContextVar("cloud_put_halt", default=None)


def _check_running(worker):
    owner = _upload_owner.get()
    if getattr(worker, "stopping", False) or (hasattr(owner, "cancelling") and owner.cancelling()):
        raise asyncio.CancelledError


class Limiter:
    """One clock for every PUT. Only short accounting sections share a lock with the event loop."""

    def __init__(self, rate: Optional[float] = None, worker=None):
        self.auto = rate is None
        self.rate = START_RATE if self.auto else rate
        self.worker = worker
        self._lock = threading.Lock()
        self._next = self._resume = 0.0
        self._reservations = set()
        self._last = -math.inf
        self._sent = 0
        self._step = START_RATE / 8
        self._feedback = None
        self._samples = deque()
        self._idle = deque()
        self._tick = None
        self._loop = None

    def watch(self, loop):
        # Independent of the upload coroutine, which may spend minutes awaiting one PUT.
        self._loop = loop
        self._tick = time.monotonic()
        loop.call_later(0.25, self.watch, loop)

    def failed(self):
        if self.auto:
            with self._lock:
                self._resume = time.monotonic() + PAUSE
                self.rate = min(self.rate, 32_000)
                self._step = 4000

    def observe(self, start, before, ok):
        now = time.monotonic()
        elapsed = now - start
        if not ok or elapsed > 5:
            self.failed()
            return
        with self._lock:
            gap = now - self._feedback if self._feedback is not None else 0
            self._feedback = now
            while self._idle and self._idle[0][0] < now - BASE_WINDOW:
                self._idle.popleft()
            if self._sent == before and start - self._last >= 1:
                self._idle.append((now, elapsed))
                if self.auto and start - self._last >= PAUSE:
                    self.rate = min(self.rate, START_RATE)
            elif self.auto and self._idle and now >= self._resume:
                base = min(rtt for _, rtt in self._idle)
                if elapsed - base > TARGET:
                    # Additive recovery remembers the scale before the cut. A
                    # run of congested samples also shrinks that increment.
                    self._step = max(2000, self._step * .8, min(32_000, self.rate / 8))
                    self.rate = max(1024, self.rate / 2)
                else:
                    # An idle worker may only hear back every 15 seconds. Recover
                    # at most two steps then, never extrapolate through an outage.
                    gain = max(self._step, self.rate * .10) * min(2, max(1, gap / 7.5))
                    self.rate = min(MAX_RATE, self.rate + gain)

    def paused(self):
        now = time.monotonic()
        if getattr(getattr(self.worker, "mem_gate", None), "high", False) or now < self._resume:
            return True
        if self._tick is not None:
            if not self._loop.is_running():
                raise CloudRefused("STOPPED")
            # Let the queue drain for an existing heartbeat on startup and when idle samples expire.
            return (now - self._tick > 1 or
                    self.auto and (not self._idle or now - self._idle[-1][0] > BASE_WINDOW))
        return False

    def _check_stop(self):
        halt = _put_halt.get()
        if getattr(self.worker, "stopping", False) or (halt is not None and halt.is_set()):
            raise CloudRefused("STOPPED")

    def _wait_ready(self):
        self._check_stop()
        while self.paused():
            time.sleep(0.1)
            self._check_stop()

    def take(self, n: int) -> None:
        self._wait_ready()
        with self._lock:
            now = time.monotonic()
            if self.rate:
                # Compensate for coarse timer wakeups. Limit catch-up to 80 ms
                # or one large write, and never bank credit across a stall.
                credit = min(.08, (256 << 10) / self.rate) if now - self._next < 1 else 0
                self._next = max(now - credit, self._next) + n / self.rate
            due = self._next
            delay = due - now
            if delay > 0.1:
                self._reservations.add(due)
        if delay > 0.1:
            # A low fixed rate can put a single block minutes in the future.
            # Keep other writers' deadlines intact even when several quit.
            try:
                while delay > 0.1:
                    time.sleep(0.1)
                    self._check_stop()
                    delay = due - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            finally:
                with self._lock:
                    self._reservations.discard(due)
                    now = time.monotonic()
                    if self._next == due and now < due:
                        self._next = max(now, max(self._reservations, default=0))
        elif delay > 0:
            time.sleep(delay)
        self._wait_ready()

    def sent(self, size):
        with self._lock:
            now = self._last = time.monotonic()
            self._sent += size
            # At most one counter per quarter second. Never walk a journal on the heartbeat path.
            if not self._samples or now - self._samples[-1][0] >= 0.25:
                self._samples.append((now, self._sent))
                while self._samples[0][0] < now - 5:
                    self._samples.popleft()

    def speed(self):
        with self._lock:
            now = time.monotonic()
            if now - self._last > 1 or not self._samples:
                return 0
            since, count = self._samples[0]
            return int((self._sent - count) / max(now - since, 0.25))

    def part_seconds(self, size):
        # Include backpressure on the socket and allow for all concurrent transfers.
        speed = self.speed()
        rate = min(speed, self.rate) if speed and self.rate else speed or self.rate or MAX_RATE
        return size * concurrency() / max(1, rate)


def _limiter(worker) -> Limiter:
    lim = getattr(worker, "_cloud_limiter", None)
    if lim is None:
        lim = worker._cloud_limiter = Limiter(rate_bps(), worker)
    return lim


async def control_post(worker, path, body):
    """Measure the existing HTTP exchange, excluding machine-report collection."""
    lim = _limiter(worker)
    if path == "/w/heartbeat" and "features" in body:
        body["cloud_progress"] = {"bps": lim.speed(), "pending": sum(getattr(worker, "_cloud_pending", {}).values())}
    if not lim.auto:
        return await worker.post(path, body)
    start, before = time.monotonic(), lim._sent
    alarm = asyncio.get_running_loop().call_later(5, lim.failed)
    ok = False
    try:
        reply = await worker.post(path, body)
        ok = reply.status_code == 200
        return reply
    finally:
        alarm.cancel()
        lim.observe(start, before, ok)


def heartbeat_reply(worker, reply):
    # A timeout collecting the report, invalid JSON, or an explicit refusal can
    # fail a heartbeat outside the timed HTTP exchange.
    if not isinstance(reply, dict) or reply.get("ok") is False:
        _limiter(worker).failed()
    else:
        note(worker, reply)


def _can_upload(worker):
    return active(worker) and _state(worker).get("upload", True) and not _limiter(worker).paused()


def _check_upload(worker):
    if not _can_upload(worker):
        raise CloudRefused("PAUSED")


def _background():
    # Set only this pool thread's priority. In particular, never nice the worker process on macOS.
    try:
        if sys.platform == "darwin":
            os.setpriority(os.PRIO_DARWIN_THREAD, 0, os.PRIO_DARWIN_BG)
        elif sys.platform.startswith("linux"):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except (AttributeError, OSError):
        pass


def _pool(worker) -> ThreadPoolExecutor:
    pool = getattr(worker, "_cloud_pool", None)
    if pool is None:
        pool = worker._cloud_pool = ThreadPoolExecutor(
            max_workers=concurrency(), thread_name_prefix="cloud", initializer=_background)
    return pool


async def _drain(*tasks):
    """Repeated cancellation cannot release an owner's locks ahead of its writes."""
    drain = asyncio.gather(*tasks, return_exceptions=True)
    cancelled = False
    while not drain.done():
        try:
            await asyncio.shield(drain)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def _upload_write(fn, *args):
    # Shield only the disk transition, never a whole upload or a network wait.
    result = asyncio.get_running_loop().run_in_executor(None, copy_context().run, fn, *args)
    try:
        return await asyncio.shield(result)
    except asyncio.CancelledError:
        await _drain(result)
        raise


async def _archive_work(pool, fn, *args, deadline=None, retry=False, on_cancel=None, transfer=None):
    """Never park a cloud thread behind a mirror writer or abandon a running scan."""
    def run():
        if deadline is not None and time.monotonic() >= deadline:
            raise asyncio.TimeoutError
        return fn(*args)

    delays = iter(MIRROR_RECHECK if retry else ())
    while True:
        work = pool.submit(run)
        result = asyncio.wrap_future(work)
        try:
            if deadline is not None:
                # A queued scan can be dropped safely. Once started it owns
                # the directory until it returns, including on cancellation.
                await asyncio.wait({result}, timeout=max(0, deadline - time.monotonic()))
                if not result.done() and work.cancel():
                    raise asyncio.TimeoutError
            return await asyncio.shield(result)
        except asyncio.CancelledError:
            # ensure_ready may time out. Keep the directory lock until any
            # scan already writing private packs has actually stopped.
            if on_cancel is not None:
                on_cancel()
            work.cancel()
            await _drain(result)
            raise
        except managed_checkout.MirrorBusy:
            delay = next(delays, None)
            if delay is None or deadline is not None and time.monotonic() + delay >= deadline:
                raise
            if transfer is None:
                await asyncio.sleep(delay)
            else:
                with transfer.mirror_wait():
                    await asyncio.sleep(delay)


def _put_pool(worker):
    # A paused upload must not occupy a restore/scan thread. Darwin background
    # priority also coalesces the short pacing sleeps used by the network writer.
    pool = getattr(worker, "_cloud_writers", None)
    if pool is None:
        pool = worker._cloud_writers = threads.Threads(concurrency(), "cloud-put")
    return pool


def _locks(worker) -> dict:
    return worker.__dict__.setdefault("_cloud_locks", {})


def _lock(worker, name) -> asyncio.Lock:
    locks = _locks(worker)
    lock = locks.get(name)
    if lock is None:
        lock = locks[name] = asyncio.Lock()
    return lock


# ---- local durable state (one JSON file per task directory)

def state_dir(worker, *, readonly=False) -> Path:
    base = getattr(worker, "state_dir", None) or (Path(worker.work_root) / ".state")
    binding = hashlib.sha256((str(getattr(worker, "url", "")) + "\0" + str(getattr(worker, "worker_id", ""))).encode())
    root = Path(base) / "cloud" / binding.hexdigest()[:16]
    if not cleanup.inside(Path(base), root) or Path(base).is_symlink():
        raise PermissionError("cloud state path")
    if not readonly:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
        raise PermissionError("cloud state permissions")
    return root


def _state_file(worker, name: str, *, readonly=False) -> Path:
    return state_dir(worker, readonly=readonly) / (hashlib.sha256(name.encode()).hexdigest()[:24] + ".json")


def load_state(worker, name: str, *, readonly=False) -> Optional[dict]:
    try:
        path = _state_file(worker, name, readonly=readonly)
        if readonly and not stat.S_ISREG(path.lstat().st_mode):
            raise PermissionError("cloud state file")
        data = json.loads(path.read_text())
        if isinstance(data, dict) and data.get("dir") == name:
            return data
        if readonly:
            raise ValueError("cloud state mismatch")
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        if readonly:
            raise
    return None


def save_state(worker, state: dict) -> None:
    path = _state_file(worker, state["dir"])
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        try:
            json.dump(state, tmp, ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def all_states(worker) -> list[dict]:
    out = []
    try:
        for p in state_dir(worker).glob("*.json"):
            try:
                data = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("dir"):
                out.append(data)
    except OSError:
        pass
    return out


def _fail_walk(exc):
    raise exc


def _sensitive(rel: str, path: Path) -> bool:
    return any(SECRET.search(name) or REAL.search(name) for name in Path(rel).parts)


def _inspect_file(path, blob=None):
    """Scan across block boundaries while hashing. Neither read failures nor changed files are skips."""
    secrets, overlap = scan_patterns()
    tail = b""
    digest = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            pace.tick(64 if len(block) == CHUNK else 1)
            digest.update(block)
            if blob is not None:
                blob.update(block)
            window = tail + block
            if PRIVATE.search(window) or any(secret in window for secret in secrets):
                return None
            tail = block[-overlap:]
    return digest.hexdigest()


def _stamp(path):
    st = path.lstat()
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _inventory(workdir, sessions, *, finishing=False, moving=None):
    """Include new/deleted paths, Git refs, index, ignored files and same-length rewrites."""
    digest = hashlib.sha256()
    # For a private handoff also predict the tree after the listed files move.
    # Only their immediate parents can legitimately change directory times.
    if moving is not None:
        remaining = hashlib.sha256()
        parents = {file.parent for file in moving}

    def add(path):
        stamp = _stamp(path)
        prefix = os.fsencode(path) + b"\0"
        digest.update(prefix + str(stamp).encode())
        if moving is not None and path not in moving:
            remaining.update(prefix + str(stamp[:3] if path in parents else stamp).encode())
    if finishing:
        # task_residue removes the disposable render tree after the completion POST.
        # Bind the root identity and mode, but not the directory times that removal changes.
        digest.update(os.fsencode(workdir) + b"\0" + str(_stamp(workdir)[:3]).encode())
    else:
        add(workdir)
    for parent, dirs, files in os.walk(workdir, onerror=_fail_walk):
        if finishing and Path(parent) == workdir and ".ar-render" in dirs:
            dirs.remove(".ar-render")
        dirs.sort()
        for name in sorted(dirs + files):
            add(Path(parent, name))
    for item in sorted(sessions, key=lambda item: item["path"]):
        add(item["abs"])
    if moving is not None:
        return digest.hexdigest(), remaining.hexdigest()
    return digest.hexdigest()


def _finish_inventory(worker, state, *, staging=False):
    path = Path(state["workdir"])
    if not cleanup.inside(Path(worker.work_root), path) or not path.is_dir():
        raise CloudRefused("CLOUD_SOURCE_MISSING", "FINISH_DIRECTORY")
    try:
        sessions = _session_files(path, state["native_ids"])
    except (CloudRefused, OSError):
        if staging:
            raise CloudRefused("CLOUD_SOURCE_UNVERIFIED", "FINISH_SESSION") from None
        raise

    def scan():
        inventory = _inventory(path, sessions, finishing=True)
        if "git_candidate" in state:
            return cloud_git.digest(inventory + json.dumps(state["git_candidate"], sort_keys=True))
        return inventory

    if staging:
        # Only the live owner can restart a failed walk, once, before the
        # completion POST. Keep the original directory and session files.
        root = _stamp(path)
        try:
            return scan()
        except OSError as exc:
            # Git can drop a lock between readdir and lstat. Losing any
            # other entry must not turn a partial tree into a complete one.
            if isinstance(exc, FileNotFoundError):
                missing = Path(exc.filename or "")
                if not missing.is_relative_to(path / "repo/.git") or not missing.name.endswith(".lock"):
                    raise
            if not cleanup.inside(Path(worker.work_root), path) or _stamp(path) != root:
                raise
    return scan()


def _defer_archive(job):
    # The journal belongs to a single generation. Waking the uploader for
    # another task or restarting the worker must not restart the backoff.
    attempt = job.get("retry_count", 0)
    index = min(attempt, len(ARCHIVE_RECHECK) - 1) if type(attempt) is int and attempt >= 0 else 0
    if job.get("build_blocked") and job["build_blocked"] not in RETRYABLE_SALVAGE:
        # Protected or unverified material cannot be made publishable by
        # repeated urgent scans. Only recheck it at the slowest cadence.
        index = len(ARCHIVE_RECHECK) - 1
    job.update(retry_count=index + 1, retry_at=time.time() + ARCHIVE_RECHECK[index])


def _deferred(job):
    due = job.get("retry_at")
    return isinstance(due, (float, int)) and 0 < due - time.time() <= ARCHIVE_RECHECK[-1]


def _clear_retry(job):
    job.pop("retry_count", None)
    job.pop("retry_at", None)


def _build_pending(worker, state):
    # A delayed first scan must not certify a replacement or what a cleanup left behind.
    if state.get("inventory"):
        if not _current(state):
            raise CloudRefused("CLOUD_SOURCE_CHANGED")
    elif not state.get("finish_inventory"):
        step = state.get("blocked_step")
        raise CloudRefused("CLOUD_SOURCE_UNVERIFIED", step if step in FINISH_CHECKS else "FINISH_INVENTORY")
    elif _finish_inventory(worker, state) != state["finish_inventory"]:
        raise CloudRefused("CLOUD_SOURCE_CHANGED")
    return build_snapshot(worker, state)


def _current(state):
    path = Path(state["workdir"])
    return _inventory(path, _session_files(path, state["native_ids"])) == state.get("inventory")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _rel_files(base: Path, prefix: str, category: str, skip_top: set = ()) -> list[dict]:
    out = []
    if base.is_symlink() or not base.is_dir():
        return out
    for parent, dirs, files in os.walk(base, onerror=_fail_walk, followlinks=False):
        here = Path(parent)
        if here == base and skip_top:
            dirs[:] = [d for d in dirs if d not in skip_top]
        dirs[:] = [d for d in dirs if d != ".git" and not (here / d).is_symlink()]
        for name in files:
            p = here / name
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            tail = p.relative_to(base).as_posix()
            rel = f"{prefix}/{tail}" if prefix else tail
            out.append({"category": category, "path": rel, "abs": p, "size": st.st_size})
    return out


def _session_files(workdir: Path, native_ids: list) -> list[dict]:
    """Agent session records (Claude / Codex) of these native session ids, as paths relative to home."""
    out, seen = [], set()
    claude_base, codex_base = session_usage.claude_home(), exec_model_report.codex_home()

    def add(path: Path):
        if path in seen or path.is_symlink() or not path.is_file():
            return
        seen.add(path)
        for base, prefix in ((claude_base, ".claude"), (codex_base, ".codex")):
            if cleanup.inside(base, path):
                rel = prefix + "/" + path.relative_to(base).as_posix()
                out.append({"category": "session", "path": rel, "abs": path, "size": path.stat().st_size})
                return
        raise CloudRefused("UNSAFE_SESSION")

    for sid in native_ids:
        if not isinstance(sid, str) or not sid:
            continue
        found = session_usage.find_claude(sid, claude_base)
        if found:
            add(found)
            side = found.with_suffix("")
            if side.is_dir() and not side.is_symlink():
                for parent, dirs, files in os.walk(side, onerror=_fail_walk, followlinks=False):
                    dirs[:] = [d for d in dirs if not (Path(parent, d)).is_symlink()]
                    for name in files:
                        add(Path(parent, name))
        rollout = session_usage.find_codex(sid, codex_base)
        if rollout:
            add(rollout)
    return out


def _upstream_digest(state):
    # Detect a damaged or transplanted receipt in the private, worker-owned journal.
    data = [state[k] for k in ("task", "project", "generation", "workdir", "cache", "upstream")]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _delivery_base(worker, state, repo):
    """A sealed final push can vouch for the delivered commit even without a checkout base."""
    if "git_candidate" not in state:
        return None
    # The Git-only journal seals the candidate into the finish inventory. An added
    # field in a legacy journal, or a receipt from another turn, is not evidence.
    proof, metadata = state["git_candidate"]
    managed_checkout.require(state["accepted"] and not state["native_ids"]
                             and state["finish_inventory"] == _finish_inventory(worker, state)
                             and managed_checkout.archive_metadata(repo, metadata, proof["commit"]))
    managed_checkout.require(type(proof["version"]) is int and proof["version"] == 1
                             and all(proof[k] and proof[k] == state[k] for k in ("task", "project", "generation"))
                             and all(re.fullmatch("[0-9a-f]{64}", proof[k]) for k in ("repository", "source", "branch"))
                             and re.fullmatch("[0-9a-f]{40}", proof["commit"]))
    if "upstream" in state:
        upstream = state["upstream"]
        managed_checkout.require(proof["source"] == upstream["checkout"]["source"]
                                 and proof["repository"] == hashlib.sha256(upstream["repo"].encode()).hexdigest()
                                 and upstream.get("pushed", proof["commit"]) == proof["commit"])
    managed_checkout.local(repo, "merge-base", "--is-ancestor", proof["commit"], "HEAD")
    return proof["commit"]


def _upstream_bases(worker, state):
    """Exclude only worker-confirmed history, regardless of what else goes into the archive."""
    repo = Path(state["workdir"]) / "repo"
    step = "GIT_DELIVERY"
    try:
        delivery = _delivery_base(worker, state, repo)
        if "upstream" not in state and "upstream_digest" not in state:
            # An explicit empty set disables salvage's tracking-ref and shallow-boundary guesses.
            return {delivery} if delivery else set()
        step = "GIT_RECEIPT"
        proof = state["upstream"]
        root = Path(worker.work_root)
        managed_checkout.require(state["upstream_digest"] == _upstream_digest(state)
                                 and state["generation"] and state["project"]
                                 and (not repo.is_relative_to(root / "projects")
                                      or repo.parent.parent == root / "projects" / state["project"])
                                 and re.fullmatch("[0-9a-f]{40}", proof["sha"]))
        step = "GIT_CACHE"
        mirror, url, *_ = managed_checkout.cache_for(
            root, dict(proof, project=state["project"]), repo, filtered_alias=True)
        step = "GIT_METADATA"
        managed_checkout.check_metadata(repo, mirror, url, proof["checkout"], archive_push=proof.get("pushed"))
        step = "GIT_BASE"
        sha = proof["sha"]
        managed_checkout.require(sha in salvage.present(mirror, [sha]))
        step = "GIT_ANCESTRY"
        tip = delivery or proof.get("pushed", sha)
        if tip != sha:
            managed_checkout.require(re.fullmatch("[0-9a-f]{40}", tip))
            managed_checkout.local(repo, "merge-base", "--is-ancestor", sha, tip)
        if not delivery:
            managed_checkout.local(repo, "merge-base", "--is-ancestor", tip, "HEAD")
        return {tip}
    except (KeyError, ValueError, TypeError, AttributeError, OSError, Keep, prep.PrepError, salvage.GitError) as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
            step = "GIT_DISK_FULL"
        code = "CLOUD_GIT_UNVERIFIED" if "git_candidate" in state else "CLOUD_SOURCE_UNVERIFIED"
        raise CloudRefused(code, step) from None


def _already_saved(policy, repo, bases):
    """A clean, verified checkout needs no temporary bare repository or snapshot index."""
    try:
        return (not salvage.has_unsafe_config(repo) and evict.unchanged(policy, repo, ignored=set())
                and not salvage.hidden(repo)
                and not salvage.run(repo, "rev-list", "-1", "HEAD", "--all", "--reflog", "--not", *bases))
    except (Keep, OSError, salvage.GitError):
        return False


def _salvage_bundle(workdir: Path, tmpdir: Path, label: str, exclude, *,
                    verified_bases=None) -> tuple[Optional[dict], Optional[str]]:
    """The existing salvage bundle for unpushed commits / uncommitted changes -> item or (None, blocked reason)."""
    repo = workdir / "repo"
    if repo.is_symlink() or not (repo / ".git").is_dir() or (repo / ".git").is_symlink():
        return None, None
    target = tmpdir / SALVAGE_NAME
    result = {"status": None}

    def send(path):
        try:
            os.replace(path, target)  # the builder retires its scratch directory after send()
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            shutil.copyfile(path, target)
        result["status"] = "bundled"

    try:
        if salvage.has_unsafe_config(repo):
            return None, "salvage:UNSAFE_GIT_CONFIG"
        status = salvage.bundle(repo, label, send, exclude=exclude, strict_secrets=True, sparse_restore=True,
                                verified_bases=verified_bases)
    except Keep as e:
        # A credential in an unpublished commit (or too large / unreadable): never upload, never delete locally.
        return None, f"salvage:{e.code}"
    except Exception as e:
        return None, f"salvage:{type(e).__name__}"
    if status == "already_pushed":
        return None, None
    if status != "bundled" or not target.is_file() or not target.stat().st_size:
        return None, "salvage:INCOMPLETE"
    return {"category": "salvage", "path": f"salvage/{SALVAGE_NAME}", "abs": target,
            "size": target.stat().st_size, "sha256": _sha256_file(target)}, None


def _write_pack(target: Path, members: list[dict]) -> None:
    """Deterministic zip (fixed timestamps, sorted paths) so a resumed upload rebuilds the same bytes."""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for m in sorted(members, key=lambda x: x["path"]):
            info = zipfile.ZipInfo(m["path"], date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            with m["abs"].open("rb") as src, z.open(info, "w") as dst:
                for block in iter(lambda: src.read(CHUNK), b""):
                    dst.write(block)


def _tmp(worker, name):
    root = state_dir(worker)
    tmpdir = root / "tmp" / hashlib.sha256(name.encode()).hexdigest()[:16]
    if not cleanup.inside(root, tmpdir):
        raise PermissionError()
    return tmpdir


def _git_item(state, policy, tmpdir):
    """Only the first, completion-bound inventory can seal a Git-only turn."""
    proof, metadata = state["git_candidate"]
    workdir = Path(state["workdir"])
    repo = workdir / "repo"
    # _rel_files skips symlinks, special files and reserved directories. None can
    # stand in for a genuinely absent attachment, output or earlier rescue.
    for path in workdir.iterdir():
        if path != repo and (path.name not in ("outputs", "attachments") or path.is_symlink()
                             or not path.is_dir() or any(path.iterdir())):
            return None, "CLOUD_FILES_UNACCOUNTED"
    try:
        if (not metadata or not managed_checkout.archive_metadata(repo, metadata, proof["commit"])
                or salvage.head(repo) != proof["commit"]
                or not evict.unchanged(policy, repo, ignored=set())
                or salvage.run(repo, "rev-list", "-1", "--all", "--reflog", "--not", proof["commit"])):
            return None, "CLOUD_GIT_UNVERIFIED"
    except (prep.PrepError, salvage.GitError, Keep):
        return None, "CLOUD_GIT_UNVERIFIED"
    data = cloud_git.encode(proof)
    tmpdir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=tmpdir, delete=False) as f:
        f.write(data)
    return {"category": cloud_git.CATEGORY, "path": cloud_git.PATH, "abs": f.name, "pack": False,
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}, None


@secret_scope()
def build_snapshot(worker, state: dict) -> dict:
    """Fail closed on an incomplete scan. Local changes invalidate the entire release ticket."""
    workdir = Path(state["workdir"])
    if not cleanup.inside(Path(worker.work_root), workdir) or not workdir.is_dir():
        raise CloudRefused("UNSAFE_PATH")
    tmpdir = _tmp(worker, state.get("cache", state["dir"]))
    repos, odd = evict.repositories(workdir)
    if odd or any(r != workdir / "repo" for r in repos):
        raise CloudRefused("UNSUPPORTED_CHECKOUT")
    if (workdir / "repo").exists() and not repos:
        raise CloudRefused("UNVERIFIED_CHECKOUT")
    busy = getattr(worker, "maintenance_busy", None)
    if (repos and state.get("accepted") and not state.get("git_candidate")
            and (state.get("uploaded_at") or not (state.get("finish_inventory") or state.get("inventory")))
            and busy and not busy()):
        # A pending archive must remain retryable against its original proof
        # even if the first pack fails. Repacking changes .git's file stamps.
        optional = cleanup.Policy(Path(worker.work_root), worker.busy_dirs)
        optional.wanted = busy
        optional.deadline = time.monotonic() + 60
        try:
            cleanup.dedupe_packs(optional, workdir)
        except Exception:
            pass  # Optional maintenance cannot veto the normal cloud checks.
    policy = cleanup.Policy(Path(worker.work_root), getattr(worker, "busy_dirs", ()))
    held = policy.withhold(workdir, repos)
    sessions = _session_files(workdir, state["native_ids"])
    before = _inventory(workdir, sessions)
    # A contended mirror should yield before hashing all the upload sources.
    bases = _upstream_bases(worker, state)
    candidates = (_rel_files(workdir / "outputs", "outputs", "output")
                  + _rel_files(workdir / "attachments", "attachments", "attachment")
                  + _rel_files(workdir, "", "other", skip_top=SKIP_TOP) + sessions)
    files, stay = [], set(held.stay)
    protected_values = own_secrets()
    for f in candidates:
        rel = f["path"]
        if f["category"] == "session":
            rel = rel.split("/", 1)[1]
        if _sensitive(rel, f["abs"]) or any(secret in rel for secret in protected_values):
            digest = None
        else:
            digest = _inspect_file(f["abs"])
        if not digest:
            if f["category"] != "session":
                stay.add(f["abs"])
            continue
        f["sha256"] = digest
        files.append(f)
    state["stay"] = [str(p) for p in stay]
    state["session_files"] = [{"abs": str(f["abs"]), "sha256": f["sha256"]}
                              for f in files if f["category"] == "session"]
    if not files and not bases and os.path.lexists(workdir / "repo/.git/objects/info/alternates"):
        # A borrowed history alone cannot stand in for a missing delivery receipt.
        # Retain the original checkout instead of exporting the entire mirror history.
        raise CloudRefused("CLOUD_GIT_BASE_UNVERIFIED")
    bundle = blocked = None
    low = shutil.disk_usage(state_dir(worker)).free < low_free_bytes()
    if not (low and bases and repos and _already_saved(policy, repos[0], bases)):
        if repos:
            tmpdir.mkdir(parents=True, exist_ok=True)
        bundle, blocked = _salvage_bundle(workdir, tmpdir, state["dir"], held.unsent, verified_bases=bases)
    if bundle:
        files.append(bundle)
    items, small = [], {}
    if not files and not blocked and state.get("git_candidate"):
        if (not repos or candidates or stay or held.unsent or state["native_ids"] or not state.get("accepted")
                or not state.get("finish_inventory") or state.get("built_at") or state.get("uploaded_at")
                or state.get("inventory") or state.get("items") is not None):
            blocked = "CLOUD_FILES_UNACCOUNTED"
        elif _finish_inventory(worker, state) != state["finish_inventory"]:
            raise CloudRefused("CLOUD_SOURCE_CHANGED")
        else:
            item, blocked = _git_item(state, policy, tmpdir)
            if item:
                items.append(item)
    if before != _inventory(workdir, _session_files(workdir, state["native_ids"])):
        raise CloudRefused("CHANGED")
    if blocked:
        # This is not an inventory. In particular, keep the original
        # completion-bound Git candidate for the next attempt. Consuming it
        # here used to turn a temporary Git failure into a permanent empty
        # snapshot, even when the next attempt could verify the same push.
        state.update(ready=False, blocked=blocked, build_blocked=blocked)
        _defer_archive(state)
        return state
    state.pop("git_candidate", None)
    state["inventory"] = before
    # Small loose objects use the same checksummed, resumable upload as large files.
    # Don't allocate another copy of every input, or zip the private rescue bundle.
    small_bytes = sum(f["size"] for f in files if f["size"] < BIG)
    loose = shutil.disk_usage(state_dir(worker)).free < max(low_free_bytes(), 2 * small_bytes + PACK_LIMIT)
    for f in files:
        if loose or f["size"] >= BIG:
            items.append({"category": f["category"], "path": f["path"], "size": f["size"],
                          "sha256": f["sha256"], "abs": str(f["abs"]), "pack": False})
        else:
            small.setdefault(f["category"], []).append(f)
    for category, group in sorted(small.items()):
        group.sort(key=lambda x: x["path"])
        batches, cur, cur_bytes = [], [], 0
        for f in group:
            if cur and (cur_bytes + f["size"] > PACK_LIMIT or len(cur) >= 1000):
                batches.append(cur)
                cur, cur_bytes = [], 0
            cur.append(f)
            cur_bytes += f["size"]
        if cur:
            batches.append(cur)
        for n, batch in enumerate(batches, 1):
            name = f"packs/{category}.zip" if len(batches) == 1 else f"packs/{category}-{n}.zip"
            target = tmpdir / (name.rsplit("/", 1)[-1])
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                _write_pack(target, batch)
            except BaseException:
                target.unlink(missing_ok=True)
                raise
            members = [{"path": m["path"], "size": m["size"], "sha256": m["sha256"], "category": m["category"]}
                       for m in batch]
            items.append({"category": category, "path": name, "size": target.stat().st_size,
                          "sha256": _sha256_file(target), "abs": str(target), "pack": True, "members": members})
    old = {it.get("key"): it for it in state.get("items") or []}
    for it in items:
        it["key"] = _identity(it)
        prev = old.get(it["key"]) or {}
        it["stamp"] = list(_stamp(Path(it["abs"])))
        it["id"] = prev.get("id")
        it["parts"] = dict(prev.get("parts") or {})
        it["status"] = prev.get("status") or "pending"
        if it["status"] == "ready" and not it.get("id"):
            it["status"] = "pending"
    if not _current(state):
        raise CloudRefused("CHANGED")
    state["items"] = items
    state.pop("blocked_step", None)
    _clear_retry(state)
    state["blocked"] = state["build_blocked"] = None
    state["built_at"] = time.time()
    state["manifest"] = _manifest_digest(state)
    return state


def _identity(item: dict) -> str:
    return hashlib.sha256(f"{item['category']}\0{item['path']}\0{item['size']}\0{item['sha256']}".encode()).hexdigest()


def _manifest_digest(state):
    # Upload progress changes independently of the logical contents of a snapshot.
    items = [(_identity(it), it.get("members"), it["abs"], it["stamp"]) for it in state["items"]]
    data = [state["project"], state["task"], state["generation"], state["workdir"],
            state["inventory"], state["native_ids"], items]
    if "upstream" in state:
        data.append(state["upstream"])
    if state.get("reindexed_session"):
        data.append("reindexed_session")
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _intact(state):
    return (state.get("inventory") and isinstance(state.get("items"), list)
            and state.get("manifest") == _manifest_digest(state))


def _frozen_current(worker, state):
    root = state_dir(worker)
    return state.get("items") and _intact(state) and all(
        cleanup.inside(root, Path(it["abs"])) and list(_stamp(Path(it["abs"]))) == it["stamp"]
        for it in state["items"])


def _retryable_local(job):
    return (job.get("build_blocked") in RETRYABLE_SALVAGE and job.get("blocked") == job["build_blocked"]
            and job.get("accepted") and job.get("finish_inventory") and not job.get("uploaded_at")
            and not job.get("frozen"))


def _verify_local(worker, job, detach):
    if _retryable_local(job):
        # One foreground retry under the directory lock, irrespective of
        # background backoff. Older workers may have saved a partial index:
        # require both the original finish proof and the exact old index.
        if job.get("inventory") and (not _intact(job)
                                     or _finish_inventory(worker, job) != job["finish_inventory"]):
            raise CloudRefused("CLOUD_SOURCE_CHANGED")
        _build_pending(worker, job)
    elif not job.get("inventory") and job.get("items") is None and not job.get("built_at") and not job.get("manifest"):
        # pending_local binds the staged task to this machine and generation. No PUT is required.
        job["accepted"] = True
        _build_pending(worker, job)
    if job.get("build_blocked"):
        raise CloudRestoreError(_build_failure(job))
    if not job.get("items"):
        detail = {"session": "缺少应恢复的会话记录", "input": "缺少应恢复的附件或前序产物",
                  "output": "产物缺失或上传未完成"}.get(job.get("expected"), "缺少完单时的纯 Git 交付证明")
        raise CloudRestoreError("前序本机归档为空，" + detail)
    if not _current(job):
        raise CloudRestoreError("上轮本机目录已变化")
    if "manifest" not in job and "cache" not in job:
        # Pre-upgrade journals have file stamps and object keys but no manifest digest.
        # Verify the original list against an independent scan before trusting it.
        cache = uuid.uuid4().hex
        try:
            scan = build_snapshot(worker, dict(job, cache=cache, accepted=False))

            def entries(snapshot):
                return {it["path"]: (it["key"], it.get("members")) if it["category"] != "salvage" else "salvage"
                        for it in snapshot["items"]}

            if (scan["build_blocked"] or scan["inventory"] != job["inventory"] or entries(scan) != entries(job)
                    or any(it["key"] != _identity(it) or not _member_local(Path(it["abs"]), it)
                           for it in job["items"])):
                raise CloudRestoreError("旧版本机归档清单不完整")
            job["manifest"] = _manifest_digest(job)
        finally:
            shutil.rmtree(_tmp(worker, cache), ignore_errors=True)
    if not _intact(job) or any(list(_stamp(Path(it["abs"]))) != it["stamp"] for it in job["items"]):
        raise CloudRestoreError("上轮本机归档清单或文件已变化")
    if detach:
        _freeze(worker, job)


def _freeze(worker, state):
    """Detach a verified turn from the tree and native logs that the next turn can change."""
    cache = _tmp(worker, state.get("cache", state["dir"]))
    blobs = _tmp(worker, "pending:" + state["dir"])
    for item in state["items"]:
        source = Path(item["abs"])
        # ZIPs and rescue bundles are already private to this generation. Large loose
        # files need one independent copy per digest, never a hard link to a live file.
        if cleanup.inside(cache, source):
            if not _member_local(source, item):
                raise CloudRestoreError("上轮本机归档包校验失败")
            continue
        target = blobs / item["sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) or not cleanup.inside(blobs, target):
            raise CloudRestoreError("上轮归档路径不安全")
        if not _member_local(target, item):
            with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
                _place(target, iter(lambda: src.read(CHUNK), b""), item["size"], item["sha256"])
        item.update(abs=str(target), stamp=list(_stamp(target)))
    state["manifest"] = _manifest_digest(state)
    if not _current(state) or not _frozen_current(worker, state):
        raise CloudRestoreError("保全期间上轮文件已变化")
    # Fence any PUT that started with the old, live paths.
    state.update(frozen=True, token=uuid.uuid4().hex)
    return state


# ---- server status and HTTP helpers

def _error_detail(r) -> dict:
    try:
        body = r.json()
        detail = body.get("detail", body) if isinstance(body, dict) else {}
        if isinstance(detail, dict) and isinstance(detail.get("error_code"), str):
            return detail
    except (ValueError, AttributeError):
        pass
    return {"error_code": f"HTTP_{r.status_code}"}


def _error_code(r) -> str:
    return _error_detail(r)["error_code"]


async def refresh(worker) -> dict:
    st = _state(worker)
    if not getattr(worker, "worker_id", None):
        return st
    try:
        r = await worker.post("/w/cloud-space/status", {"worker_id": worker.worker_id})
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict) and isinstance(data.get("state"), str):
                st.update({k: data.get(k) for k in ("state", "quota_bytes", "used_bytes", "reserved_bytes",
                                                     "available_bytes")})
                st["at"] = time.monotonic()
        elif r.status_code == 404 and not st.get("negotiated"):
            st["state"] = "off"
    except Exception:
        pass  # network down: keep the last known state
    return st


def _put_bytes(url, source, mime, limiter):
    """Bound the wire rate, not just the average between two 32 MiB bursts."""
    path, offset, length, stamp = source
    limiter._check_stop()
    if limiter.worker is not None:
        _check_upload(limiter.worker)

    # Keep one immutable part so Content-MD5 describes exactly the bytes sent.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        if list(_stamp(path)) != stamp:
            raise CloudRefused("CHANGED")
        f.seek(offset)
        data = f.read(length)
        if len(data) != length or list(_stamp(path)) != stamp:
            raise CloudRefused("CHANGED")
    digest = hashlib.md5(data, usedforsecurity=False)
    headers = {"Content-Length": str(length), "Content-MD5": base64.b64encode(digest.digest()).decode()}

    def chunks():
        pos = 0
        while pos < length:
            # ~10 ms per write at the current rate, even halfway through a part.
            quantum = min(256 << 10, max(512, int((limiter.rate or MAX_RATE) / 100)))
            block = data[pos:pos + quantum]
            limiter.take(len(block))
            yield block
            limiter.sent(len(block))
            pos += len(block)

    try:
        # Keep kernel write-ahead small on slow links. The OS still manages the TCP window.
        options = [(socket.SOL_SOCKET, socket.SO_SNDBUF, max(8192, int(limiter.rate * .1)))] if limiter.auto else None
        limiter._check_stop()
        if limiter.worker is not None:
            _check_upload(limiter.worker)
        with httpx.Client(transport=httpx.HTTPTransport(socket_options=options), timeout=300) as client:
            r = client.put(url, content=chunks(), headers=headers)
    except httpx.HTTPError:
        raise CloudRefused("NETWORK") from None
    if r.status_code not in (200, 201, 204) or not r.headers.get("etag"):
        raise CloudRefused("STORAGE_PUT")
    if r.headers["etag"].strip('"').lower() != digest.hexdigest():
        raise CloudRefused("CLOUD_CHECKSUM_MISMATCH")
    return digest.hexdigest()


async def _put_part(pool, url, source, limiter):
    halt = threading.Event()

    def put():
        token = _put_halt.set(halt)
        try:
            return _put_bytes(url, source, None, limiter)
        finally:
            _put_halt.reset(token)

    return await _archive_work(pool, put, on_cancel=halt.set)


async def _post_json(worker, path: str, body: dict):
    _check_running(worker)
    return await worker.post(path, body, timeout=httpx.Timeout(15, read=540) if path.endswith("/complete") else 40)


def defer_claim(worker, task, names):
    """Protect against eviction immediately, but leave unfinished inventories runnable."""
    if (task.get("local_snapshot") or not _should_restore(task)
            or task.get(FEATURE, _state(worker)["state"]) not in ("active", "readonly")):
        return False
    worker.__dict__.setdefault("_cloud_preparing", {})[task["id"]] = (names, task.get("native_session_id"))
    return True


def _reading(worker, state):
    return any(state["dir"] in names for names in getattr(worker, "_cloud_readers", {}).values())


def _preparing(worker, state):
    return _reading(worker, state) or any(
        state["dir"] in names or native and native in state["native_ids"]
        for names, native in getattr(worker, "_cloud_preparing", {}).values())


def _busy(worker, state, *, idle=()):
    return (state["dir"] not in idle and state["dir"] in getattr(worker, "busy_dirs", ())
            or bool(set(state["native_ids"]).intersection(getattr(worker, "_cloud_busy_sessions", ()))))


def _front(head):
    return next((job for job in head.get("history", ()) if not job["ready"]), head)


def _assert_owner(worker, state):
    saved = load_state(worker, state["dir"])
    if (not saved or _front(saved).get("token") != state["token"]
            or _busy(worker, state) or _busy(worker, saved) or _reading(worker, state)):
        raise CloudRefused("RUNNING")
    return saved


def _pending(worker, state):
    pending = worker.__dict__.setdefault("_cloud_pending", {})
    jobs = [*state.get("history", ()), state]
    if state.get("released") or all(job.get("ready") for job in jobs):
        pending.pop(state["dir"], None)
    else:
        pending[state["dir"]] = sum(
            max(0, it["size"] - len(it.get("parts", {})) * it.get("part_size", PART_DEFAULT))
            for job in jobs if not job.get("ready") for it in job.get("items") or () if it["status"] != "ready")


def _receipt(job):
    # Once published, keep only what is needed to recheck the exact generation before release.
    if not job.get("ready"):
        return job
    return {key: job[key] for key in ("dir", "workdir", "project", "task", "generation", "native_ids", "ready")} | {
        "items": [{"id": item["id"], "status": item["status"]} for item in job["items"]]}


def _save_owned(worker, state):
    head = _assert_owner(worker, state)
    if head["token"] == state["token"]:
        head = state
    else:
        prior = _front(head)
        head["history"][head["history"].index(prior)] = _receipt(state)
    save_state(worker, head)
    _pending(worker, head)
    return head


async def _save(worker, state):
    async with _lock(worker, state["dir"]):
        await _upload_write(_save_owned, worker, state)


async def _upload_item(worker, state: dict, item: dict, lock: asyncio.Lock) -> None:
    _check_upload(worker)
    # `lock` here is the per-task state-save lock (the caller holds the per-task upload lock).
    pool = _put_pool(worker)
    limiter = _limiter(worker)
    body = {"worker_id": worker.worker_id, "project": state["project"], "task": state["task"],
            "category": item["category"], "path": item["path"], "size": item["size"], "sha256": item["sha256"]}
    if item.get("members"):
        body["members"] = item["members"]
    r = await _post_json(worker, "/w/cloud-space/objects", body)
    if r.status_code == 409:
        raise CloudRefused(_error_code(r))
    if r.status_code != 201:
        raise CloudRefused(_error_code(r), f"register answered {r.status_code}")
    data = r.json()
    oid = data["id"]
    async with lock:
        if oid != item.get("id"):
            item["parts"] = {}
        item["id"] = oid
        if (data.get("size") != item["size"] or data.get("sha256") != item["sha256"]
                or data.get("path") != item["path"] or data.get("members") != item.get("members")):
            raise CloudRefused("CLOUD_IDENTITY_MISMATCH")
        if data.get("ready") is True and data.get("status") == "ready":
            item["status"] = "ready"
            item["parts"] = {}
            await _save(worker, state)
            return
        await _save(worker, state)
    up = data.get("upload") or {}
    path = Path(item["abs"])
    if up.get("multipart"):
        part_size = int(up.get("part_size") or PART_DEFAULT)
        total = int(up.get("parts") or 0)
        missing = [n for n in range(1, total + 1) if str(n) not in (item.get("parts") or {})]
        item["part_size"] = part_size
        urls, deadline = {}, 0.0
        for index, n in enumerate(missing):
            _check_upload(worker)
            offset = (n - 1) * part_size
            length = min(part_size, item["size"] - offset)
            seconds = limiter.part_seconds(length)
            # A slowdown or long pause can invalidate an entire batch. Re-sign only the
            # unsent suffix. Old servers may ignore expires_in and return a shorter TTL.
            if str(n) not in urls or time.monotonic() + seconds * 1.2 + 15 >= deadline:
                count = min(100, max(1, int(0.6 * up["expires_in"] / max(seconds, .001))))
                batch = missing[index:index + count]
                ttl = min(86400, math.ceil(90 + 1.5 * len(batch) * seconds))
                started = time.monotonic()
                pr = await _post_json(worker, f"/w/cloud-space/objects/{oid}/parts",
                                      {"worker_id": worker.worker_id, "numbers": batch, "expires_in": ttl})
                if pr.status_code != 200:
                    raise CloudRefused(_error_code(pr), f"parts answered {pr.status_code}")
                signed = pr.json()
                deadline = started + signed.get("expires_in", up["expires_in"])
                urls = signed.get("urls") or {}
            url = urls.get(str(n))
            if not url:
                raise CloudRefused("BAD_PARTS", "no upload url")
            _assert_owner(worker, state)
            _check_upload(worker)
            source = (path, offset, length, item["stamp"])
            _check_running(worker)
            etag = await _put_part(pool, url, source, limiter)
            async with lock:
                item.setdefault("parts", {})[str(n)] = etag
                await _save(worker, state)
        parts = [{"n": n, "md5": item["parts"][str(n)].strip('"')} for n in range(1, total + 1)]
        cr = await _post_json(worker, f"/w/cloud-space/objects/{oid}/complete",
                              {"worker_id": worker.worker_id, "parts": parts})
    else:
        raise CloudRefused("UNSUPPORTED_PLAN")
    if cr.status_code != 200:
        code = _error_code(cr)
        if code in ("CLOUD_SIZE_MISMATCH", "CLOUD_CHECKSUM_MISMATCH", "CLOUD_NOT_UPLOADED"):
            async with lock:
                item["id"] = None
                item["parts"] = {}
                item["status"] = "pending"
                await _save(worker, state)
        raise CloudRefused(code, f"complete answered {cr.status_code}")
    answer = cr.json()
    if (answer.get("ready") is not True or answer.get("id") != oid or answer.get("sha256") != item["sha256"]
            or answer.get("size") != item["size"] or answer.get("status") != "ready"):
        raise CloudRefused("CLOUD_NOT_READY")
    async with lock:
        item["status"] = "ready"
        item["parts"] = {}
        await _save(worker, state)


async def _publish(worker, state, *, check=False, owner=None):
    _assert_owner(worker, owner or state)
    ids = [item["id"] for item in state["items"]]
    if not ids and (Path(state["workdir"]) / "repo").is_dir():
        # An empty upload cannot serve as a Git delivery receipt or authorize release.
        raise CloudRefused("CLOUD_SNAPSHOT_EMPTY")
    reply = await worker.post("/w/cloud-space/publish", {
        "worker_id": worker.worker_id, "task_id": state["task"], "generation": state.get("generation"),
        "ids": ids, "check": check})
    if reply.status_code != 200 or reply.json().get("ready") is not True:
        raise CloudRefused(_error_code(reply))
    stamp = reply.json()["generation"]
    if state.get("generation") and state["generation"] != stamp:
        raise CloudRefused("CLOUD_STALE_TASK")
    if not check and not state.get("generation"):
        state["generation"] = stamp
        state["manifest"] = _manifest_digest(state)


async def _accepted(worker, state):
    reply = await worker.post("/w/cloud-space/accepted", {
        "worker_id": worker.worker_id, "task_id": state["task"]})
    if reply.status_code != 200 or reply.json().get("accepted") is not True:
        raise CloudRefused(_error_code(reply))
    task = reply.json()
    if state.get("generation") and state["generation"] != task["generation"]:
        raise CloudRefused("CLOUD_STALE_TASK")
    if state.get("project") and task["project"] != state["project"]:
        raise CloudRefused("CLOUD_PROJECT_MISMATCH")
    if task.get("finished_at"):
        finished = datetime.fromisoformat(task["finished_at"].replace("Z", "+00:00")).timestamp()
        state.update(finished_at=finished, last_used_at=finished)
    state.update(accepted=True, project=task["project"], generation=task["generation"])


async def _prepare_upload(worker, state, rebuild):
    """Caller holds the directory lock. Frozen turns never read a successor's live files."""
    _assert_owner(worker, state)
    pool = _pool(worker)
    if state.get("frozen"):
        if not await _archive_work(pool, _frozen_current, worker, state):
            raise CloudRefused("CLOUD_SNAPSHOT_MISSING")
        return state
    valid = state.get("inventory") and await _archive_work(pool, _current, state)
    if state.get("ready") and valid and not rebuild:
        return state
    state.update(ready=False, blocked=None)
    if _limiter(worker).paused():
        return state
    if (rebuild or not valid or state.get("build_blocked") or state.get("items") is None
            or any(not Path(it["abs"]).is_file() for it in state.get("items") or [])):
        # Never validate stale items against a partial new scan. An unpublished
        # inventory remains authoritative even if the next scan fails.
        if state.get("uploaded_at"):
            state["inventory"] = None
            build = build_snapshot
        else:
            build = _build_pending
        state = await _archive_work(pool, lambda: build(worker, state.copy()), retry=True)
        await _upload_write(_save_owned, worker, state)
    elif "manifest" in state and not _intact(state):
        raise CloudRefused("CLOUD_SNAPSHOT_MISSING")
    return state


async def _send_snapshot(worker, state):
    if not state.get("items"):
        raise CloudRefused("CLOUD_SNAPSHOT_EMPTY")
    sem = worker.__dict__.setdefault("_cloud_sem", asyncio.Semaphore(concurrency()))
    save_lock = asyncio.Lock()

    async def one(item):
        async with sem:
            _check_running(worker)
            _assert_owner(worker, state)
            await _upload_item(worker, state, item, save_lock)

    results = await asyncio.gather(*(one(it) for it in state["items"] if it["status"] != "ready"),
                                   return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    pool = _pool(worker)
    if state.get("frozen"):
        if not await _archive_work(pool, _frozen_current, worker, state):
            raise CloudRefused("CLOUD_SNAPSHOT_MISSING")
    elif not await _archive_work(pool, _current, state):
        raise CloudRefused("CHANGED")
    _check_running(worker)
    await _publish(worker, state)


def _commit_publication(worker, state):
    """Commit the receipt before retiring any private upload sources."""
    name = state["dir"]
    state.update(ready=True, uploaded_at=time.time(), blocked=None)
    _clear_retry(state)
    head = _save_owned(worker, state)
    shutil.rmtree(_tmp(worker, state.get("cache", name)), True)
    if head["token"] == state["token"]:
        shutil.rmtree(_tmp(worker, "pending:" + name), True)
        return True
    return False


async def _mark_published(worker, state):
    return await _upload_write(_commit_publication, worker, state)


async def upload_task(worker, name: str, *, rebuild: bool = False) -> dict:
    """Drain older turns first. Only disk transitions hold the directory lock across a yield."""
    if managed_task(worker, name):
        # Old journals can still contain whole-directory packs. They must never
        # be resumed by a stale wake-up after switching to per-item recovery.
        return load_state(worker, name) or {}
    async with _lock(worker, ("upload", name)):
        while True:
            async with _lock(worker, name):
                _check_running(worker)
                head = load_state(worker, name)
                if (not head or not active(worker) or head.get("released") or head.get("releasing")
                        or name in getattr(worker, "cleaning", ()) or _busy(worker, head)):
                    return head or {}
                state = _front(head)
                if _busy(worker, state) or _reading(worker, state):
                    return head
                if not state.get("token"):
                    state.update(token=uuid.uuid4().hex, ready=False, items=None)
                    await _upload_write(save_state, worker, head)
                if state.get("frozen") and state["ready"]:
                    return head
            try:
                if not state.get("accepted"):
                    await _accepted(worker, state)
                async with _lock(worker, name):
                    state = await _prepare_upload(worker, state, rebuild)
                if state["ready"] or state.get("build_blocked") or not _can_upload(worker):
                    return state
                _check_running(worker)
                await _send_snapshot(worker, state)
                async with _lock(worker, name):
                    if await _mark_published(worker, state):
                        return state
            except managed_checkout.MirrorBusy:
                # A busy writer says nothing about the staged evidence. Leave
                # the journal intact for the next upload or local restore.
                return dict(state, ready=False, blocked="CLOUD_MIRROR_BUSY")
            except Exception as exc:
                code = exc.code if isinstance(exc, CloudRefused) else "NETWORK" if isinstance(
                    exc, httpx.HTTPError) else type(exc).__name__
                if clean_policy.disk_full(exc):
                    code = "ENOSPC"
                    worker._cloud_full = True
                state.update(ready=False, blocked=code)
                if code not in ("PAUSED", "RUNNING"):
                    _defer_archive(state)
                state.pop("blocked_step", None)
                if isinstance(exc, CloudRefused) and (exc.detail in GIT_CHECKS or exc.detail in FINISH_CHECKS):
                    state["blocked_step"] = exc.detail
                if code in ("CLOUD_INCOMPLETE", "CHANGED") and not state.get("frozen"):
                    if state.get("uploaded_at"):
                        state.update(inventory=None, items=None)
                    elif code == "CLOUD_INCOMPLETE":
                        for item in state.get("items") or ():
                            item.update(id=None, parts={}, status="pending")
                try:
                    await _save(worker, state)
                except CloudRefused:
                    pass  # the continuation has already taken ownership
                return state


# ---- task lifecycle

def managed_task(worker, name):
    """Task directories with scheduler facts use per-item delivery instead of workspace uploads."""
    return bool(cleanup.TASK.fullmatch(name) and callable(getattr(worker, "task_status", None)))

def _job(path, task, native=None, *, accepted=False):
    now = time.time()
    ids = [s for s in (task.get("native_session_id"), task.get("_native_session_id"), native)
           if isinstance(s, str) and s]
    token = uuid.uuid4().hex
    return dict(dir=path.name, task=task["id"], project=task.get("project"), workdir=str(path),
                generation=task.get("leased_at"), token=token, cache=token, accepted=accepted,
                native_ids=list(dict.fromkeys(ids)), finished_at=now, last_used_at=now,
                ready=False, released=False, items=None, blocked=None)


def _record(worker, state, *, staging=False, confirm_only=False, cleanup_only=False):
    """Atomic rollover. A completion acknowledgement promotes the staged job in place."""
    old = load_state(worker, state["dir"])
    if old and old.get("released"):
        old = None
    if old:
        if old["workdir"] != state["workdir"] or old["project"] != state["project"]:
            raise OSError("cloud directory ownership mismatch")
        if (old["task"], old["generation"]) == (state["task"], state["generation"]):
            if state["accepted"] and not old["accepted"]:
                old["accepted"] = True
                if old.get("items") is None:
                    old["native_ids"] = list(dict.fromkeys(old["native_ids"] + state["native_ids"]))
                save_state(worker, old)
            return
    if confirm_only:
        # The staged journal was lost or superseded while completion was
        # in flight. An acknowledgement cannot certify the directory anew.
        return
    if old:
        if any((j["task"], j["generation"]) == (state["task"], state["generation"])
               for j in old.get("history", ())):
            return  # A late acknowledgement cannot make a previous turn current again.
        if not old["ready"] and not old.get("frozen"):
            raise OSError("previous cloud snapshot not secured")
        state["history"] = old.pop("history", [])
        old["token"] = uuid.uuid4().hex  # a delayed part must not replace the new head
        state["history"].append(_receipt(old))
    if cleanup_only:
        # Only a local wake-up record. It is not a completion-bound snapshot and
        # cannot authorize either a publication or a restore.
        save_state(worker, state)
        return
    try:
        state["finish_inventory"] = _finish_inventory(worker, state, staging=staging)
    except (CloudRefused, OSError) as exc:
        # Still journal the expected turn. Neither restore nor upload can invent the missing proof.
        step = exc.detail if isinstance(exc, CloudRefused) and exc.detail in FINISH_CHECKS else "FINISH_INVENTORY"
        state.update(blocked="CLOUD_SOURCE_UNVERIFIED", blocked_step=step)
    save_state(worker, state)


async def stage(worker, workdir, task, native=None, *, completion=None, checkout=None, upstream=None):
    """Journal before completion. A crash after acceptance is recovered via /accepted."""
    if enabled(worker):
        async with _lock(worker, workdir.name):
            job = _job(workdir, task, native)
            completion = completion or {}
            result = completion.get("result") or {}
            if job["native_ids"] or completion.get("native_session_id") or task.get("session_restore"):
                job["expected"] = "session"
            elif task.get("attachments") or task.get("previous_outputs") or task.get("history_attachment_ids"):
                job["expected"] = "input"
            elif (completion.get("output_manifest") or completion.get("missing") or completion.get("recovery")
                  or result.get("outputs") or result.get("outputs_delivery") or result.get("outputs_incomplete")):
                job["expected"] = "output"
            elif (checkout and completion.get("status") == "succeeded" and not completion.get("error_code")
                  and task.get("attachments") == [] and not task.get("dirty_checkout")):
                proof = cloud_git.receipt(task, result, checkout.get("source"))
                if proof:
                    job["git_candidate"] = [proof, checkout.get("metadata")]
            if upstream and job["generation"] and job["project"]:
                job["upstream"] = upstream
                job["upstream_digest"] = _upstream_digest(job)
            await asyncio.to_thread(_record, worker, job, staging=True)
            task["_cloud_staged"] = True


async def after_task(worker, workdir: Path, task: dict, native: Optional[str] = None,
                     accepted: bool = True) -> bool:
    if not enabled(worker):
        return False
    if not accepted:
        return True
    async with _lock(worker, workdir.name):
        await asyncio.to_thread(_record, worker, _job(workdir, task, native, accepted=True),
                                confirm_only=task.get("_cloud_staged", False),
                                cleanup_only=managed_task(worker, workdir.name))
    wake(worker)
    return True


def wake(worker) -> None:
    worker.__dict__.setdefault("_cloud_wake", asyncio.Event()).set()


async def ensure_ready(worker, path: Path, task_id: Optional[str] = None, project: Optional[str] = None,
                       session_key: Optional[str] = None, native: Optional[str] = None,
                       timeout: Optional[float] = None) -> tuple[bool, str]:
    if not active(worker):
        return False, _state(worker)["state"]
    if not path.is_dir() or not cleanup.inside(Path(worker.work_root), path):
        return False, "missing"
    if path.name in getattr(worker, "busy_dirs", ()):
        return False, "running"
    if task_id and not load_state(worker, path.name):
        # Legacy cleanup can adopt an untracked directory, but must not reconstruct
        # a missing journal for a snapshot that the server already expects.
        try:
            fetched = await _fetch(worker, {"id": task_id})
        except (CloudRestoreError, AttributeError):
            fetched = None
        if fetched is None:
            return False, "CLOUD_SOURCE_UNVERIFIED"
        objects, _ = fetched
        for obj in objects:
            # Only unambiguous snapshots of earlier turns are safe to ignore.
            if not isinstance(obj, dict) or ("pending_local" in obj and "task" in obj):
                return False, "CLOUD_SOURCE_UNVERIFIED"
            owner = obj.get("pending_local", obj.get("task"))
            if not isinstance(owner, str) or not re.fullmatch(r"t_[0-9a-f]{16}", owner) or owner == task_id:
                return False, "CLOUD_SOURCE_UNVERIFIED"
    async with _lock(worker, path.name):
        state = load_state(worker, path.name)
        if state and state.get("workdir") != str(path):
            return False, "different_directory"
        if not state:
            if not task_id:
                return False, "unknown_task"
            if path.parent.parent.name == "projects":
                project = path.parent.name
            state = _job(path, {"id": task_id, "project": project}, native)
            if _busy(worker, state) or _preparing(worker, state):
                return False, "running"
            await asyncio.to_thread(_record, worker, state)
    if state.get("released"):
        return False, "released"
    # A quota change or reconnected network may unblock an explicit
    # upload at once. Avoid hot-looping an expensive failed Git inventory.
    front = _front(state)
    if timeout and front.get("blocked") in ("CLOUD_SOURCE_UNVERIFIED", "CLOUD_GIT_BASE_UNVERIFIED",
                                            "CLOUD_GIT_UNVERIFIED") and _deferred(front):
        return False, front["blocked"]
    if front.get("build_blocked") and _deferred(front):
        return False, front["build_blocked"]
    try:
        job = upload_task(worker, path.name)
        state = await (asyncio.wait_for(job, timeout) if timeout else job)
    except asyncio.TimeoutError:
        return False, "timeout"
    except OSError as e:
        return False, "ENOSPC" if clean_policy.disk_full(e) else type(e).__name__
    except Exception as e:
        return False, type(e).__name__
    if state.get("ready"):
        return True, ""
    return False, state.get("blocked") or "pending"


def _open_guard(worker, path, policy) -> Optional[str]:
    try:
        return "running" if opened(path, strict=True, state_dir=cleanup.task_state_dir(worker, policy)) else None
    except Keep as exc:
        # Background releases may have no sweep report. Only log the fixed diagnostic, never a session path.
        policy.note(exc.code, exc.detail)
        logging.warning("Cloud release withheld (%s): %s", exc.code, exc.detail or "无法确认文件占用")
        return exc.code


def _release_guards(worker, path: Path, policy, in_cleaning: bool = False) -> Optional[str]:
    if not path.is_dir() or not cleanup.inside(Path(worker.work_root), path):
        return "unsafe_path"
    if path.name in getattr(worker, "busy_dirs", ()) or (
            not in_cleaning and path.name in getattr(worker, "cleaning", ())):
        return "running"
    from worker.clean_policy import snapshot_pending
    if path in policy.in_use:
        return "running"
    if policy.dry_run or policy.protected(path):
        return "protected"
    if snapshot_pending(policy.work, path):
        return "snapshot_pending"
    try:
        cleanup.strip_guard(policy, path)
        return _open_guard(worker, path, policy)
    except Keep as exc:
        return exc.code
    except Exception:
        return "unknown"


def _published(worker, state):
    return all(job.get("ready") and not job.get("build_blocked")
               and not _busy(worker, job) and not _preparing(worker, job)
               and job["project"] == state["project"] and job["workdir"] == state["workdir"]
               and job.get("items") and all(it.get("status") == "ready" and it.get("id") for it in job["items"])
               for job in [*state.get("history", ()), state])


def _release_scope(worker, path):
    from worker import task_preserve
    return not machine_type.tasks_only(worker) or task_preserve.managed(Path(worker.work_root), path)


def release_dir(worker, path: Path, policy=None, in_cleaning: bool = False) -> bool:
    """Blocking final step. Revalidate even if a concurrent sweep or a newer turn replaced the journal."""
    if not _release_scope(worker, path):
        return False
    policy = policy or cleanup.Policy(Path(worker.work_root), getattr(worker, "busy_dirs", ()))
    state = load_state(worker, path.name)
    if (policy.dry_run or not active(worker) or not state or not state.get("ready") or state.get("released")
            or state.get("workdir") != str(path) or not state.get("inventory")
            or not _published(worker, state) or not cleanup.inside(policy.work, path)):
        return False
    try:
        stay = set(map(Path, state["stay"])) | cleanup.withhold(policy, path).stay
        # Even a complete archive cannot vouch for a commit whose branch and
        # reflog were both removed before packaging. Check older journals too.
        from worker import cloud_cleanup
        try:
            cloud_cleanup.check_snapshot_history(path / "repo")
        except Keep as exc:
            policy.why = exc.code
            return False
        except (*clean_policy.ERRORS, salvage.GitError):
            policy.why = "unverifiable"
            return False
        if not _current(state):
            if state.get("releasing"):
                # Recovery after a partial unlink. Keep the committed snapshot
                # authoritative and leave the remaining local files untouched.
                state.update(released=True, releasing=False, blocked="INTERRUPTED_RELEASE")
            elif state.get("frozen"):
                return False  # Never rebuild this turn from a successor's worktree.
            else:
                state.update(ready=False, inventory=None, blocked="CHANGED")
            _assert_owner(worker, state)
            save_state(worker, state)
            return False
        from worker import task_preserve
        if cleanup.TASK.fullmatch(path.name) and task_preserve.has_business_data(path, snapshot=True):
            policy.why = "outputs_not_uploaded"
            return False
        if reason := _release_guards(worker, path, policy, in_cleaning):
            policy.why = reason
            return False
        _assert_owner(worker, state)
        state["releasing"] = True
        try:
            save_state(worker, state)
        except OSError as exc:
            if not clean_policy.disk_full(exc):
                raise
            # A fully published snapshot is already durable. On a full disk,
            # save the final receipt after freeing the local copy.
        _assert_owner(worker, state)
        if not _published(worker, state):
            return False
        if stay:
            evict.release_around(path, stay)
        else:
            evict.release(path)
        state.update(deleted_at=time.time(), released=True, releasing=False)
        save_state(worker, state)
        # Native files live outside workdir. Remove only files in this exact snapshot,
        # never the whole projects/ or sessions/ directory, never a changed file.
        for f in state["session_files"]:
            target = Path(f["abs"])
            if (_busy(worker, state) or policy.protected(target)
                    or not any(cleanup.inside(root, target) for root in (
                        session_usage.claude_home() / "projects", exec_model_report.codex_home() / "sessions"))
                    or not target.is_file() or _open_guard(worker, target, policy)):
                continue
            if (_sha256_file(target) == f["sha256"] and not _busy(worker, state)
                    and machine_type.active(worker) and sys.platform != "darwin"):
                cleanup_audit.unlink(target, "uploaded")
        return True
    except Exception:
        return bool(state.get("released"))


async def release_verified(worker, path, policy=None, *, respect_keep=False):
    """Reserve the directory in the lease loop, then recheck the committed snapshot with the scheduler."""
    if not _release_scope(worker, path) or not active(worker) or path.name in worker.cleaning or path.name in worker.busy_dirs:
        return False
    worker.cleaning[path.name] = asyncio.Event()
    try:
        async with _lock(worker, path.name):
            state = load_state(worker, path.name)
            if not state or state.get("released") or not _published(worker, state):
                return False
            if (respect_keep and time.time() - state["finished_at"] < keep_seconds()
                    and shutil.disk_usage(worker.work_root).free >= low_free_bytes()):
                return False
            for job in [*state.get("history", ()), state]:
                await _publish(worker, job, check=True, owner=state)
            # The publish check covers session keys. Also protect direct queued
            # continuations and project sessions, including on the background path.
            if hasattr(worker, "task_status") and cleanup.TASK.fullmatch(path.name):
                from worker import cloud_cleanup
                policy = policy or cleanup.Policy(worker.work_root, worker.busy_dirs)
                if reason := cloud_cleanup.hold_reason(await cloud_cleanup.status(worker, policy, path)):
                    policy.why = reason
                    return False
            return await _upload_write(release_dir, worker, path, policy, True)
    except (CloudRefused, httpx.HTTPError, OSError):
        return False
    finally:
        worker.cleaning.pop(path.name).set()


@contextmanager
def _release_round(worker):
    policy = cleanup.Policy(Path(worker.work_root), worker.busy_dirs)
    # Also honor the last interrupted manual/automatic sweep in the background.
    policy.cursor = pace.Cursor(policy.work, "background")
    policy.verify_rescue = True
    policy.memory = worker.__dict__.setdefault("_cloud_memory", policy.memory)
    if getattr(worker, "state_dir", None):
        policy.sizes.storage = Path(worker.state_dir) / "storage.json"
    policy.log = logging.info
    token = clean_policy.CURRENT.set(policy)
    clock = pace.CURRENT.get() or pace.Pace(busy=lambda: bool(getattr(worker, "running", {})))
    if not pace.CURRENT.get():
        policy.deadline = clock.begin_round(evict.round_seconds())
    timer = pace.CURRENT.set(clock)
    try:
        yield policy
    except pace.TimeUp:
        policy.timed_out = True  # confirmed pieces survive for the next scheduled sweep
    finally:
        if getattr(policy, "release_queue", False) and not getattr(worker, "cleanup_policy", None):
            pending = [*policy.unseen, *policy.missed]
            policy.cursor.row["pending"] = pending
            policy.cursor.save(finished=not pending)
            policy.sizes.save()
        pace.CURRENT.reset(timer)
        clean_policy.CURRENT.reset(token)


async def _release_completed(worker, path, policy):
    if not _release_scope(worker, path):
        return False
    if hasattr(worker, "task_status") and cleanup.TASK.fullmatch(path.name):
        from worker import cloud_cleanup
        low = await asyncio.to_thread(cloud_cleanup.pressure, policy.work)
        return not await cloud_cleanup.reclaim(worker, policy, path, None, low=low)
    return await release_verified(worker, path, policy)


async def _ordered_releases(worker, policy, paths, *, full):
    """A journal-only pass cannot erase previously unvisited, unjournaled work."""
    from worker import cloud_cleanup, task_preserve
    if machine_type.tasks_only(worker):
        paths = [p for p in paths if task_preserve.managed(policy.work, p)]
    paths = await pace.run(cloud_cleanup.release_order, worker, policy, list(dict.fromkeys(paths)))
    policy.missed.update((policy.rel(p), "delete") for p in paths if cleanup.TASK.fullmatch(p.name))
    policy.unseen = [] if full else [key for key in policy.cursor.ranks if key not in policy.missed]
    policy.release_queue = True
    return paths


async def maybe_release(worker, *, force_low: bool = True) -> int:
    if not active(worker) or getattr(worker, "cleanup_policy", None):
        return 0
    removed = 0
    with _release_round(worker) as policy:
        states = await asyncio.to_thread(all_states, worker)
        eligible = {Path(state["workdir"]): state["finished_at"] for state in states
                    if not state.get("released") and state.get("ready") and not _busy(worker, state)}
        for path in await _ordered_releases(worker, policy, eligible, full=False):
            if policy.overdue() or getattr(worker, "cleanup_policy", None):
                break
            key = policy.rel(path)
            if (time.time() - eligible[path] < keep_seconds()
                    and not (force_low and shutil.disk_usage(worker.work_root).free < low_free_bytes())):
                policy.missed.pop(key, None)
                continue
            try:
                if await _release_completed(worker, path, policy):
                    removed += 1
            except pace.TimeUp:
                policy.cursor.cut(key)
                raise
            policy.missed.pop(key, None)
    return removed


async def low_space_sweep(worker) -> int:
    """Retire finished task journals at any disk level. Under pressure also find unjournaled tasks."""
    from worker import cloud_cleanup, task_preserve
    if not active(worker) or getattr(worker, "cleanup_policy", None):
        return 0
    low = shutil.disk_usage(worker.work_root).free < low_free_bytes()
    scheduled = hasattr(worker, "task_status")
    if not low and not scheduled:
        return 0
    removed = 0
    with _release_round(worker) as policy:
        states = await asyncio.to_thread(all_states, worker)
        paths = [Path(s["workdir"]) for s in states if not s.get("released") and not _busy(worker, s)
                 and not _preparing(worker, s) and s["dir"] not in worker.cleaning
                 and (low or managed_task(worker, s["dir"]))]
        if scheduled:
            if low:
                paths.extend(await pace.run(cleanup.candidates, policy.work))
            paths = [p for p in paths if not task_preserve.reserved(worker, p.name) and p.name not in worker.cleaning
                     and (not cleanup.TASK.fullmatch(p.name) or task_preserve.managed(policy.work, p))]
        paths = await _ordered_releases(worker, policy, paths, full=low and scheduled)
        for start in range(0, len(paths), 250):
            if policy.overdue() or getattr(worker, "cleanup_policy", None):
                break
            batch = paths[start:start + 250]
            tasks = [p for p in batch if scheduled and cleanup.TASK.fullmatch(p.name)]
            known = {}
            if tasks:
                answer = await worker.task_status(policy, tasks)
                known.update((answer or {}).get("tasks") or {})
                for tid in (answer or {}).get("unknown") or ():
                    known.setdefault(tid, task_preserve.orphan())
            # Release this batch before requesting the next. Its tail is already queued.
            for path in batch:
                if policy.overdue() or getattr(worker, "cleanup_policy", None):
                    break
                key = policy.rel(path)
                low = shutil.disk_usage(worker.work_root).free < low_free_bytes()
                if (not low and not managed_task(worker, path.name)) or not path.is_dir():
                    policy.missed.pop(key, None)
                    continue
                if scheduled and cleanup.TASK.fullmatch(path.name):
                    facts = known.get(cleanup.task_id_of(path.name))
                    if cloud_cleanup.hold_reason(facts):
                        policy.missed.pop(key, None)
                        continue
                    policy.cursor.at(key)
                    try:
                        code = await cloud_cleanup.reclaim(worker, policy, path, facts, low=low)
                    except pace.TimeUp:
                        policy.cursor.cut(key)
                        raise
                    if code != "not_reached":
                        policy.missed.pop(key, None)
                    if not code:
                        removed += 1
                else:
                    job = load_state(worker, path.name)
                    try:
                        if (job and (await ensure_ready(worker, path, job["task"]))[0]
                                and await release_verified(worker, path, policy)):
                            removed += 1
                    except OSError as exc:
                        if not clean_policy.disk_full(exc):
                            raise
                        worker._cloud_full = True
                    policy.missed.pop(key, None)
    return removed


# ---- retrieval before start

def _encode_cwd(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _target_path(home: Path, workdir: Path, obj: dict) -> Optional[Path]:
    rel = obj.get("path")
    if not isinstance(rel, str) or "\\" in rel or "\x00" in rel:
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..", ".git") for p in parts):
        return None
    category = obj.get("category")
    base = workdir
    if category == "session":
        if (parts[:2] == [".claude", "projects"] and len(parts) >= 4
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}(?:\.jsonl)?", parts[3])
                and (len(parts) > 4 or parts[3].endswith(".jsonl"))):
            base = session_usage.claude_home()
            parts = ["projects", _encode_cwd(workdir), *parts[3:]]
        elif (parts[:2] == [".codex", "sessions"] and len(parts) == 6
              and re.fullmatch(r"rollout-[\w.-]+\.jsonl", parts[-1])):
            base = exec_model_report.codex_home()
            parts = parts[1:]
        else:
            return None
        if _sensitive("/".join(parts[2:]), None):
            return None
    elif category in ("output", "attachment", "salvage"):
        if parts[0] != {"output": "outputs", "attachment": "attachments", "salvage": "salvage"}[category]:
            return None
    elif category != "other" or parts[0] in SKIP_TOP:
        return None
    if category != "session" and _sensitive(rel, None):
        return None
    target = base.joinpath(*parts)
    if base.is_symlink() or target.is_symlink() or not cleanup.inside(base, target):
        return None
    return target


def _member_local(target: Path, member: dict) -> bool:
    try:
        st = target.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size != member["size"]:
        return False
    try:
        return _sha256_file(target) == member["sha256"]
    except OSError:
        return False


def _place(target, chunks, size, sha256):
    """Verify before atomic replacement. Never follow a predictable pre-created temporary link."""
    target.parent.mkdir(parents=True, exist_ok=True)
    h, got = hashlib.sha256(), 0
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".cloud-tmp-", delete=False) as tmp:
        try:
            for chunk in chunks:
                got += len(chunk)
                if got > size:
                    raise CloudRestoreError("下载文件超过声明大小")
                tmp.write(chunk)
                h.update(chunk)
            if got != size:
                raise CloudRestoreError(f"大小不符（{got} != {size}）")
            if h.hexdigest() != sha256:
                raise CloudRestoreError("校验值不符")
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _download_to(url, target, size, sha256, *, transfer=None):
    try:
        with httpx.stream("GET", url, headers={"accept-encoding": "identity"}, timeout=300) as r:
            if r.status_code != 200:
                raise CloudRestoreError(f"下载失败（HTTP {r.status_code}）")
            chunks = r.iter_bytes(CHUNK)
            if transfer:
                transfer.stop()
            _place(target, transfer.reads(chunks) if transfer else chunks, size, sha256)
    except httpx.HTTPError as exc:
        raise CloudRestoreError(f"下载失败（网络：{type(exc).__name__}）") from None
    except OSError as exc:
        raise CloudRestoreError(f"写入失败（{type(exc).__name__}）") from None


def _restore_object_blocking(worker, obj, workdir, home, local, download=None):
    if not cleanup.inside(Path(worker.work_root), workdir):
        raise CloudRestoreError("工作目录不安全")
    packed = obj.get("members")
    missing, written = [], 0
    for m in packed or [obj]:
        if m["category"] != obj["category"]:
            raise CloudRestoreError("清单类别不一致")
        target = _target_path(home, workdir, m)
        if target is None:
            raise CloudRestoreError("路径不安全")
        if _member_local(target, m):
            continue
        if m["category"] == "session" and target.exists():
            raise CloudRestoreError("会话记录与云端版本冲突，已保留本机记录")
        source = local.get(obj["task"])
        if source and cleanup.inside(Path(worker.work_root), source):
            other = _target_path(home, source, m)
            if other and other != target and _member_local(other, m):
                with other.open("rb") as src:
                    _place(target, iter(lambda: src.read(CHUNK), b""), m["size"], m["sha256"])
                written += 1
                continue
        missing.append((m, target))
    if not missing:
        return written
    def fetch(destination):
        if "url" in obj:
            (download or _download_to)(obj["url"], destination, obj["size"], obj["sha256"])
        else:
            with obj["local_file"].open("rb") as src:
                _place(destination, iter(lambda: src.read(CHUNK), b""), obj["size"], obj["sha256"])
    if not packed:
        fetch(missing[0][1])
        return 1
    with tempfile.TemporaryDirectory(dir=state_dir(worker)) as tmpdir:
        if "local_file" in obj:
            pack = obj["local_file"]
            if not cleanup.inside(state_dir(worker), pack) or not _member_local(pack, obj):
                raise CloudRestoreError("上轮本机归档包校验失败")
        else:
            pack = Path(tmpdir) / "data.zip"
            fetch(pack)
        try:
            with zipfile.ZipFile(pack) as z:
                for m, target in missing:
                    with z.open(m["path"]) as src:
                        _place(target, iter(lambda: src.read(CHUNK), b""), m["size"], m["sha256"])
                    written += 1
        except (KeyError, zipfile.BadZipFile):
            raise CloudRestoreError("压缩包损坏或缺少文件") from None
    return written


def _latest(objects, boundaries=()):
    # Ancestors are ordered oldest first. Apply only the newest copy of each logical path.
    seen = set()
    historical = False
    tip = None
    for obj in reversed(objects):
        if obj["category"] == cloud_git.CATEGORY:
            # Keep every proof. Older lines must verify against their own last
            # delivery. Only the current line must be reachable from HEAD.
            if historical or obj.get("explicit_base") is not None:
                tip = tip or obj["git"]["commit"]
            yield obj | {"history_tip": tip}
        else:
            selected = []
            for m in obj.get("members") or [obj]:
                key = (m["category"], m["path"])
                if key not in seen:
                    seen.add(key)
                    selected.append(m)
            if selected:
                yield obj | {"members": selected} if obj.get("members") else obj
        # The turn that selected the new start belongs to the newer line, even
        # when its snapshot holds files instead of a Git receipt.
        if obj.get("task") in boundaries:
            historical, tip = True, None


def recover_git(workdir, *, apply_worktree):
    """Expose all saved tips without changing the assigned branch or bypassing checkout scope."""
    repo = workdir / "repo"
    bundle = workdir / "salvage" / SALVAGE_NAME
    if not cleanup.inside(workdir, bundle) or not cleanup.inside(workdir, repo / ".git"):
        raise CloudRestoreError("保全包路径不安全")
    step = "核验保全包和基础提交"
    try:
        salvage.run(repo, "bundle", "verify", str(bundle))
        step = "解包保全提交"
        refs = salvage.run(repo, "bundle", "unbundle", str(bundle)).splitlines()
        heads = []
        step = "写入保全引用"
        for line in refs:
            oid, _, name = line.partition(" ")
            if not (re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid)
                    and re.fullmatch(r"refs/heads/rescue(?:-[0-9]+)?", name)):
                raise CloudRestoreError("保全包引用无效")
            salvage.run(repo, "update-ref", "refs/cloud-space/" + oid, oid)
            heads.append(oid)
        if not heads:
            raise CloudRestoreError("保全包没有可恢复的提交")
        # Restore an uncommitted snapshot only onto its exact clean base. Other
        # saved commits are available by ref, including divergent, unpublished lines.
        step = "检查保全提交的基线"
        if apply_worktree and len(heads) == 1 and not salvage.changed(repo):
            head = heads[0]
            message = salvage.run(repo, "log", "-1", "--format=%s", head)
            parent = salvage.run(repo, "log", "-1", "--format=%P", head)
            if (message == "agent-runtime: uncommitted work left in the task directory"
                    and parent and parent == salvage.head(repo)):
                step = "还原未提交的工作树改动"
                # A copied or freshly materialized index may still have the old stat cache.
                salvage.run(repo, "update-index", "--refresh")
                salvage.run(repo, "read-tree", "-m", "-u", parent, head)
                salvage.run(repo, "read-tree", parent)
                return True
        return False
    except (salvage.GitError, Keep, OSError):
        raise CloudRestoreError(f"Git {step}失败") from None


def _should_restore(task: dict) -> bool:
    if task.get(cloud_git.CONTINUATION) == "clean":
        return False
    return bool(task.get("continued_from") or task.get("session_restore") or task.get("resume_commit")
                or task.get("workbench_continuation") or task.get("native_session_id") or task.get("session_key")
                or (task.get("attempt") or 0) > 1 or task.get("handoff"))


class RestoreDenied(CloudRestoreError):
    """A rejected lease or scope cannot be retried without its permission checks."""


class CleanRestart(Exception):
    """An apply failed after writing to a new directory, before launching the executor."""


class _NotReady(CloudRestoreError):
    pass


class _RemotePending(CloudRestoreError):
    def __init__(self, tasks):
        super().__init__(SNAPSHOT_PENDING)
        self.tasks = tasks


class RestoreInterrupted(Exception):
    """Lease loss, an explicit stop or worker shutdown, not a restore failure."""


class _Transfer:
    """One object. Stop charging GET while _place consumes a chunk."""

    def __init__(self):
        self.elapsed = None  # (completed GET seconds, running since) once a GET starts
        self.mirror_backoffs = 0
        self.mirror_seconds = 0.0

    @contextmanager
    def mirror_wait(self):
        self.mirror_backoffs += 1
        since = time.monotonic()
        try:
            yield
        finally:
            self.mirror_seconds += time.monotonic() - since

    def stop(self):
        seconds, since = self.elapsed
        if since is not None:
            self.elapsed = (seconds + (time.monotonic() - since), None)

    def download(self, url, target, size, sha256):
        self.elapsed = (0.0, time.monotonic())
        try:
            _download_to(url, target, size, sha256, transfer=self)
        finally:
            self.stop()

    def reads(self, chunks):
        self.elapsed = (self.elapsed[0], time.monotonic())
        try:
            for chunk in chunks:
                self.stop()
                yield chunk
                self.elapsed = (self.elapsed[0], time.monotonic())
        finally:
            self.stop()


class _RestoreTiming:
    """One lease. Only the event loop aggregates, including partial attempts on failure.

    prepare_wall and restore_wall cover the two calls, excluding the checkout between them.
    remote_wait spans the first explicit pending reply through the next non-pending reply
    or abort, including remote_backoff sleeps and repeat manifest requests. Backoffs count
    sleeps entered and their actual elapsed time, even when interrupted or budget-clipped.
    local_backoff includes ambiguous legacy rechecks. local_snapshot measures attempts
    to validate pending_local entries. local_snapshots counts successful resolutions.
    Per-object *_sum values can overlap under concurrency. download covers only GET
    setup and body reads, including incomplete requests. restore_verify includes pool
    waits, local checks/copies, writes, hashing, unpacking and Git proofs, excluding GET
    and mirror backoff. local_hit is its subset for completed objects served without GET.
    None of these fields are extra steps or should be added to the foreground total.
    """

    def __init__(self):
        self.seconds = dict.fromkeys(("prepare_wall", "restore_wall", "remote_wait", "remote_backoff",
                                      "local_backoff", "mirror_backoff", "manifest", "local_snapshot",
                                      "local_hit_sum", "download_sum", "restore_verify_sum"), 0.0)
        self.counts = dict.fromkeys(("remote_backoffs", "local_backoffs", "mirror_backoffs",
                                     "manifest_requests", "local_snapshots", "local_hits", "get_requests"), 0)
        self.pending_since = None
        self.error_phase = None
        self.outcome = "prepared"

    def snapshot(self):
        return {**self.counts, "outcome": self.outcome, "error_phase": self.error_phase,
                **{key + "_ms": round(seconds * 1000) for key, seconds in self.seconds.items()}}

    @contextmanager
    def span(self, name, counter=None):
        if counter:
            self.counts[counter] += 1
        start = time.monotonic()
        try:
            yield
        finally:
            self.seconds[name] += time.monotonic() - start

    def end_pending(self):
        if self.pending_since is not None:
            self.seconds["remote_wait"] += time.monotonic() - self.pending_since
            self.pending_since = None

    @contextmanager
    def phase(self, name):
        start = time.monotonic()
        self.error_phase = name
        try:
            yield
        except asyncio.CancelledError:
            self.outcome = "cancelled"
            raise
        except RestoreInterrupted:
            self.outcome = "interrupted"
            raise
        except Exception as exc:
            # The restore APIs wrap transport failures. Only classify the type, never serialize it.
            cause = exc.__context__ if isinstance(exc, CloudRestoreError) else exc
            if isinstance(cause, (asyncio.TimeoutError, httpx.TimeoutException)):
                self.outcome = "timeout"
            elif isinstance(cause, (ConnectionError, httpx.TransportError)):
                self.outcome = "network_error"
            else:
                self.outcome = "failed"
            raise
        else:
            self.error_phase = None
            self.outcome = "ok" if name == "restore" else "prepared"
        finally:
            self.end_pending()
            self.seconds[name + "_wall"] += time.monotonic() - start

    @contextmanager
    def object(self):
        transfer = _Transfer()
        start = time.monotonic()
        complete = False
        try:
            yield transfer
            complete = True
        finally:
            # A cancelled executor await can leave the thread running. Take a value
            # snapshot here, so late reads cannot mutate the reported counters.
            elapsed = transfer.elapsed
            download, since = elapsed or (0.0, None)
            end = time.monotonic()
            if since is not None:
                download += end - since
            self.counts["mirror_backoffs"] += transfer.mirror_backoffs
            self.seconds["mirror_backoff"] += transfer.mirror_seconds
            verify = max(0.0, end - start - download - transfer.mirror_seconds)
            self.seconds["restore_verify_sum"] += verify
            if elapsed is not None:
                self.counts["get_requests"] += 1
                self.seconds["download_sum"] += download
            elif complete:
                self.counts["local_hits"] += 1
                self.seconds["local_hit_sum"] += verify


async def _fetch(worker, task) -> Optional[tuple[list, dict]]:
    try:
        body = {"worker_id": worker.worker_id, "task_id": task["id"], "local": True, "complete_only": True}
        if _should_restore(task):
            body["restore_v1"] = {"attempt": task.get("attempt"), "leased_at": task.get("leased_at")}
            if task.get("continued_from") and task.get("native_session_id"):
                body["restore_v1"]["pending_session"] = True
        r = await worker.post("/w/cloud-space/fetch", body)
    except Exception as e:
        raise CloudRestoreError(f"无法联系服务端（{type(e).__name__}）") from None
    if r.status_code in (401, 403):
        raise RestoreDenied("服务端拒绝取回（无权取回前序任务）")
    if r.status_code == 409:
        detail = _error_detail(r)
        code = detail["error_code"]
        if code in ("NOT_YOUR_TASK", "STALE_LEASE", "CLOUD_PROJECT_MISMATCH"):
            raise RestoreDenied(f"服务端拒绝取回（{code}）")
        if code == "CLOUD_SPACE_OFF":
            return None
        if code in cloud_legacy.REFUSALS:
            raise CloudRestoreError(cloud_legacy.REFUSALS[code])
        if code == "CLOUD_SNAPSHOT_PENDING":
            if "pending_remote" not in detail:  # older server: ambiguous, keep only the short recheck
                raise _NotReady(SNAPSHOT_PENDING)
            remote = detail["pending_remote"]
            if (isinstance(remote, list) and remote
                    and all(isinstance(t, str) and t and t != task["id"] for t in remote)):
                raise _RemotePending(remote)
            raise CloudRestoreError(SNAPSHOT_PENDING)
        if code == "CLOUD_SNAPSHOT_EMPTY":
            raise CloudRestoreError("前序云端归档清单为空，缺少可核验的交付证明")
        if code == "CLOUD_GIT_REPOSITORY":
            raise RestoreDenied("续做仓库与前序任务不符（CLOUD_GIT_REPOSITORY）")
        if code == "CLOUD_GIT_UNVERIFIED":
            raise CloudRestoreError("前序 Git 提交证明缺失或与完单记录不符")
        raise CloudRestoreError(f"服务端拒绝取回（{code}）")
    if r.status_code != 200:
        raise CloudRestoreError(f"服务端取回失败（HTTP {r.status_code}）")
    try:
        manifest = r.json()
        objects = manifest["objects"]
        starts = manifest.get("git_starts", {})
        if not isinstance(objects, list) or not isinstance(starts, dict):
            raise ValueError()
    except (KeyError, ValueError, TypeError, AttributeError):
        raise CloudRestoreError("服务端返回无法解析") from None
    return objects, starts


async def _fetch_before(worker, task, delay, deadline, interrupted, *, timing=None, backoff=None):
    """Both backoff and an in-flight HTTP request must yield promptly on stop."""
    async def request():
        if delay:
            with timing.span(backoff, backoff + "s") if timing else nullcontext():
                await asyncio.sleep(min(delay, max(0, deadline - time.monotonic())))
        if interrupted():
            raise RestoreInterrupted()
        if time.monotonic() >= deadline:
            raise asyncio.TimeoutError()
        if timing is None:
            return await _fetch(worker, task)
        with timing.span("manifest", "manifest_requests"):
            return await _fetch(worker, task)

    fetch = asyncio.create_task(request())
    try:
        while not interrupted():
            left = deadline - time.monotonic()
            if left <= 0:
                raise asyncio.TimeoutError()
            if fetch.done():
                return fetch.result()
            # Shutdown is a flag, so check it locally without polling the server.
            await asyncio.wait({fetch}, timeout=min(left, .25))
        raise RestoreInterrupted()
    finally:
        fetch.cancel()
        await asyncio.gather(fetch, return_exceptions=True)


def _pending_failure(job, detail):
    # Use only fixed descriptions and elapsed time. Never expose a path, native ID or provider response.
    notes = []
    finished = job.get("finished_at")
    if isinstance(finished, (float, int)) and math.isfinite(finished) and 0 < finished < time.time() - 60:
        notes.append(f"完单已过 {int((time.time() - finished) / 60)} 分钟")
    cause = {"CLOUD_SPACE_FULL": "云空间不足", "NETWORK": "上传网络故障", "PAUSED": "上传暂停",
             "CLOUD_SPACE_READONLY": "云空间只读"}.get(job.get("blocked"))
    if cause:
        notes.append(cause)
    context = "（" + "，".join(notes) + "）" if notes else ""
    return CloudRestoreError(f"前序归档未发布{context}，{detail}")


def _build_failure(job):
    reason = {"CLOUD_FILES_UNACCOUNTED": "存在无法归档的文件或缺少完整清单",
              "salvage:objects_missing": "Git 对象缺失，无法完整保全提交或变更",
              "salvage:protected": "未发布的 Git 内容可能含凭据，已保留在本机",
              "salvage:UNSAFE_GIT_CONFIG": "Git 配置未通过安全检查",
              "salvage:bundle_too_large": "未发布的 Git 内容超过归档大小限制",
              "salvage:unpushed_kept": "Git 提交历史无法完整核验",
              "salvage:git_error": "Git 读取或打包失败",
              "salvage:salvage_deferred": "Git 打包时间或临时空间不足",
              "CLOUD_GIT_UNVERIFIED": "仓库、提交或工作区与推送证明不符"}.get(
                  job.get("build_blocked"), "无法完整保全 Git 提交或变更")
    if _retryable_local(job):
        reason += "，已保留工作区，后台将重试归档"
    return "前序本机归档受阻，" + reason


def _local_items(job, obj):
    items = [item | {"task": job["task"], "generation": job["generation"], "local_file": Path(item["abs"])}
             for item in job["items"]]
    for item in items:
        if item["category"] == cloud_git.CATEGORY:
            item.update(git=obj.get("git"), explicit_base=obj.get("explicit_base"))
    return items


async def _local_before(worker, task, workdir, obj, name, readers, deadline):
    scan = _local_snapshot(worker, task, workdir, obj, name, readers, deadline=deadline)
    if task.get(cloud_git.CONTINUATION) != "restore":
        return await scan
    # A scan already writing a private pack must finish under its own source lock. After the
    # deadline the fresh checkout never consumes that result, nor does it wait for the scan.
    pending = worker.__dict__.setdefault("_cloud_scans", set())

    def finished(future):
        pending.discard(future)
        if not future.cancelled():
            future.exception()

    future = asyncio.create_task(scan)
    pending.add(future)
    future.add_done_callback(finished)
    done, _ = await asyncio.wait({future}, timeout=max(0, deadline - time.monotonic()))
    if not done:
        raise asyncio.TimeoutError()
    return future.result()


async def _local_snapshot(worker, task, workdir, obj, name, readers, *, deadline=None):
    """Resolve exactly the server-selected generation, before the successor mutates anything."""
    lock = _lock(worker, name)
    if lock.locked() or name in getattr(worker, "cleaning", {}):
        raise _NotReady("前序目录仍在归档或清理")
    async with lock:
        head = await asyncio.to_thread(load_state, worker, name)
        if not head or head.get("released") or head.get("releasing"):
            if "legacy" in obj:
                raise CloudRestoreError("旧轮本机副本已释放或归属不明")
            raise CloudRestoreError("前序归档尚未发布，本机副本不可用")
        job = next((j for j in [head, *head.get("history", ())] if j["task"] == obj["pending_local"]), None)
        root, source = Path(worker.work_root), Path(head["workdir"])
        if (not job or job["project"] != task.get("project") or head["project"] != job["project"]
                or job["workdir"] != head["workdir"] or source.name != name or not cleanup.inside(root, source)
                or (source.is_relative_to(root / "projects") and source.parent != root / "projects" / job["project"])
                or (workdir.name == name and workdir != source)):
            raise CloudRestoreError("前序归档项目或目录不符")
        if not obj.get("generation") or job.get("generation") != obj["generation"]:
            raise CloudRestoreError("前序归档代次不符")
        if job.get("ready") and "legacy" not in obj:
            raise _NotReady("前序归档发布状态尚未同步")
        if _busy(worker, job) or _busy(worker, head):
            raise _NotReady("前序目录或会话仍在使用")
        # With no snapshot row, only the legacy verifier can explain a blocked copy.
        if "legacy" not in obj:
            if job.get("build_blocked"):
                if job is not head or not _retryable_local(job):
                    raise _pending_failure(job, _build_failure(job))
                if _lock(worker, ("upload", name)).locked() or _reading(worker, job):
                    raise _NotReady("前序归档正在重试")
            if job.get("blocked") in ("CHANGED", "CLOUD_STALE_TASK", "CLOUD_PROJECT_MISMATCH", "CLOUD_GIT_UNVERIFIED"):
                raise _pending_failure(job, "前序归档受阻或文件已变化")
        pool = _pool(worker)
        loop = asyncio.get_running_loop()
        # Freezing a reconstructed index must not turn a lease-specific
        # permission into an ordinary pending_local grant on the next fetch.
        reindexed = job.get("reindexed_session") and job["task"] == task.get("continued_from")
        if reindexed and "pending_proof" not in obj:
            raise CloudRestoreError("无法核验旧轮会话绑定或当前租约")
        if (job.get("items") == [] and task.get("native_session_id")
                and "pending_proof" not in obj and "legacy" not in obj):
            raise CloudRestoreError(cloud_legacy.PENDING_EMPTY)
        if "legacy" in obj or reindexed or ("pending_proof" in obj and job.get("items") == []):
            if job is not head:
                raise CloudRestoreError("本机目录已记入其他轮次")
            # The publisher drops the directory lock across the HTTP request.
            # Do not replace an empty index while its publication is in flight.
            if "pending_proof" in obj and _lock(worker, ("upload", name)).locked():
                raise _NotReady("前序归档正在发布")
            await _archive_work(pool, cloud_legacy.verify, worker, task, workdir, obj, job, deadline=deadline)
            if _busy(worker, job):
                raise _NotReady("前序目录或会话仍在使用")
            readers.add(name)
            await asyncio.to_thread(save_state, worker, head)
            return _local_items(job, obj)
        try:
            frozen = job.get("frozen")
            if frozen:
                if not await loop.run_in_executor(pool, _frozen_current, worker, job):
                    raise CloudRestoreError("前序本机归档副本残缺或已变化")
            else:
                if job is not head:
                    raise CloudRestoreError("前序历史清单未保全")
                if not source.is_dir():
                    raise CloudRestoreError("原工作目录已清理或不存在，缺少独立副本")
                detach = workdir.name == name or task.get("native_session_id") in job["native_ids"]
                await _archive_work(pool, _verify_local, worker, job, detach, deadline=deadline)
            if "pending_proof" in obj:
                # A frozen bundle may predate the grant and omit the session or an input.
                await loop.run_in_executor(pool, cloud_legacy.require_files, worker, task, workdir,
                                           obj["pending_proof"], job)
                await loop.run_in_executor(pool, cloud_legacy.verify_frozen, worker, job)
            if _busy(worker, job):
                raise _NotReady("前序目录或会话仍在使用")
            if not frozen:
                await asyncio.to_thread(save_state, worker, head)
        except _NotReady:
            raise
        except CloudRefused as exc:
            if exc.code == "CLOUD_SOURCE_UNVERIFIED" and exc.detail in GIT_CHECKS:
                raise _pending_failure(job, f"Git 来源核验失败，无法确认{GIT_CHECKS[exc.detail]}（{exc.detail}）") from None
            reason = {"CLOUD_SOURCE_UNVERIFIED": "缺少完单时的文件清单，无法核验原目录",
                      "CLOUD_GIT_BASE_UNVERIFIED": "前序本机归档为空，缺少可核验的上游基线或推送证明",
                      "CLOUD_GIT_UNVERIFIED": "前序归档受阻，无法核验推送证明",
                      "CLOUD_SOURCE_CHANGED": "原目录或会话与完单时不符，可能已复用或清理",
                      "CLOUD_SOURCE_MISSING": "原目录已清理或不存在"}.get(exc.code, f"本机归档失败（{exc.code}）")
            if exc.detail in FINISH_CHECKS or exc.detail in GIT_CHECKS:
                reason += f"（{exc.detail}）"
            raise _pending_failure(job, reason) from None
        except FileNotFoundError:
            raise _pending_failure(job, "本机归档文件缺失，无法核验完整副本") from None
        except CloudRestoreError as exc:
            if exc.reason == cloud_legacy.PENDING_EMPTY or "pending_proof" in obj:
                raise
            raise _pending_failure(job, exc.reason) from None
        readers.add(name)
        return _local_items(job, obj)


def _explicit_base(task, obj):
    # Only the authenticated fetch response can attest an explicit choice.
    choice = obj.get("explicit_base")
    if choice is None:
        return False
    if (task.get("start_from") is not None or not task.get("base_ref")
            or choice != dict(task=task["id"], parent=task["continued_from"], ref=task["base_ref"])):
        raise CloudRestoreError("前序 Git 提交与显式续做起点不符")
    return True


def _check_receipts(task, objects, starts=()):
    parent = task.get("continued_from")
    previous = None
    boundaries = set()
    for obj in objects:
        # Bind each choice to its position in the authenticated manifest before
        # _latest reverses the order and drops shadowed files.
        tid = obj["task"]
        if tid != previous and tid in starts:
            choice = starts[tid]
            if (not previous or tid == task["id"] or choice["parent"] != previous
                    or not obj.get("generation") or choice["generation"] != obj["generation"]
                    or not isinstance(choice["ref"], str) or not choice["ref"].strip()):
                raise CloudRestoreError("前序 Git 提交与历史显式起点不符")
            boundaries.add(tid)
        previous = tid
        if obj["category"] != cloud_git.CATEGORY:
            continue
        proof = obj.get("git")
        if (not cloud_git.matches(obj, proof) or not obj.get("generation")
                or proof.get("generation") != obj["generation"] or proof.get("task") != obj["task"]
                or proof.get("project") != task.get("project") or not task.get("repo")
                or proof.get("repository") != cloud_git.digest(task["repo"])
                or not re.fullmatch("[0-9a-f]{40}", proof.get("commit") or "")
                or sum(o["task"] == obj["task"] for o in objects) != 1):
            raise CloudRestoreError("前序 Git 提交证明缺失或与项目、任务、代次或仓库不符")
        if not parent:
            raise CloudRestoreError("缺少直接父单归档，不能用历史 Git 提交代替")
        explicit = _explicit_base(task, obj)
        if obj["task"] == parent:
            if task.get("native_session_id") or task.get("session_restore") or task.get("previous_outputs"):
                raise CloudRestoreError("前序仅有 Git 提交，缺少要求恢复的会话或文件")
            if explicit:
                continue
            start, base = task.get("start_from"), task.get("base_ref")
            inherited = {"task": parent, "commit": proof["commit"]}
            if base == proof["commit"] and start in (None, inherited):
                continue
            if (start != inherited or task.get("published_checkpoint") is not True
                    or not re.fullmatch("[0-9a-f]{40}", base or "")):
                raise CloudRestoreError("前序 Git 提交与续做起点不符")

    if starts and (boundaries != starts.keys() or previous != parent):
        raise CloudRestoreError("缺少显式续做起点的历史归档")
    return boundaries


async def _confirm_published(worker, state, objects):
    # A publish reply can be lost. The fetched object IDs must cover this entire job,
    # and /accepted must still agree on its project and generation.
    remote = {o["id"]: o for o in objects if o.get("task") == state["task"]}
    if (not remote or not state.get("generation") or not state.get("items")
            or len(state["items"]) != len(remote) or set(remote) != {it["id"] for it in state["items"]}
            or any(it["status"] != "ready" or _identity(remote[it["id"]]) != _identity(it)
                   or remote[it["id"]].get("members") != it.get("members") for it in state["items"])):
        raise CloudRestoreError("前序本机归档与服务端清单不符")
    await _accepted(worker, state)
    lock = _lock(worker, state["dir"])
    if lock.locked():
        raise _NotReady("前序归档正在发布")
    async with lock:
        _assert_owner(worker, state)
        await _mark_published(worker, state)


async def prepare_restore(worker, task, workdir, *, ctx=None, interrupted=None, emit=None):
    if not _should_restore(task) or not enabled(worker):
        return [], {}
    if getattr(ctx, "timing", None) is None:
        return await _prepare_restore(worker, task, workdir, ctx, interrupted, emit, None)
    timing = ctx.timing.cloud_restore = _RestoreTiming()
    with timing.phase("prepare"):
        return await _prepare_restore(worker, task, workdir, ctx, interrupted, emit, timing)


async def _prepare_restore(worker, task, workdir, ctx, interrupted, emit, timing):
    if not readable(worker):
        raise CloudRestoreError("云空间已关闭")

    def stopped():
        return getattr(worker, "stopping", False) or (interrupted is not None and interrupted())

    readers = worker.__dict__.setdefault("_cloud_readers", {})[task["id"]] = set()
    ctx = ctx or prep.Ctx()
    started = time.monotonic()
    left = ctx.left()
    cap = min(CONTINUATION_WAIT_S, REMOTE_WAIT_S) if task.get(cloud_git.CONTINUATION) else REMOTE_WAIT_S
    budget = min(cap, left) if left is not None else cap
    deadline = remote_deadline = started + budget
    local_delays = iter(RESTORE_RECHECK)
    remote_delays = iter(REMOTE_RECHECK)
    required = set()
    delay = None
    backoff = None
    while True:
        try:
            fetched = await _fetch_before(worker, task, delay, deadline, stopped, timing=timing, backoff=backoff)
            if timing:
                timing.end_pending()
            if fetched is None and (delay is not None or task.get("continued_from")):
                raise CloudRestoreError("服务端拒绝取回（CLOUD_SPACE_OFF）")
            if (workdir.name in getattr(worker, "busy_dirs", ())
                    or task.get("native_session_id") in getattr(worker, "_cloud_busy_sessions", ())):
                raise _NotReady("前序目录或会话仍在使用")
            if fetched is None:
                return [], {}
            objects, starts = fetched
            if not objects and (task.get("continued_from") or task.get("native_session_id")):
                raise CloudRestoreError("前序云端归档清单为空")
            # Older servers flatten the chain. An ancestor alone cannot
            # establish even the direct predecessor's workspace.
            if task.get("continued_from"):
                required_parent = task["continued_from"]
                if not any(required_parent == (o.get("pending_local") or o.get("task")) for o in objects):
                    raise CloudRestoreError("前序云端归档清单缺失或为空（CLOUD_SNAPSHOT_MISSING）")
            pending = {o["pending_local"] for o in objects if "pending_local" in o}
            for obj in objects:
                if "pending_local" not in obj and (
                        not isinstance(obj.get("url"), str) or not obj.get("id") or not obj.get("task")
                        or obj.get("project") != task.get("project") or obj.get("status") != "ready"):
                    raise CloudRestoreError("取回清单不完整或项目不符")
            # A vanished pending snapshot must not be mistaken for a complete
            # response just because an older ancestor still has published files.
            if required and not required.issubset(o.get("task") for o in objects if "pending_local" not in o):
                raise CloudRestoreError("前序云端归档清单缺失或为空（CLOUD_SNAPSHOT_MISSING）")
            legacy = {o["pending_local"] for o in objects if "legacy" in o or "pending_proof" in o}
            local, jobs = {}, {}
            current = None
            for state in await asyncio.to_thread(all_states, worker):
                same = state["workdir"] == str(workdir)
                if same:
                    current = state["task"]
                if state.get("project") != task.get("project"):
                    if same or state["task"] in pending:
                        raise CloudRestoreError("前序归档项目不符")
                    continue
                if (not state.get("released") and not state.get("ready") and not state.get("frozen")
                        and state["task"] not in pending
                        and (same or task.get("native_session_id") in state["native_ids"])):
                    if pending and not any(o.get("task") == state["task"] for o in objects):
                        if legacy:
                            raise CloudRestoreError("本机目录已记入其他轮次")
                        raise CloudRestoreError("前序归档尚未发布，本机目录已记入其他轮次，无法核验原副本")
                    await _confirm_published(worker, state, objects)
                for job in [*state.get("history", ()), state]:
                    if job["task"] in legacy and (job["task"] in jobs or state.get("released") or state.get("releasing")):
                        raise CloudRestoreError("旧轮本机副本已释放或归属不明")
                    if not state.get("released"):
                        local[job["task"]] = Path(state["workdir"])
                        jobs[job["task"]] = state["dir"]
                    elif job["task"] in pending:
                        raise CloudRestoreError("前序归档尚未发布，本机副本已释放，无法核验完整性")
                    elif (not objects and job.get("items")
                          and job.get("task") in (task.get("id"), task.get("continued_from"))):
                        raise CloudRestoreError("云端缺少已释放任务的清单")
            expanded = []
            for obj in objects:
                if "pending_local" in obj:
                    name = jobs.get(obj["pending_local"])
                    if not name:
                        if "legacy" in obj:
                            raise CloudRestoreError("缺少旧轮本机完单清单")
                        if current and current != obj["pending_local"]:
                            raise CloudRestoreError("前序归档尚未发布，本机目录已记入其他轮次，缺少该轮历史清单")
                        raise CloudRestoreError("前序归档尚未发布，本机缺少该轮清单，无法核验完整副本")
                    with timing.span("local_snapshot") if timing else nullcontext():
                        expanded.extend(await _local_before(worker, task, workdir, obj, name, readers, deadline))
                    if timing:
                        timing.counts["local_snapshots"] += 1
                else:
                    expanded.append(obj)
            boundaries = _check_receipts(task, expanded, starts)
            return list(_latest(expanded, boundaries)), local
        except _RemotePending as exc:
            if timing and timing.pending_since is None:
                timing.pending_since = time.monotonic()
            backoff = "remote_backoff"
            readers.clear()
            if not required:
                seconds = max(0, math.ceil(remote_deadline - time.monotonic()))
                detail = f"等待前序工位发布完整归档（CLOUD_SNAPSHOT_PENDING），本次最多等待 {seconds} 秒"
                ctx.say("云空间取回", detail)
                if emit:
                    await emit("prep", {"stage": "云空间取回", "text": detail})
            required.update(exc.tasks)
            deadline = remote_deadline
            delay = next(remote_delays, REMOTE_RECHECK[-1])
        except (_NotReady, managed_checkout.MirrorBusy) as exc:
            if timing:
                timing.end_pending()
            backoff = "mirror_backoff" if isinstance(exc, managed_checkout.MirrorBusy) else "local_backoff"
            readers.clear()
            delay = next(local_delays, None)
            if isinstance(exc, managed_checkout.MirrorBusy) and (
                    delay is None or time.monotonic() + delay >= deadline):
                raise CloudRestoreError(MIRROR_BUSY) from None
            if delay is None:
                raise
            deadline = min(deadline, time.monotonic() + 4)
        except asyncio.TimeoutError:
            if required and deadline == remote_deadline:
                why = "备料剩余时间已用尽" if left is not None and left <= cap else "已达到归档等待上限"
                raise CloudRestoreError(f"等待前序归档整份发布超时，{why}（CLOUD_SNAPSHOT_PENDING）") from None
            raise CloudRestoreError("前序归档状态复查超时") from None
        except CloudRefused as exc:
            raise CloudRestoreError(f"前序本机归档失败（{exc.code}）") from None
        except httpx.HTTPError:
            raise CloudRestoreError("无法确认前序归档的发布状态") from None
        except (KeyError, TypeError, ValueError, AttributeError, OSError, prep.PrepError):
            raise CloudRestoreError("取回清单或本机副本无法核验") from None


async def restore_for_task(worker, task: dict, workdir: Path) -> dict:
    try:
        plan = await prepare_restore(worker, task, workdir)
        return await restore_prepared(worker, workdir, plan, task=task)
    finally:
        getattr(worker, "_cloud_readers", {}).pop(task["id"], None)


def _read_receipt(worker, obj, download=None):
    # Always consume the sealed bytes, even on a warm machine. No receipt in
    # the agent's tree, and no path, URL or ref taken from the downloaded data.
    with tempfile.TemporaryDirectory(dir=state_dir(worker)) as tmp:
        if "url" in obj:
            path = Path(tmp) / "receipt"
            (download or _download_to)(obj["url"], path, obj["size"], obj["sha256"])
        else:
            path = obj["local_file"]
        if not cleanup.inside(state_dir(worker), path) or not _member_local(path, obj):
            raise CloudRestoreError("前序 Git 提交证明损坏或校验失败")
    return obj["git"]


def _restore_receipt(worker, workdir, task, obj, proof, ctx):
    repo = workdir / "repo"
    root = Path(worker.work_root)
    try:
        if not cleanup.inside(root, repo / ".git") or not (repo / ".git").is_dir():
            raise CloudRestoreError("缺少续做的 Git 工作副本")
        url = prep.recovery_cache(root, task["repo"], config.get("AGENT_RUNTIME_GIT_BASE") or "", repo)
        mirror = prep.borrowed_cache(root, repo, url) if url else None
        if (not mirror or prep._marker(mirror, "ar-prep-source") != proof["source"]
                or ctx.cache_scope and prep._scope(mirror) != ctx.cache_scope):
            raise CloudRestoreError("续做仓库的实际来源与前序 Git 提交证明不符")
        sha = proof["commit"]
        # A reused checkout can have a local HEAD which never reached the
        # worker's mirror. Resolve it from the authorized upstream in that case.
        with managed_checkout.archive_lock(mirror):
            if prep._resolve(mirror, sha + "^{commit}", ctx) != sha:
                fetched, _ = prep._fetch_locked(mirror, url, sha, ctx, False,
                                                strict_filter=bool(task.get("checkout_only")))
                if fetched != sha:
                    raise CloudRestoreError("未能取回前序 Git 提交")
        if salvage.run(repo, "rev-parse", "--verify", sha + "^{commit}") != sha:
            raise CloudRestoreError("未能取回前序 Git 提交")
        if obj["task"] == task["continued_from"]:
            if not _explicit_base(task, obj) and obj["history_tip"] is not None:
                raise CloudRestoreError("前序 Git 提交与续做起点不符")
            # The lease selects HEAD. The receipt identifies the delivery that
            # an inherited checkout (including a later checkpoint) must contain.
            expected = task["base_ref"]
            selected = ctx.resolved_base
            if selected and selected[:3] == (mirror, repo, expected):
                expected = selected[3]
            elif expected != sha:
                # Reused directory: resolve against the authorized mirror, never a local branch.
                with managed_checkout.archive_lock(mirror):
                    expected, _ = prep._fetch_locked(mirror, url, expected, ctx, bool(task.get("branch_repair")),
                                                     strict_filter=bool(task.get("checkout_only")), local_ok=True)
            if salvage.head(repo) != expected:
                raise CloudRestoreError("核验前序 Git 提交时发现工作副本与续做起点不符")
        if not prep.contains(repo, sha, url, ctx, tip=obj["history_tip"]):
            raise CloudRestoreError("续做工作副本未包含前序 Git 提交")
    except (salvage.GitError, prep.PrepError, OSError):
        raise CloudRestoreError("无法核实续做仓库或取回的前序 Git 提交") from None


async def restore_prepared(worker, workdir, plan, *, task=None, ctx=None):
    timings = getattr(ctx, "timing", None)
    if timings is None or (timings.cloud_restore is None and not plan[0]):
        return await _restore_prepared(worker, workdir, plan, task, ctx, None)
    if timings.cloud_restore is None:
        timings.cloud_restore = _RestoreTiming()
    timing = timings.cloud_restore
    with timing.phase("restore"):
        return await _restore_prepared(worker, workdir, plan, task, ctx, timing)


async def _restore_prepared(worker, workdir, plan, task, ctx, timing):
    objects, local = plan
    if not objects:
        return {"restored": 0, "skipped": 0}
    home = Path.home()
    pool = _pool(worker)
    written = skipped = 0
    # Check every Git receipt before placing any file from another turn.
    for obj in sorted(objects, key=lambda o: o["category"] != cloud_git.CATEGORY):
        try:
            with timing.object() if timing else nullcontext() as transfer:
                download = transfer.download if transfer else None
                if obj["category"] == cloud_git.CATEGORY:
                    if not task:
                        raise CloudRestoreError("缺少核验前序 Git 提交的续做任务")
                    ctx = ctx or prep.Ctx()
                    left = ctx.left()
                    deadline = time.monotonic() + left if left is not None else None
                    proof = await _archive_work(pool, _read_receipt, worker, obj, download, deadline=deadline)
                    await _archive_work(pool, _restore_receipt, worker, workdir, task, obj, proof, ctx,
                                        deadline=deadline, retry=True, transfer=transfer)
                    continue
                n = await asyncio.get_running_loop().run_in_executor(
                    pool, _restore_object_blocking, worker, obj, workdir, home, local, download)
        except managed_checkout.MirrorBusy:
            raise CloudRestoreError(MIRROR_BUSY) from None
        except CloudRestoreError:
            raise
        except Exception as e:
            raise CloudRestoreError(f"取回失败（{type(e).__name__}）") from None
        written += n
        skipped += (len(obj.get("members") or []) or 1) - n
    # touch the local record so LRU keeps recently restored work
    async with _lock(worker, workdir.name):
        state = load_state(worker, workdir.name)
        if state is not None and state.get("workdir") == str(workdir):
            state["last_used_at"] = time.time()
            await asyncio.to_thread(save_state, worker, state)
    return {"restored": written, "skipped": skipped, "objects": len(objects),
            "salvage": any(o["category"] == "salvage" for o in objects)}


# ---- background loop

async def loop(worker) -> None:
    """Low-priority background: refresh the space state, upload finished tasks, release what is allowed."""
    _limiter(worker).watch(asyncio.get_running_loop())
    await _upload_pending(worker, continuous=True)


class _PendingUploads:
    """Only this scheduler's directory owners count against its slot limit."""

    def __init__(self, worker, continuous=False):
        self.worker = worker
        self.continuous = continuous
        self.running = {}
        self.waiting = OrderedDict()
        self.attempted = {}

    async def scan(self):
        from worker import cloud_cleanup
        worker = self.worker
        states = [s for s in await asyncio.to_thread(all_states, worker)
                  if not s.get("ready") and not s.get("released")]
        states.sort(key=lambda s: float(s.get("last_used_at") or 0))
        pending = {}
        upload = _state(worker).get("upload", True)
        low = self.continuous and bool(states) and shutil.disk_usage(worker.work_root).free < low_free_bytes()
        for state in states:
            name = state["dir"]
            if managed_task(worker, name):
                # Already handled by the size-ordered cleanup pass, including
                # blocked, paused and pre-upgrade full-workspace jobs.
                continue
            if name in self.running:
                continue  # its owner updates progress, possibly during this scan
            _pending(worker, state)
            if (_deferred(_front(state)) or (low and hasattr(worker, "task_status")
                    and cloud_cleanup.blocked(_front(state)) in cloud_cleanup.UNVERIFIED)):
                continue
            # A new generation, acceptance or upload permission can make progress
            # immediately. An unrelated wake should not retry a failed snapshot.
            attempt = (state.get("token"), state.get("accepted"), upload)
            if self.attempted.get(name) != attempt:
                # Don't retain manifests or history while waiting for a slot.
                pending[name] = (attempt, state.get("workdir"), bool(state.get("inventory")),
                                 _front(state).get("frozen"))

        # Preserve queue positions on rescan. Retried failures join at the back.
        for name in self.waiting.keys() - pending.keys():
            del self.waiting[name]
        self.waiting.update(pending)
        if low and self.waiting:
            paths = [Path(row[1]) for row in self.waiting.values() if row[1]]
            with _release_round(worker) as policy:
                ordered = await asyncio.to_thread(cloud_cleanup.largest, policy, paths)
            for path in reversed(ordered):
                if path.name in self.waiting:
                    self.waiting.move_to_end(path.name, last=False)

    async def upload(self, name):
        worker = self.worker
        state = await upload_task(worker, name)
        if (self.continuous and state and state.get("ready") and not getattr(worker, "cleanup_policy", None)
                and shutil.disk_usage(worker.work_root).free < low_free_bytes()):
            with _release_round(worker) as policy:
                await _release_completed(worker, Path(state["workdir"]), policy)

    def fill(self):
        worker = self.worker
        limit = concurrency()
        while self.waiting and len(self.running) < limit:
            if getattr(worker, "stopping", False) or not active(worker) or _limiter(worker).paused():
                break
            name, (attempt, workdir, inventory, frozen) = self.waiting.popitem(last=False)
            if inventory and not _state(worker).get("upload", True):
                continue
            path = Path(workdir) if workdir else Path(worker.work_root) / name
            if ((not path.is_dir() and not frozen) or name in getattr(worker, "busy_dirs", ())
                    or name in getattr(worker, "cleaning", ()) or _lock(worker, ("upload", name)).locked()):
                continue
            _check_running(worker)
            self.attempted[name] = attempt
            self.running[name] = asyncio.create_task(self.upload(name))

    def reap(self):
        for name, task in list(self.running.items()):
            if task.done():
                del self.running[name]
                if not task.cancelled():
                    task.exception()  # one failed directory must not stop the queue


async def _upload_pending(worker, *, continuous=False) -> None:
    """Drain pending directories, or keep servicing the worker between scans."""
    wake_ev = getattr(worker, "_cloud_wake", None)
    if wake_ev is None:
        wake_ev = worker._cloud_wake = asyncio.Event()
    interval = max(1.0, min(SCAN_INTERVAL, 10.0))
    last_status = next_scan = 0.0
    uploads = _PendingUploads(worker, continuous)
    wake_task = None
    owner = _upload_owner.set(asyncio.current_task())
    try:
        while not getattr(worker, "stopping", False):
            uploads.reap()
            now = time.monotonic()
            scan = now >= next_scan or wake_ev.is_set()
            if scan:
                wake_ev.clear()
                if now >= next_scan:
                    next_scan = now + interval
                    if continuous:
                        uploads.attempted.clear()
            try:
                if (scan and continuous and not _state(worker).get("negotiated")
                        and now - last_status >= STATUS_INTERVAL):
                    await refresh(worker)
                    last_status = now
                if active(worker):
                    if scan:
                        if continuous:
                            await low_space_sweep(worker)
                        await uploads.scan()
                    uploads.fill()
                    if scan and continuous:
                        await maybe_release(worker)
            except Exception:
                if not continuous:
                    raise

            if getattr(worker, "stopping", False) or (not continuous and not uploads.running and not wake_ev.is_set()):
                break
            # A free slot must respond to after_task even if the last upload
            # is still awaiting storage. Completions alone do not cause scans.
            if wake_task is None or wake_task.done():
                wake_task = asyncio.create_task(wake_ev.wait())
            await asyncio.wait([wake_task, *uploads.running.values()], timeout=max(0, next_scan - time.monotonic()),
                               return_when=asyncio.FIRST_COMPLETED)
    finally:
        _upload_owner.reset(owner)
        # Handover cancels this loop without setting worker.stopping. Cancel
        # only our directory owners, including objects queued on the semaphore.
        tasks = list(uploads.running.values())
        if wake_task is not None:
            tasks.append(wake_task)
        for task in tasks:
            task.cancel()
        await _drain(*tasks)
