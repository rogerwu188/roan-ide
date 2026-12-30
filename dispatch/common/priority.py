"""Orders on a repository run below the worker (2026-12-24, 示例工位: 79 s to check out 1004 files while several orders ran
their test suites): the preparation of the next order, the heartbeat, pushes and uploads keep the normal priority.

- lower(pid): nice 10 for a process just started for such an order, on Linux also ionice best-effort 7. Everything it
  starts inherits both. macOS gets the nice value only (taskpolicy's background mode throttles far too much).
- sessions(roots): Linux with sched_autogroup_enabled=1 (the desktop default) shares the CPU between *sessions* first,
  and a nice value only counts inside its own session. An executor opens a new session per command, each at 0 again.
  So the session's own value (/proc/PID/autogroup) is lowered too, at the start and for sessions opened later.

Best effort: without the permission or the kernel support everything stays as it was. Never raises a priority, never
touches this process's own session, and nothing here waits for or refuses an order.
"""
import ctypes
import os
import platform
import sys
import time
from pathlib import Path
from typing import Iterable, Optional

NICE = 10
IO_BEST_EFFORT_7 = (2 << 13) | 7
IOPRIO_SET = {"x86_64": 251, "aarch64": 30}   # no libc wrapper; an architecture not listed keeps nice's own I/O level
PROC = Path("/proc")
WRITE_GAP = 0.12   # the kernel takes one autogroup write per 100 ms from ordinary users (EAGAIN before that)


def _threads(pid: int, proc: Path) -> set:
    """Linux keeps nice and ionice per thread. Threads started later inherit them."""
    try:
        return {int(p.name) for p in (proc / str(pid) / "task").iterdir()}
    except (OSError, ValueError):
        return {pid}


def _nice(who: int) -> None:
    if os.getpriority(os.PRIO_PROCESS, who) < NICE:
        os.setpriority(os.PRIO_PROCESS, who, NICE)


def _ionice(who: int) -> None:
    number = IOPRIO_SET.get(platform.machine())
    if number is not None and ctypes.sizeof(ctypes.c_void_p) == 8:
        ctypes.CDLL(None).syscall(number, 1, who, IO_BEST_EFFORT_7)   # an error is only a return value


def _session(pid: int, proc: Path) -> bool:
    """Lower the session's share. False: worth another try (the kernel's rate limit)."""
    try:
        path = proc / str(pid) / "autogroup"
        value = path.read_text().rsplit("nice", 1)
        if len(value) == 2 and int(value[1]) < NICE:
            path.write_text(str(NICE))
    except BlockingIOError:
        return False
    except (OSError, ValueError):
        pass
    return True


def lower(pid: Optional[int], proc: Path = PROC) -> None:
    if not pid or pid == os.getpid():
        return
    linux = sys.platform.startswith("linux")
    if not linux and sys.platform != "darwin":
        return
    done = set()
    for _ in range(3):   # a thread may appear while the others are being set
        new = (_threads(pid, proc) if linux else {pid}) - done
        if not new:
            break
        for tid in new:
            for step in (_nice, _ionice) if linux else (_nice,):
                try:
                    step(tid)
                except (OSError, AttributeError):
                    pass
        done |= new
    try:
        if linux and os.getsid(pid) == pid:   # its own session, never the worker's
            _session(pid, proc)
    except OSError:
        pass


def autogroup(proc: Path = PROC) -> bool:
    try:
        return (sys.platform.startswith("linux")
                and (proc / "sys/kernel/sched_autogroup_enabled").read_text().strip() == "1")
    except OSError:
        return False


def _table(proc: Path) -> dict:
    """pid -> (parent, session)"""
    out = {}
    for entry in os.listdir(proc):
        if entry.isdigit():
            try:
                fields = (proc / entry / "stat").read_text(errors="replace").rpartition(")")[2].split()
                out[int(entry)] = int(fields[1]), int(fields[3])
            except (OSError, ValueError, IndexError):
                pass
    return out


def sessions(roots: Iterable[int], proc: Path = PROC, pause=time.sleep) -> None:
    """Lower the sessions that descendants of these processes opened since the last look."""
    roots = set(roots)
    if not roots or not autogroup(proc):
        return
    try:
        table = _table(proc)
    except OSError:
        return
    children: dict = {}
    for pid, (parent, _) in table.items():
        children.setdefault(parent, []).append(pid)
    tree, todo = set(), [r for r in roots if r in table]
    while todo:
        pid = todo.pop()
        if pid not in tree:
            tree.add(pid)
            todo += children.get(pid, [])
    own = os.getsid(0)
    one_each = {table[pid][1]: pid for pid in tree if table[pid][1] != own}
    for pid in one_each.values():
        for _ in range(3):
            if _session(pid, proc):
                break
            pause(WRITE_GAP)
