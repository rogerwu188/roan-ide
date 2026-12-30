"""an earlier change (2026-12-22, 「本地只留 3 天」 D; 示例工位: /tmp 17.3 GiB in 4,119 entries, almost all test leftovers of tasks:
pytest-of-<user> 8.0 GiB, ar-tests-* 4.9 GiB (packs of temporary git repositories), tmp.* 2.2 GiB, other ar-* 1.6 GiB;
no process used any of it. homecache.clean_tmp refuses any tree holding a .git and runs only below the disk target;
deep_cleanup.sweep_scratch only takes tmp.* code copies whose history is on a remote.)

1. At the source: a task's TMPDIR / TEMP / TMP (pytest's basetemp follows TMPDIR) is a directory inside the task
   directory (resguard.task_tmp_env, removed when the task ends). A path too long for the Unix sockets tools make
   below it (AF_UNIX: 104 bytes on macOS, 108 on Linux) falls back to /tmp/ar-<task id>-XXXXXXXX, recorded here
   (<work root>/.state/task-tmp.json) and removed by the worker once the task has ended, its results are saved and
   no process uses it (Worker.task_tmp_sweep, on every machine; also after a restart).
2. What is there already, and what escapes: each sweep, the first-level entries of the system temp directories
   (Linux: /tmp, /var/tmp; macOS: $TMPDIR and /tmp) owned by the worker's user go when nothing in their tree changed
   for retention.DAYS and no process has a file open, a cwd, a mapping, a bound Unix socket or its TMPDIR in them.
   pytest-of-<user> is judged per numbered run directory (a left-over .lock counts for nothing: only processes do).
   Never: another user's entries, systemd-private-*, snap-private-tmp, ssh-*, RustDesk*, the X11 / ICE socket
   directories, tmux-*, launchd / com.apple.* entries, symlinks, mounts, a tree with another owner's files or a
   nested mount in it, the work root or anything holding it.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import threading
import fcntl
from contextlib import contextmanager
import time
from pathlib import Path

from common import retention
from worker import pace

MAC = sys.platform == "darwin"
TMP_MAX_LEN = 64                 # a TMPDIR longer than this leaves too little of the AF_UNIX limit for tools
FALLBACK_BASE = os.environ.get("AGENT_RUNTIME_CLEAN_TMP_ROOT") or "/tmp"
REGISTRY = "task-tmp.json"
REAP_AFTER_S = 600               # a directory made in the last 10 minutes may belong to a task starting right now
WALK_BUDGET = 300                # seconds one sweep may spend walking trees
TASK_ID = re.compile(r"t_[0-9a-f]{16}(?:-retry-\d+)?")
SKIP = re.compile(r"(?i)^(?:systemd-private-.*|snap-private-tmp|ssh-.*|rustdesk.*|\.x11-unix|\.ice-unix|\.xim-unix"
                  r"|\.font-unix|\.test-unix|tmux-.*|launchd-.*|com\.apple\..*|\.com\.apple\..*|powerlog)$")
MB = 2**20
_lock = threading.Lock()


# ------------------------------------------------------------------ 1. a task's temp directory outside it

def fallback(tid: str, state: Path, workdir: Path = None) -> str:
    """A short private directory /tmp/ar-<tid>-XXXXXXXX for the task, recorded for removal at its end."""
    if not TASK_ID.fullmatch(tid or ""):
        raise OSError("bad task id")
    path = tempfile.mkdtemp(prefix=f"ar-{tid}-", dir=FALLBACK_BASE)
    try:
        register(state, tid, path)
    except OSError:
        os.rmdir(path)
        raise
    try:
        with _own(state) as own:
            own["rows"][path] = {"tid": tid, "made": time.time(), "workdir": str(workdir) if workdir else None}
    except OSError:      # without the note it is only listed, like one of an earlier release
        pass
    return path


def _read(state: Path, name: str = REGISTRY) -> dict:
    try:
        data = json.loads((Path(state) / name).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(state: Path, data: dict, name: str = REGISTRY) -> None:
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / (name + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, state / name)


@contextmanager
def _registry_lock(state):
    # Two generations can both finish tasks while the poller runs a sweep.
    with _lock:
        Path(state).mkdir(parents=True, exist_ok=True)
        with (Path(state) / (REGISTRY + ".lock")).open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


def register(state: Path, tid: str, path: str) -> None:
    with _registry_lock(state):
        data = _read(state)
        paths = [p for p in data.get(tid, []) if isinstance(p, str)]
        data[tid] = paths + [path]
        _write(state, data)


def registered(state: Path) -> dict:
    with _lock:
        return {k: [p for p in v if isinstance(p, str)] for k, v in _read(state).items()
                if TASK_ID.fullmatch(k) and isinstance(v, list)}


def _ours(tid: str, path: str) -> bool:
    """Only a directory this module made for this task: /tmp/ar-<tid>-*, ours, no symlink."""
    p = Path(path)
    try:
        st = p.lstat()
        return (p.name.startswith(f"ar-{tid}-") and os.path.realpath(p.parent) == os.path.realpath(FALLBACK_BASE)
                and stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid())
    except OSError:
        return False


# 2026-12-29 (示例工位: 55 of them, 10.22 GB). Nothing removed them on a Mac or on a machine without the heartbeat's
# permission, and after a restart nothing looked for them. A task's own directory needs no permission: this worker made it for this
# task alone. OWN is written by this release on: {"rows": {path: {tid, made, workdir[, ended, saved]}}, "removed",
# "freed_bytes"}. What an earlier release made is not in it and never goes this way, it is counted for the receipt.
OWN = "task-tmp-own.json"
NAME = re.compile(r"ar-(t_[0-9a-f]{16})(?:-retry-\d+)?-[^/]+")


def own(state: Path) -> dict:
    data = _read(state, OWN)
    rows = data.get("rows")
    return {"rows": {k: v for k, v in rows.items() if isinstance(v, dict) and TASK_ID.fullmatch(str(v.get("tid")))}
            if isinstance(rows, dict) else {},
            **{k: data[k] if type(data.get(k)) is int and data[k] >= 0 else 0 for k in ("removed", "freed_bytes")}}


@contextmanager
def _own(state: Path):
    with _registry_lock(state):
        data = own(state)
        yield data
        _write(state, data, OWN)


def ended(state: Path, tid: str, workdir: Path = None, saved: bool = False) -> bool:
    """The task is over. saved: the server has its result and nothing of it is left to push or upload."""
    with _own(state) as data:
        rows = [r for r in data["rows"].values() if r["tid"] == tid]
        for row in rows:
            row.update(ended=time.time(), saved=bool(saved), workdir=str(workdir) if workdir else row.get("workdir"))
    return bool(rows)


def _busy(tid: str, running) -> bool:
    return tid in running or tid.split("-retry-")[0] in running


def due(state: Path, running, now: float = None) -> list:
    """This release's directories that may go: the task ended with everything saved, or its task directory is gone
    (which goes only after what was in it has been saved and read back)."""
    now = time.time() if now is None else now
    out = []
    for path, row in own(state)["rows"].items():
        if _busy(row["tid"], running):
            continue
        if row.get("ended") and row.get("saved"):
            out.append(path)
        elif (row.get("workdir") and not os.path.lexists(row["workdir"]) and os.path.isdir(os.path.dirname(row["workdir"]))
              and now - (row.get("ended") or row.get("made") or now) > REAP_AFTER_S):
            out.append(path)
    return out


def older(state: Path, running, now: float = None) -> dict:
    """{path: task} of an earlier release's recorded directories, with nothing new in them for some minutes."""
    now = time.time() if now is None else now
    mine, out = own(state)["rows"], {}
    for tid, paths in registered(state).items():
        for path in paths:
            try:
                if path not in mine and not _busy(tid, running) and os.lstat(path).st_mtime <= now - REAP_AFTER_S:
                    out[path] = tid
            except OSError:
                continue
    return out


