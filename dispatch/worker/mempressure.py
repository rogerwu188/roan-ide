"""Memory pressure readings and conservative process selection for the worker guard.
Only retain recognized tool names. Command arguments may contain secrets.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from common import machine, shield

OK, TIGHT, CRITICAL = "ok", "tight", "critical"
RANK = {OK: 0, TIGHT: 1, CRITICAL: 2}
# 2026-12-18 ("memory critical: 6030 of 7688 MB free", flipping to ok and back): the level comes from
# MemAvailable / MemTotal only. Critical: available below CRITICAL_PCT of the machine or below CRITICAL_MB.
CRITICAL_MB, CRITICAL_PCT = 500, 0.10    # critical below max(CRITICAL_MB, CRITICAL_PCT of the machine)
TIGHT_MB, TIGHT_PCT = 1000, 0.20         # tight below max(TIGHT_MB, TIGHT_PCT of the machine)
# Hysteresis: a level is left only once available memory is back above its line by this much (no flapping).
CLEAR_MB, CLEAR_PCT = 256, 0.05          # margin = max(CLEAR_MB, CLEAR_PCT of the machine)
# PSI is system-wide and spikes when a cgroup (the worker unit's MemoryHigh) reclaims its own page cache, while
# most of the machine is free. It only sharpens a level when available memory is already short (below the tight
# line), or when available memory cannot be read at all.
PSI_SOME_TIGHT = 25.0                    # % of the last 10 s some task waited for memory
PSI_FULL_CRITICAL = 20.0                 # % of the last 10 s every task waited for memory
# 2026-12-23 (示例工位): sustained pressure holds new orders (PressureGate). Swap in use alone is old data nobody asks for:
# 示例工位 an hour later had 90 % of its swap used at PSI 0.5 with 5.4 GB available, and takes orders.
HOLD_MB = 1024                           # with this much available, high PSI is somebody's I/O, not a full machine
HIGH_SAMPLES = 3                         # samples in a row (one per heartbeat, 15 s; PSI avg10) before it holds
CLEAR_SAMPLES = 2                        # samples in a row without it before orders are taken again
CHILD_MIN_MB = 300                       # a process smaller than this is not worth ending


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _run(cmd: list) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def psi(text: str) -> dict:
    """/proc/pressure/memory -> {"some": avg10, "full": avg10} (missing: absent)."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"(some|full)\s.*?avg10=([\d.]+)", line)
        if m:
            out[m.group(1)] = float(m.group(2))
    return out


def lines(total_mb: Optional[int]) -> dict:
    """The MB lines for a machine of total_mb: {"critical", "tight", "margin"}."""
    total = total_mb if isinstance(total_mb, int) and total_mb > 0 else 0
    return {"critical": max(CRITICAL_MB, int(total * CRITICAL_PCT)), "tight": max(TIGHT_MB, int(total * TIGHT_PCT)),
            "margin": max(CLEAR_MB, int(total * CLEAR_PCT))}


def classify(avail_mb: Optional[int], total_mb: Optional[int], psi_some: Optional[float] = None,
             psi_full: Optional[float] = None, mac_level: Optional[int] = None,
             prev: Optional[str] = None) -> str:
    """The level for these figures (unknown figures count as fine). prev: the level in force, for hysteresis."""
    # Free + inactive pages alone cannot establish critical pressure on macOS (the OS level has its own hysteresis).
    if mac_level is not None:
        return {2: TIGHT, 4: CRITICAL}.get(mac_level, OK)
    known = isinstance(avail_mb, int)
    line = lines(total_mb)
    psi_counts = not known or avail_mb < line["tight"]
    if known and avail_mb < line["critical"]:
        level = CRITICAL
    elif psi_counts and (psi_full or 0) >= PSI_FULL_CRITICAL:
        level = CRITICAL
    elif known and avail_mb < line["tight"]:
        level = TIGHT
    elif psi_counts and (psi_some or 0) >= PSI_SOME_TIGHT:
        level = TIGHT
    else:
        level = OK
    if prev in RANK and RANK[prev] > RANK[level] and known:
        # Step down only once available memory is clear of the line in force by the margin.
        if prev == CRITICAL and avail_mb < line["critical"] + line["margin"]:
            return CRITICAL
        if RANK[prev] >= RANK[TIGHT] and RANK[level] < RANK[TIGHT] and avail_mb < line["tight"] + line["margin"]:
            return TIGHT
    return level


