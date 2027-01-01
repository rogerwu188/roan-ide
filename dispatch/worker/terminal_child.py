"""Isolated PTY supervisor. EOF on a private pipe also covers abrupt worker exit.

Run in a fresh single-threaded interpreter so no threaded worker code runs
after fork. No inherited bearer, server settings or logging streams.
"""
import contextlib
import fcntl
import os
import select
import signal
import subprocess
import sys
import termios
import time


def members(leader):
    # Interactive job control gives foreground and background jobs their own
    # process groups. Select only this session and this supervisor's children.
    rows = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid="], timeout=2)
    parents = dict(tuple(map(int, line.split())) for line in rows.splitlines())
    found = {os.getpid()}
    for pid in parents:
        with contextlib.suppress(OSError):
            if os.getsid(pid) == leader:
                found.add(pid)
    while True:
        more = {pid for pid, ppid in parents.items() if ppid in found} - found
        if not more:
            return found - {os.getpid()}
        found.update(more)


def reap(leader):
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGKILL, signal.SIGKILL):
        try:
            targets = members(leader)
        except (OSError, subprocess.SubprocessError):
            targets = set()
        for pid in targets:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        with contextlib.suppress(OSError):
            os.killpg(leader, sig)
        time.sleep(.06)
        if not targets:
            break
    # Keep the leader PID reserved until the last signal. Also reap adopted jobs.
    for _ in range(20):
        try:
            if not os.waitpid(-1, os.WNOHANG)[0]:
                time.sleep(.02)
        except ChildProcessError:
            break


def main():
    control = int(sys.argv[1])
    if sys.platform == "linux":
        import ctypes
        # Reap orphaned grandchildren here instead of leaving zombies with PID 1.
        ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
    pid = os.fork()
    if not pid:
        os.close(control)
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        for fd in (1, 2):
            os.dup2(0, fd)
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        if sys.argv[2] != "shell":
            runner = os.path.join(os.path.dirname(__file__), "terminal_login.py")
            os.execv(sys.executable, [sys.executable, "-I", runner, sys.argv[2]])
        shell = os.environ["SHELL"]
        os.execv(shell, ["-" + os.path.basename(shell)])
    os.close(0)
    try:
        while not select.select([control], [], [], .2)[0]:
            if hasattr(os, "waitid"):
                if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                    break
            elif os.waitpid(pid, os.WNOHANG)[0]:  # macOS
                break
    finally:
        reap(pid)


if __name__ == "__main__":
    main()