def remove(state: Path, tid: str, path: str, used, busy=()) -> int:
    """One directory of an ended task, unless a process still uses it. used: homecache.in_use_snapshot().
    -> bytes freed; None: it stays."""
    from worker import homecache
    from worker.cleanup import _force_rmtree
    size, there = 0, os.path.lexists(path)
    if there:
        if not _ours(tid, path) or os.path.ismount(path):
            return None
        real = Path(os.path.realpath(path))
        if not homecache.Guard(used, busy).allows(real, real.parent):
            return None
        try:
            tree = _tree(real, time.monotonic() + 60)
        except (OSError, TimeoutError):
            return None      # unknown contents, tried again by the next sweep
        if tree is None:     # another owner's file or a mount in it
            return None
        size = tree[1]
        try:
            _force_rmtree(real)
        except OSError:
            return None
        if os.path.lexists(path):
            return None
    with _own(state) as data:
        data["rows"].pop(path, None)
        if there:
            data["removed"] += 1
            data["freed_bytes"] += size
        known = _read(state)
        paths = [p for p in known.get(tid) or [] if p != path]
        known.pop(tid, None)
        if paths:
            known[tid] = paths
        _write(state, known)
    return size


def leftovers(running) -> list:
    """Every /tmp/ar-<task>-* of this user whose task does not run here, whoever recorded it."""
    out = []
    try:
        with os.scandir(FALLBACK_BASE) as entries:
            for e in entries:
                m = NAME.fullmatch(e.name)
                if (m and not _busy(m[1], running) and e.is_dir(follow_symlinks=False)
                        and e.stat(follow_symlinks=False).st_uid == os.getuid()):
                    out.append(Path(os.path.realpath(FALLBACK_BASE)) / e.name)
    except OSError:
        pass
    return sorted(out)


# ------------------------------------------------------------------ 2. the system temp directories

def bases(mac: bool = MAC) -> list[Path]:
    root = os.environ.get("AGENT_RUNTIME_CLEAN_TMP_ROOT") or "/tmp"
    raw = [os.environ.get("TMPDIR"), root] if mac else [root, "/var/tmp"]
    out = []
    for r in raw:
        if not r or not os.path.isabs(r):
            continue
        try:
            p = Path(r).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if p.is_dir() and p not in out and p not in (Path("/"), Path.home().resolve()):
            out.append(p)
    return out