def read_level(system: Optional[str] = None, run: Callable = _run, read: Callable = _read,
               prev: Optional[str] = None) -> dict:
    """-> {level, avail_mb, total_mb, psi_some, psi_full, mac_level}. avail_mb is MemAvailable (Linux); prev: the
    level in force (hysteresis)."""
    osn = machine.os_id(system)
    res = machine.read_resources("/", osn, run=run, read=read)
    info = {"avail_mb": res.get("mem_avail_mb"), "total_mb": res.get("mem_total_mb"),
            "psi_some": None, "psi_full": None, "mac_level": None, "swap_pct": None}
    if osn == "linux":
        p = psi(read("/proc/pressure/memory"))
        info["psi_some"], info["psi_full"] = p.get("some"), p.get("full")
        info["swap_pct"] = swap_pct(read("/proc/meminfo"))
    elif osn == "macos":
        v = run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
        info["mac_level"] = int(v) if v.isdigit() else None
    info["level"] = classify(info["avail_mb"], info["total_mb"], info["psi_some"], info["psi_full"],
                             info["mac_level"], prev)
    if osn == "macos" and info["mac_level"] is None and info["level"] == CRITICAL:
        info["level"] = TIGHT
    return info


def swap_pct(text: str) -> Optional[float]:
    """Used swap in % from /proc/meminfo (None: no swap, or not known)."""
    m = {k: int(v) for k, v in re.findall(r"^(SwapTotal|SwapFree):\s+(\d+) kB", text, re.M)}
    if not m.get("SwapTotal") or "SwapFree" not in m:
        return None
    return round(100.0 * (m["SwapTotal"] - m["SwapFree"]) / m["SwapTotal"], 1)


def pressure_high(info: dict) -> bool:
    """One sample. Mac: only the kernel's critical level (8 GB Macs sit at "warn" for hours in ordinary use).
    Linux: tasks are waiting for memory (PSI) and less than HOLD_MB is available."""
    if info.get("mac_level") is not None:
        return info["mac_level"] >= 4
    if (info.get("psi_some") or 0) < PSI_SOME_TIGHT and (info.get("psi_full") or 0) < PSI_FULL_CRITICAL:
        return False
    avail = info.get("avail_mb")
    # 2026-12-24 (Maintainer; 示例工位 with 2.3 of 7.5 GiB available held every new order): waiting and swapping alone never
    # hold orders. Only a machine that also has less than HOLD_MB available does, the line the server uses as well.
    return not isinstance(avail, int) or avail < HOLD_MB


class PressureGate:
    """Holds after HIGH_SAMPLES high samples in a row, lets go by itself after CLEAR_SAMPLES others in a row."""

    def __init__(self):
        self.high, self.n = False, 0

    def update(self, info: dict) -> bool:
        self.n = self.n + 1 if pressure_high(info) != self.high else 0
        if self.n >= (CLEAR_SAMPLES if self.high else HIGH_SAMPLES):
            self.high, self.n = not self.high, 0
        return self.high


def _counter(raw: bytes) -> Optional[int]:
    if raw.isdigit() and len(raw) <= 20:
        value = int(raw)
        if value < 1 << 64:
            return value
    return None


def _memory_file(directory: int, name: str) -> bytes:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as f:
            data = f.read(4097)
            return data.strip() if len(data) <= 4096 else b""
    except OSError:
        return b""


