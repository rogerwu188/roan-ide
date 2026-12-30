"""What this worker process itself takes: memory, handles, connections. Told with every heartbeat, and to the
launcher, which has a fresh process take over before a leak does any harm (2026-12-24, 示例工位: 87 connections in
CLOSE-WAIT had used up the pool after 7 h 41 min, and heartbeats no longer got out)."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

STARTED = time.monotonic()
PROC = Path("/proc/self")
TIMEOUT = 5
SECONDS = 15 if sys.platform.startswith("linux") else 60     # elsewhere a reading takes two commands


def _linux(proc=PROC):
    out = {"rss_mb": None, "fds": None, "sockets": None, "close_wait": None}
    try:
        out["rss_mb"] = int((proc / "statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") >> 20
    except (OSError, ValueError, IndexError):
        pass
    try:
        own, names = set(), os.listdir(proc / "fd")
        out["fds"] = len(names)
        for name in names:
            try:
                to = os.readlink(proc / "fd" / name)
            except OSError:     # closed meanwhile
                continue
            if to.startswith("socket:["):
                own.add(to[8:-1])
        out["sockets"] = len(own)
        waiting = 0
        for table in ("tcp", "tcp6"):
            try:
                with open(proc / "net" / table) as f:
                    next(f, None)
                    for line in f:      # the whole machine's: state is column 3, inode column 9
                        x = line.split()
                        waiting += x[3] == "08" and x[9] in own
            except FileNotFoundError:
                continue
        out["close_wait"] = waiting
    except (OSError, IndexError):
        pass
    return out


def _run(*argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL).stdout


def _other():
    """macOS."""
    out, pid = {"rss_mb": None, "fds": None, "sockets": None, "close_wait": None}, str(os.getpid())
    try:
        out["fds"] = len(os.listdir("/dev/fd"))
    except OSError:
        pass
    try:
        out["rss_mb"] = int(_run("/bin/ps", "-o", "rss=", "-p", pid)) >> 10
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        lines = _run("/usr/sbin/lsof", "-nP", "-a", "-p", pid, "-i").splitlines()[1:]
        out["sockets"], out["close_wait"] = len(lines), sum("(CLOSE_WAIT)" in x for x in lines)
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def read(tasks=None):
    """In a thread. A figure that cannot be read is None."""
    return {**(_linux() if sys.platform.startswith("linux") else _other()), "tasks": tasks,
            "threads": threading.active_count(), "age_s": int(time.monotonic() - STARTED)}