def unix_sockets(source: str = "/proc/net/unix") -> set:
    """Paths of bound Unix sockets (Linux; lsof lists them on macOS)."""
    out = set()
    try:
        with open(source, errors="replace") as fh:
            next(fh, None)
            for line in fh:
                parts = line.split()
                if len(parts) >= 8 and parts[-1].startswith("/"):
                    out.add(parts[-1])
    except OSError:
        pass
    return out


def _tree(path: Path, deadline: float):
    """(newest mtime, allocated bytes) of the whole tree; None when it must stay (another owner, a mount)."""
    top = path.lstat()
    newest, size = top.st_mtime, top.st_blocks * 512 or top.st_size
    if not stat.S_ISDIR(top.st_mode):
        return newest, size
    pending = [path]
    while pending:
        if time.monotonic() > deadline:
            raise TimeoutError
        with pace.scandir(pending.pop()) as entries:
            for entry in entries:
                st = entry.stat(follow_symlinks=False)
                if st.st_uid != top.st_uid or st.st_dev != top.st_dev:
                    return None
                newest = max(newest, st.st_mtime)
                size += st.st_blocks * 512 or st.st_size
                if stat.S_ISDIR(st.st_mode):
                    pending.append(entry.path)
    return newest, size


def candidates(base: Path, user: str):
    """First-level entries of ours; pytest-of-<user>: its run directories one by one."""
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return
    for p in entries:
        if SKIP.match(p.name):
            continue
        try:
            st = p.lstat()
        except OSError:
            continue
        if st.st_uid != os.getuid() or stat.S_ISLNK(st.st_mode) or not (stat.S_ISDIR(st.st_mode)
                                                                        or stat.S_ISREG(st.st_mode)):
            continue
        if stat.S_ISDIR(st.st_mode) and os.path.ismount(p):
            continue
        if user and p.name == f"pytest-of-{user}" and stat.S_ISDIR(st.st_mode):
            try:
                runs = sorted(p.iterdir())
            except OSError:
                continue
            for run in runs:
                try:
                    rst = run.lstat()
                except OSError:
                    continue
                if stat.S_ISDIR(rst.st_mode) and rst.st_uid == os.getuid() and re.fullmatch(r"pytest-\d+", run.name):
                    yield run, p
            continue
        yield p, base


def sweep(busy_paths=(), *, roots=(), bases_=None, now=None, snapshot=None, dry_run=False, days=None) -> dict:
    """The receipt row 「临时目录：删除 N 项，释放 X MB」 (+ why some stayed: in use, not checkable)."""
    from worker import homecache
    from worker.cleanup import _force_rmtree
    days = retention.DAYS if days is None else days
    cutoff = (time.time() if now is None else now) - days * 86400
    deadline = time.monotonic() + WALK_BUDGET
    row = {"name": "临时目录", "removed": 0, "freed_bytes": 0}
    taken = []

    def in_use():
        """The process snapshot, taken once and only when an old enough entry needs it; None: unknown."""
        if not taken:
            got = homecache.in_use_snapshot() if snapshot is None else snapshot
            taken.append(None if got is None or got == homecache.UNKNOWN else set(got) | unix_sockets())
        return taken[0]
    user = homecache._user()
    keep = [Path(os.path.realpath(r)) for r in roots]
    held = 0
    for base in (bases() if bases_ is None else bases_):
        for path, parent in candidates(base, user):
            real = Path(os.path.realpath(path))
            if any(r == real or r.is_relative_to(real) or real.is_relative_to(r) for r in keep):
                continue                              # the work root (tests) or anything holding it
            try:
                busy = busy_paths() if callable(busy_paths) else busy_paths
                first = _tree(path, deadline)
                if first is None or first[0] > cutoff:
                    continue
                used = in_use()
                if used is None:
                    row["line"] = "临时目录：无法确定进程占用，本轮未清理"
                    return row
                if not homecache._tmp_idle(path, homecache.Guard(used, busy)):
                    held += 1
                    continue
                if dry_run:
                    row["removed"] += 1
                    continue
                # nothing may have started using it meanwhile
                fresh = homecache.recheck(path) if snapshot is None else snapshot
                if fresh is None or fresh == homecache.UNKNOWN:
                    continue
                fresh = set(fresh) | unix_sockets()
                again = _tree(path, deadline)
                if again != first or not homecache._tmp_idle(path, homecache.Guard(fresh, busy)):
                    held += 1
                    continue
                if path.is_dir() and not path.is_symlink():
                    _force_rmtree(path)
                else:
                    path.unlink()
                row["removed"] += 1
                row["freed_bytes"] += first[1]
            except TimeoutError:
                row["note"] = "本轮时间用完，其余下轮"
                break
            except OSError:
                continue
        else:
            continue
        break
    row["line"] = (f"临时目录：删除 {row['removed']} 项，释放 {row['freed_bytes'] / MB:.0f} MB"
                   + (f"；{held} 项有进程在用，保留" if held else "") + (f"；{row['note']}" if row.get("note") else ""))
    row["held"] = held
    return row