class CgroupMemory:
    """Local cgroup v2 readings. Deltas describe the group (including children), never an exit cause."""

    def __init__(self, proc_root=Path("/proc"), root=Path("/sys/fs/cgroup")):
        self.membership = proc_root / "self/cgroup"
        self.root = root
        self._identity = None
        self._events = {}

    def _directory(self) -> int:
        with self.membership.open("rb") as f:
            data = f.read(8193)
        paths = [line[3:] for line in data.split(b"\n") if line.startswith(b"0::/")]
        if len(data) > 8192 or len(paths) != 1:
            raise ValueError
        parts = paths[0][1:].split(b"/") if paths[0] != b"/" else []
        if parts[-1:] == [shield.DAEMON.encode()]:   # the unit's cgroup is divided: keep describing the whole unit
            parts.pop()
        if any(part in (b"", b".", b"..") for part in parts):
            raise ValueError
        # Pin each component, never follow a symlink or fall back to the host root.
        flags = getattr(os, 'O_PATH', os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self.root, flags)
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=fd)
            finally:
                os.close(fd)
            fd = child
        return fd

    def orders(self) -> dict:
        """One charge for all generations, including installers, detached children and old versions.
        Read the service OOM counter independently of the diagnostic deltas used by Tracker.sweep.
        """
        out = {}
        try:
            fd = self._directory()
            try:
                events = dict(line.split() for line in _memory_file(fd, "memory.events").splitlines())
                out["group"] = os.fstat(fd).st_ino
                for counter in ("oom", "oom_kill"):
                    value = _counter(events.get(counter.encode(), b""))
                    if value is not None:
                        out[counter] = value
                group = os.open(shield.ORDERS, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=fd)
            finally:
                os.close(fd)
            try:
                high = _counter(_memory_file(group, "memory.high"))
                current = _counter(_memory_file(group, "memory.current"))
                stats = dict(line.split() for line in _memory_file(group, "memory.stat").splitlines())
                inactive = _counter(stats.get(b"inactive_file", b"0"))
                if current is not None and inactive is not None:
                    out["orders_used_mb"] = (max(0, current - inactive) + (1 << 20) - 1) >> 20
                    if high:
                        out["orders_high_mb"] = high >> 20
            finally:
                os.close(group)
        except (OSError, ValueError):
            pass
        return out

    def lease_memory(self) -> dict:
        return machine.read_memory() | self.orders()

    def available_mb(self) -> Optional[int]:
        """Headroom under the service limit, counting reclaimable inactive file pages.

        A missing/unlimited cgroup gives no admission signal. Keep the diagnostics
        baseline untouched, even when called between two guard sweeps.
        """
        try:
            fd = self._directory()
            try:
                limit = _counter(_memory_file(fd, "memory.max"))
                used = _counter(_memory_file(fd, "memory.current"))
                stats = _memory_file(fd, "memory.stat")
            finally:
                os.close(fd)
            if limit is None or used is None or not stats:
                return None
            fields = dict(line.split() for line in stats.splitlines())
            inactive = _counter(fields.get(b"inactive_file", b"0"))
            if inactive is not None:
                return (limit - used + inactive) // (1 << 20)
        except (OSError, ValueError):
            pass
        return None

    def _sample(self) -> dict:
        fd = self._directory()
        try:
            stat = os.fstat(fd)
            identity = (stat.st_dev, stat.st_ino)
            current = _counter(_memory_file(fd, "memory.current"))
            peak = _counter(_memory_file(fd, "memory.peak"))
            limit = _memory_file(fd, "memory.max")
            events = {}
            for line in _memory_file(fd, "memory.events").splitlines():
                fields = line.split()
                if len(fields) == 2 and fields[0] in (b"max", b"oom", b"oom_kill"):
                    events[fields[0].decode()] = _counter(fields[1])
        finally:
            os.close(fd)

        sample = {"current_bytes": current, "peak_bytes": peak,
                  "limit_bytes": "max" if limit == b"max" else _counter(limit)}
        # First read, migration, missing counters and resets establish a fresh baseline.
        for key in ("max", "oom", "oom_kill"):
            old = self._events.get(key) if self._identity == identity else None
            new = events.get(key)
            sample[key + "_delta"] = new - old if old is not None and new is not None and new >= old else None
        self._identity, self._events = identity, events
        return sample

    def record(self, log: Callable) -> None:
        try:
            try:
                sample = self._sample()
            except (OSError, ValueError):
                self._identity, self._events = None, {}
                sample = None
            log("memory " + json.dumps({"sampled_at": int(time.time()), "cgroup_v2": sample}))
        except Exception:
            # Diagnostics must never interrupt the sweep or expose exception text.
            self._identity, self._events = None, {}


TOOLS = {"pytest", "py.test", "pip", "pip3", "uv", "tsc", "webpack", "vite"}
SUBCOMMANDS = {"npm": "install", "yarn": "install", "pnpm": "install", "cargo": "build", "go": "build"}
ALLOWED = TOOLS | {f"{cmd} {sub}" for cmd, sub in SUBCOMMANDS.items()}


