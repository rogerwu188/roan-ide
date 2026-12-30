"""Lease-local CPU counters. No argv, environments, process names or PIDs on the wire."""
import ctypes
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from worker.activity import tree

MAX_ROWS = 32


def linux_tree(root, base=Path("/proc")):
    """Follow only this adapter's children, including those forked by other threads."""
    tick = os.sysconf("SC_CLK_TCK")
    found = {}

    def stat(pid):
        # comm can contain spaces and parentheses. Never keep or report it.
        data = (base / str(pid) / "stat").read_bytes().rpartition(b")")[2].split()
        if data[0] in (b"Z", b"X"):
            return None
        return int(data[1]), int(data[19]), (int(data[11]) + int(data[12])) / tick

    pending = [(root, os.getpid())]
    for pid, parent in pending:
        if len(found) >= MAX_ROWS:
            break
        try:
            row = stat(pid)
            if not row or row[0] != parent or pid in found:
                continue
            found[pid] = row
            for i, thread in enumerate((base / str(pid) / "task").iterdir()):
                if i >= 256 or len(pending) >= 256:
                    break
                try:
                    with (thread / "children").open("rb") as f:
                        children = f.read(4096)
                    if len(children) == 4096:
                        children = children[:children.rfind(b" ") + 1]
                    pending.extend((int(n), pid) for n in children.split()[:256-len(pending)])
                except OSError:
                    continue
        except (OSError, IndexError, ValueError):
            continue

    # Recheck ancestors and birth ticks after traversal to discard exited/reparented branches.
    verified = {}
    for pid, (parent, start, cpu) in found.items():
        if pid != root and parent not in verified:
            continue
        try:
            last = stat(pid)
            if last and last[:2] == (parent, start) and start > 0:
                verified[pid] = (start, cpu)
        except (OSError, IndexError, ValueError):
            continue
    return verified


def ps_tree(proc, run, pids=None):
    selection = ["-p", ",".join(map(str, pids))] if pids else ["-A"]
    result = run(["/bin/ps", *selection, "-o", "pid=,ppid=,pcpu=,stat="],
                 capture_output=True, text=True, timeout=2, check=True, env={"LC_ALL": "C"})
    table = {}
    for line in result.stdout.splitlines():
        pid, parent, cpu, state = line.split()
        if state.startswith(("Z", "X")):
            continue
        pct = float(cpu)
        if math.isfinite(pct) and 0 <= pct <= 100000:
            table[int(pid)] = {"ppid": int(parent), "cpu": round(pct, 1)}
    if proc.returncode is not None or table.get(proc.pid, {}).get("ppid") != os.getpid():
        return {}
    return {pid: table[pid] for pid in tree(table, proc.pid)[:MAX_ROWS]}


class RUsageV0(ctypes.Structure):
    # Darwin <sys/resource.h>, RUSAGE_INFO_V0. Only the kernel birth clock leaves this function.
    _fields_ = [("uuid", ctypes.c_ubyte * 16)] + [
        (name, ctypes.c_uint64) for name in (
            "user", "system", "wakeups", "interrupts", "pageins", "wired", "resident",
            "footprint", "start", "exit")]


def mac_tree(proc, run=subprocess.run, birth=None, children=None):
    if birth is None or children is None:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")

        def birth(pid):
            info = RUsageV0()
            if lib.proc_pid_rusage(pid, 0, ctypes.byref(info)) == 0 and not info.exit:
                return info.start

        def children(pid):
            buf = (ctypes.c_int * MAX_ROWS)()
            count = lib.proc_listchildpids(pid, buf, ctypes.sizeof(buf))
            return buf[:max(0, count)]

    # Restrict ps to task descendants. Bracket it with high-resolution birth clocks
    # (ps lstart alone has second precision), then verify the full parent chain.
    parents = {proc.pid: os.getpid()}
    starts = {}
    pending = [proc.pid]
    for pid in pending:
        starts[pid] = birth(pid)
        if not starts[pid] or len(pending) >= MAX_ROWS:
            continue
        for child in children(pid):
            if child > 0 and child not in parents:
                parents[child] = pid
                pending.append(child)
                if len(pending) >= MAX_ROWS:
                    break
    verified = {}
    for pid, row in ps_tree(proc, run, pending).items():
        if pid != proc.pid and row["ppid"] not in verified:
            continue
        if starts.get(pid) and parents[pid] == row["ppid"] and starts[pid] == birth(pid):
            verified[pid] = (starts[pid], row["cpu"])
    return verified


class Tracker:
    """One per lease. Keep only live identities, never recycle a child number."""
    def __init__(self):
        self.serial = 0
        self.reset_root()

    def reset_root(self):
        self.previous = {}
        self.root = None

    def project(self, proc, table, basis, clock):
        if proc.returncode is not None or proc.pid not in table:
            return None
        root = (proc.pid, table[proc.pid][0])
        if self.root and self.root != root:
            return None
        self.root = root
        current, rows = {}, []
        for pid, (start, value) in table.items():
            key = (pid, start)
            prior = self.previous.get(key)
            if pid == proc.pid:
                number = 0
            elif prior:
                number = prior[0]
            else:
                self.serial += 1
                number = self.serial
            current[key] = number, value, clock
            if basis == "short_window":
                if not prior or not 0.1 <= clock - prior[2] <= 12 or value < prior[1]:
                    continue
                value = 100 * (value - prior[1]) / (clock - prior[2])
            if 0 <= value <= 100000:
                rows.append({"name": "child" if number else "executor", "number": number,
                             "cpu_percent": round(value, 1)})
        self.previous = current
        if rows and rows[0]["number"] == 0 and proc.returncode is None:
            return {"sampled_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                    "cpu_basis": basis, "processes": rows}


def sample(proc, run=None):
    if proc is None or proc.returncode is not None:
        return None
    try:
        if run is not None:  # compatibility for callers supplying only a numeric ps provider
            table = ps_tree(proc, run)
            if table:
                return {"sampled_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                        "processes": [
                            {"name": "executor" if pid == proc.pid else "child", "cpu_percent": row["cpu"]}
                            for pid, row in table.items()]}
            return None
        tracker = proc.executor_tracker
        if sys.platform == "linux":
            return tracker.project(proc, linux_tree(proc.pid), "short_window", time.monotonic())
        if sys.platform == "darwin":
            return tracker.project(proc, mac_tree(proc), "macos_ps", time.monotonic())
    except (AttributeError, OSError, ValueError, subprocess.SubprocessError):
        return None