def tool_name(comm: str, args: list[str]) -> str:
    """Match only the executable or its immediate script/module, never arbitrary argv substrings."""
    name = os.path.basename(comm)
    if name in ("codex", "claude"):
        return name
    if name in ("node", "nodejs"):
        if not args:
            return name
        script = os.path.basename(args[0])
        name = {"npm-cli.js": "npm", "yarn.js": "yarn", "pnpm.cjs": "pnpm",
                "webpack.js": "webpack", "vite.js": "vite"}.get(script, script)
        if name not in {"npm", "yarn", "pnpm", "tsc", "webpack", "vite"}:
            return "node"
        args = args[1:]
    elif re.fullmatch(r"python[0-9.]*", name) and args:
        module = args[1] if args[0] == "-m" and len(args) > 1 else os.path.basename(args[0])
        return module if module in {"pytest", "py.test", "pip", "pip3"} else name
    if name in SUBCOMMANDS and args[:1] == [SUBCOMMANDS[name]]:
        return f"{name} {args[0]}"
    return name


def proc_table(run: Callable = _run) -> dict:
    """pid -> (ppid, rss MB, command name) for every process (ps works the same on Linux and macOS)."""
    out = {}
    for line in run(["ps", "-Aww", "-o", "pid=,ppid=,rss=,comm=,args="]).splitlines():
        parts = line.split(None, 6)
        if len(parts) < 4 or not (parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit()):
            continue
        out[int(parts[0])] = (int(parts[1]), int(parts[2]) // 1024, tool_name(parts[3], parts[5:]))
    return out


def descendants(table: dict, root: int) -> list:
    """The pids under root (not root itself)."""
    kids: dict = {}
    for pid, (ppid, _rss, _name) in table.items():
        kids.setdefault(ppid, []).append(pid)
    out, todo = [], list(kids.get(root, []))
    while todo:
        pid = todo.pop()
        if pid in out or pid == root:
            continue
        out.append(pid)
        todo.extend(kids.get(pid, []))
    return out


def tree_mb(table: dict, root: int) -> int:
    """Memory of root and everything it started, in MB."""
    return sum(table[p][1] for p in [root] + descendants(table, root) if p in table)


def task_sizes(roots: list, peers: set, control=None, proc_root=Path("/proc")) -> dict:
    """One process table for every generation. Read old guards without starting or reaping a tracker."""
    sizes = dict.fromkeys(peers)
    if peers and getattr(control, "guards", None):
        for path in control.guards():
            try:
                records = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(records, dict):
                continue
            for tid in peers & records.keys():
                rec = records[tid]
                if not isinstance(rec, dict) or rec.get("ended") or not isinstance(rec.get("pgids"), list):
                    continue
                for pid in rec["pgids"]:
                    if type(pid) is not int or pid <= 1:
                        continue
                    if proc_root.is_dir():
                        # A finished turn's group number can be reused. Check the attempt marker.
                        from worker.resguard import marked
                        if not marked(pid, tid, proc_root, rec.get("scope")):
                            continue
                    roots.append((tid, pid))
    if not roots:
        return sizes
    table = proc_table()
    counted = set()
    for tid, pid in roots:
        sizes.setdefault(tid, None)
        if pid not in table:
            continue
        pids = {pid, *descendants(table, pid)} - counted
        if pids:
            sizes[tid] = (sizes[tid] or 0) + sum(table[p][1] for p in pids)
            counted.update(pids)
    return sizes


def biggest_child(table: dict, root: int, min_mb: int = CHILD_MIN_MB) -> Optional[tuple]:
    """(pid, MB, name) of the largest process under root (never root itself), if it is at least min_mb."""
    best = None
    for pid in descendants(table, root):
        _ppid, rss, name = table[pid]
        if name in ALLOWED and rss >= min_mb and (best is None or rss > best[1]):
            best = (pid, rss, name)
    return best


def choose_child(table: dict, roots: dict, sizes: dict, installers: dict) -> Optional[tuple]:
    """Largest eligible descendant of the largest order, then a registered dependency installer."""
    for tid in sorted(roots, key=sizes.get, reverse=True):
        child = biggest_child(table, roots[tid])
        if child:
            return (tid, *child)
    candidates = []
    for tid, pid in installers.items():
        if pid in table:
            parent, mb, name = table[pid]
            if parent == os.getpid() and name in ALLOWED and mb >= CHILD_MIN_MB:
                candidates.append((tid, pid, mb, name))
    return max(candidates, key=lambda c: c[2], default=None)
