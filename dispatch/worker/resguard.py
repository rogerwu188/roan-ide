"""Resource guard (2026-12-17, Maintainer: what was done by hand or by an AI task on 示例工位 is code now).

Three things, all on the worker, none tied to a server version (the server only ever sees error codes):

1. Per-task residue. Every agent runs with TASK_ENV=<task id> in its environment and in its own process group.
   While the task runs, the worker samples which /dev/shm entries the task's processes hold open or mapped.
   When the task ends (and again every SWEEP_SECONDS for tasks that have ended) the worker ends the task's
   leftover processes and removes the /dev/shm entries attributed to it. An entry is attributed to a task only
   when it did not exist when the task started AND (a process of that task had it open / mapped, or its name
   carries the pid of a process of that task). It is removed only when it belongs to this user, is not on the
   system list, no process outside the task holds it, and no running task claims it. Everything else is left.
   A process is the task's when it carries the random SCOPE_ENV, or it was seen in the task with the same start
   time, or (only while / right after the task runs) it is in the task's process group or descends from it. The
   last one is for a child that left the group and was started without the environment (a test server, a browser).
   macOS has no /proc: the same rules on what ps says, for tasks started by a worker that writes "tree" into the
   record. What an earlier worker left there is never ended by this.

2. Thresholds (from config; a missing or invalid value falls back to its default; each machine sets its own,
   in its own env file or by name in a *_BY_MACHINE list): /dev/shm use, available memory, swap use, free space
   on the work disk. Run cleanup and report any remaining warnings with every heartbeat. Warnings do not
   stop orders, hand off running tasks or prevent idle upgrades.

3. Render frames. A task's intermediate frames go to <task dir>/RENDER_DIR (the agent gets its path in
   RENDER_ENV, and a line in the prompt). It is inside the task directory, so a sandboxed agent may write there;
   it is removed when the task ends (session directories, which are kept between steps, included), and the
   periodic sweep removes it from every task directory that is not in use.

Evidence (logs, receipts, anything under an "evidence" directory) is packed into EVIDENCE_DIR before a
directory the guard deletes goes; the archive store is capped.
Linux has /proc and /dev/shm; elsewhere only what can be read is checked (macOS: disk and memory).
"""
import fnmatch
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from common import config, machine
from worker.clean_policy import SECRET, located
from worker.mempressure import CgroupMemory

TASK_ENV = "AR_WORKER_TASK"
SCOPE_ENV = "AR_WORKER_SCOPE"
RENDER_ENV = "AR_RENDER_DIR"
RENDER_DIR = ".ar-render"
EVIDENCE_DIR = ".evidence-archive"
SHM_ROOT = Path("/dev/shm")
PROC_ROOT = Path("/proc")
MB = 1 << 20

LOW_DISK, LOW_MEM, SWAP_FULL, SHM_FULL = "LOW_DISK", "LOW_MEM", "SWAP_FULL", "SHM_FULL"
CODES = (LOW_DISK, LOW_MEM, SWAP_FULL, SHM_FULL)   # the first active one is the heartbeat's error_code

# /dev/shm entries that belong to the system or the desktop session, never removed whatever the attribution says
SYSTEM_SHM = re.compile(r"^(?:pulse-shm-|sem\.pulse|systemd|lttng|jack|\.?lock|wayland|xdg|dbus|\.X|"
                        r"sem\.ADBE|PostgreSQL\.|mono\.|\.com\.apple)", re.I)
KEEP_ENDED_S = 6 * 3600   # a finished task's record is dropped this long after it ended (or once nothing is left)


# ---------------------------------------------------------------- settings

@dataclass
class Setting:
    default: float
    low: float
    high: float


SETTINGS = {
    # name suffix: (default, lowest valid, highest valid). 0 turns a memory / disk line off; 100 a percentage.
    "SHM_PCT": Setting(85.0, 1, 100),          # /dev/shm used, %
    "MEM_AVAIL_MB": Setting(512.0, 0, 1 << 22),  # available memory, MB
    "SWAP_PCT": Setting(90.0, 1, 100),         # swap used, % (only where swap has a fixed size: Linux)
    "DISK_FREE_GB": Setting(config.DISK_DEFAULT_GIB, 0, 1 << 16),  # work disk, GiB
    "SECONDS": Setting(30, 5, 3600),           # how often the readings are taken
    "SWEEP_SECONDS": Setting(600, 60, 86400),  # how often finished tasks' residue is swept
    "CLEAN_GAP_SECONDS": Setting(600, 30, 86400),  # standard cleanup at most this often while a line is crossed
}
PREFIX = "AGENT_RUNTIME_GUARD_"


def _number(raw, s: Setting) -> Optional[float]:
    try:
        v = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return v if v == v and s.low <= v <= s.high else None   # v == v: not NaN


def _by_machine(raw: str, names: Iterable[str], s: Setting) -> Optional[float]:
    """"示例工位=2,示例工位=2" -> the value for the first of `names` listed (worker name, then host name)."""
    table = {}
    for part in (raw or "").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            table[key.strip()] = value
    for name in names:
        if name and name in table:
            return _number(table[name], s)
    return None


@dataclass
class Limits:
    shm_pct: float = SETTINGS["SHM_PCT"].default
    mem_avail_mb: float = SETTINGS["MEM_AVAIL_MB"].default
    swap_pct: float = SETTINGS["SWAP_PCT"].default
    disk_free_gb: float = SETTINGS["DISK_FREE_GB"].default
    seconds: float = SETTINGS["SECONDS"].default
    sweep_seconds: float = SETTINGS["SWEEP_SECONDS"].default
    clean_gap_seconds: float = SETTINGS["CLEAN_GAP_SECONDS"].default
    enabled: bool = True
    warnings: list = field(default_factory=list)

    @classmethod
    def load(cls, get: Callable[[str], str], names: Iterable[str] = ()) -> "Limits":
        """From AGENT_RUNTIME_GUARD_<NAME> (and AGENT_RUNTIME_GUARD_<NAME>_BY_MACHINE, which wins for a machine
        it lists). Anything missing or invalid is the default; invalid values are named in .warnings."""
        names = [n for n in names if n]
        out = cls(enabled=(get(PREFIX.rstrip("_")) or "1").strip() != "0")
        for key, s in SETTINGS.items():
            value = None
            listed = get(PREFIX + key + "_BY_MACHINE") or ""
            if listed.strip():
                value = _by_machine(listed, names, s)
                if value is None and any(f"{n}=" in listed for n in names):
                    out.warnings.append(f"{PREFIX}{key}_BY_MACHINE: invalid value for this machine")
            if value is None:
                raw = get(PREFIX + key)
                if raw not in (None, ""):
                    value = _number(raw, s)
                    if value is None:
                        out.warnings.append(f"{PREFIX}{key}: invalid, using {s.default:g}")
            if value is not None:
                setattr(out, key.lower(), value)
        return out

    def report(self) -> dict:
        return {"shm_pct": self.shm_pct, "mem_avail_mb": self.mem_avail_mb, "swap_pct": self.swap_pct,
                "disk_free_gb": self.disk_free_gb}


# ---------------------------------------------------------------- readings and the decision

def _read(path) -> str:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def meminfo(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        m = re.match(r"\s*(\d+)\s*kB", v)
        if m:
            out[k.strip()] = int(m.group(1)) // 1024
    return out


def read(work_root, shm_root: Path = SHM_ROOT, system: Optional[str] = None, read_text: Callable = _read,
         run: Callable = machine._run, usage: Callable = shutil.disk_usage) -> dict:
    """{disk_free_mb, mem_avail_mb, mem_total_mb, swap_total_mb, swap_pct, shm_total_mb, shm_pct}; None: unknown."""
    res = machine.read_resources(work_root, system, run=run, read=lambda p: read_text(p).strip())
    out = {"disk_free_mb": res.get("disk_free_mb"), "mem_avail_mb": res.get("mem_avail_mb"),
           "mem_total_mb": res.get("mem_total_mb"), "swap_total_mb": None, "swap_pct": None,
           "shm_total_mb": None, "shm_pct": None}
    if machine.os_id(system) == "linux":
        info = meminfo(read_text("/proc/meminfo"))
        total, free = info.get("SwapTotal"), info.get("SwapFree")
        if total is not None:
            out["swap_total_mb"] = total
            if total > 0 and free is not None:
                out["swap_pct"] = round(100.0 * (total - free) / total, 1)
        try:
            if Path(shm_root).is_dir():
                du = usage(shm_root)
                if du.total > 0:
                    out["shm_total_mb"] = du.total // MB
                    out["shm_pct"] = round(100.0 * (du.total - du.free) / du.total, 1)
        except OSError:
            pass
    return out


def evaluate(r: dict, limits: Limits, active: Iterable[str] = ()) -> list:
    """The default disk line clears at equality. Non-default disk limits retain their recovery margin,
    as do memory (max(256 MB, 20 %) more free) and percentages (5 points less)."""
    active = set(active)
    codes = []

    def judge(code, bad, recovered):
        if bad or (code in active and not recovered):
            codes.append(code)

    disk, red = r.get("disk_free_mb"), limits.disk_free_gb * 1024
    if red > 0:
        margin = 0 if limits.disk_free_gb == config.DISK_DEFAULT_GIB else max(1024, red * 0.1)
        if type(disk) in (int, float):
            judge(LOW_DISK, disk < red, disk >= red + margin)
        elif LOW_DISK in active:
            codes.append(LOW_DISK)  # an unreadable disk does not prove recovery
    mem, red = r.get("mem_avail_mb"), limits.mem_avail_mb
    if red > 0 and isinstance(mem, (int, float)):
        judge(LOW_MEM, mem < red, mem >= red + max(256, red * 0.2))
    swap = r.get("swap_pct")
    if limits.swap_pct < 100 and r.get("swap_total_mb") and isinstance(swap, (int, float)):
        # Linux leaves swapped-out pages in swap after memory frees up: full swap only matters when memory is short too.
        roomy = max(2048.0, limits.mem_avail_mb * 4)
        short = not isinstance(mem, (int, float)) or mem < roomy
        judge(SWAP_FULL, swap >= limits.swap_pct and short,
              swap <= limits.swap_pct - 5 or (isinstance(mem, (int, float)) and mem >= roomy + 256))
    shm = r.get("shm_pct")
    if limits.shm_pct < 100 and isinstance(shm, (int, float)):
        judge(SHM_FULL, shm >= limits.shm_pct, shm <= limits.shm_pct - 5)
    return [c for c in CODES if c in codes]


# ---------------------------------------------------------------- processes (Linux /proc)

def proc_stat(pid: int, proc_root: Path = PROC_ROOT) -> Optional[tuple]:
    """(pgid, start time in clock ticks, uid, parent) of a live process, None when it is gone or a zombie."""
    try:
        text = (proc_root / str(pid) / "stat").read_text(errors="replace")
        uid = (proc_root / str(pid)).stat().st_uid
    except (OSError, ValueError):
        return None
    rest = text.rsplit(")", 1)[-1].split()
    try:
        if rest[0] in ("Z", "X"):
            return None
        return int(rest[2]), int(rest[19]), uid, int(rest[1])
    except (IndexError, ValueError):
        return None


def proc_table(proc_root: Path = PROC_ROOT) -> dict:
    """pid -> (pgid, start, uid, parent) for every live process."""
    out = {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return out
    for name in names:
        if name.isdigit():
            st = proc_stat(int(name), proc_root)
            if st:
                out[int(name)] = st
    return out


def ps_table(pid: Optional[int] = None) -> dict:
    """The same without /proc. OSError: ps did not say, which is not the same as no process."""
    try:
        out = subprocess.run(["ps", *(["-p", str(pid)] if pid else ["-ax"]), "-o",
                              "pid=,ppid=,pgid=,uid=,stat=,lstart="], capture_output=True, timeout=5, text=True,
                             errors="replace", env={**os.environ, "LC_ALL": "C"})
    except subprocess.SubprocessError as e:
        raise OSError(f"ps: {type(e).__name__}") from None
    if out.returncode and not pid:
        raise OSError(f"ps: exit {out.returncode}")
    table = {}
    for line in out.stdout.splitlines():
        f = line.split(None, 5)
        if len(f) == 6 and all(x.isdigit() for x in f[:4]) and f[4][0] not in "ZX":
            table[int(f[0])] = (int(f[2]), f[5].strip(), int(f[3]), int(f[1]))
    return table


def descendants(table: dict, pgids, pids=()) -> set:
    """Everything below the processes of these groups and these pids, whatever group it is in itself."""
    pgids, children = set(pgids), {}
    for pid, row in table.items():
        children.setdefault(row[3], []).append(pid)
    found, todo = set(), [pid for pid, row in table.items() if row[0] in pgids or pid in pids]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


def marked(pid: int, tid: str, proc_root: Path = PROC_ROOT, scope=None) -> bool:
    """Exact per-attempt marker. Old persisted guard records only have a task id."""
    try:
        env = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return False
    marker = f"{SCOPE_ENV}={scope}" if scope else f"{TASK_ENV}={tid}"
    return marker.encode() in env.split(b"\0")


def service_unit(base):
    """A systemd service runs in its own unit, even if it was given the caller's environment."""
    try:
        lines = (base / "cgroup").read_text().splitlines()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        return None
    for line in lines:
        if line.startswith("0::") or ":name=systemd:" in line:
            return next((part for part in reversed(line.split("/")) if part.endswith((".service", ".scope"))), "")
    return ""


def mac_marked(scope, uid, own_pid, own_pgid, pid=None, strict=False):
    """Match only the random attempt marker. Never log or persist ps environment data. strict: OSError when ps
    did not answer."""
    if not scope or not re.fullmatch("[a-f0-9]{32}", scope):
        return set()
    selector = ["-p", str(pid)] if pid else ["-U", str(uid)]
    try:
        result = subprocess.run(["ps", "eww", *selector, "-o", "pid=,pgid=,uid=,command="],
                                capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        if strict:
            raise OSError(f"ps: {type(e).__name__}") from None
        return set()
    if strict and result.returncode:
        raise OSError(f"ps: exit {result.returncode}")
    out = set()
    for line in result.stdout.splitlines() if not result.returncode else ():
        fields = line.split(None, 3)
        if len(fields) != 4 or not all(x.isdigit() for x in fields[:3]):
            continue
        proc, group, user = map(int, fields[:3])
        if proc <= 1 or proc == own_pid or group == own_pgid or user != uid:
            continue
        words = fields[3].split()
        if f"{SCOPE_ENV}={scope}".encode() not in words:
            continue
        # A launchd service has its own bootstrap service name.
        service = next((w for w in words if w.startswith(b"XPC_SERVICE_NAME=")), None)
        if service and service != os.fsencode("XPC_SERVICE_NAME=" + os.getenv("XPC_SERVICE_NAME", "0")):
            continue
        out.add(proc)
    return out


def shm_refs(pid: int, shm_root: Path = SHM_ROOT, proc_root: Path = PROC_ROOT) -> set:
    """Top-level /dev/shm entries the process has open or mapped (deleted ones are not entries any more)."""
    prefixes = {str(shm_root).rstrip("/") + "/", os.path.realpath(shm_root).rstrip("/") + "/"}
    out = set()

    def note(target: str):
        if target.endswith(" (deleted)"):
            return
        for prefix in prefixes:
            if target.startswith(prefix):
                name = target[len(prefix):].split("/", 1)[0]
                if name:
                    out.add(name)
                return

    base = proc_root / str(pid)
    try:
        for fd in os.listdir(base / "fd"):
            try:
                note(os.readlink(base / "fd" / fd))
            except OSError:
                continue
    except OSError:
        pass
    try:
        with open(base / "maps", errors="replace") as maps:
            for line in maps:
                at = line.find("/")
                if at >= 0:
                    note(line[at:].rstrip("\n"))
    except OSError:
        pass
    return out


def shm_entries(shm_root: Path = SHM_ROOT) -> dict:
    """name -> lstat result for every top-level entry of /dev/shm."""
    out = {}
    try:
        names = os.listdir(shm_root)
    except OSError:
        return out
    for name in names:
        try:
            out[name] = os.lstat(Path(shm_root) / name)
        except OSError:
            continue
    return out


# ---------------------------------------------------------------- per-task attribution and cleanup

def _locked(method):
    """Tracker methods run in worker threads (guard loop, task start / end): one at a time."""
    import functools

    @functools.wraps(method)
    def run(self, *args, **kw):
        with self.lock:
            return method(self, *args, **kw)
    return run


def _discard(tmp: Path) -> None:
    """A half-written file must not keep the last of the disk."""
    try:
        tmp.unlink()
    except OSError:
        pass


def _say(log: Callable, text: str) -> None:
    try:
        log(text)
    except (OSError, ValueError):   # the log is a file on the same full disk
        pass


class Tracker:
    """Per task: {started, ended, pgids, baseline, shm, pids}. Kept in a small JSON file so a restarted worker
    still sweeps what the previous run attributed. Every public method swallows its own errors."""

    def __init__(self, path: Path, shm_root: Path = SHM_ROOT, proc_root: Path = PROC_ROOT,
                 uid: Optional[int] = None, own_pid: Optional[int] = None, own_pgid: Optional[int] = None,
                 log: Callable[[str], None] = print, grace: float = 3.0, kill: Callable = os.kill):
        self.path = Path(path)
        self.shm_root, self.proc_root = Path(shm_root), Path(proc_root)
        self.allow_external = lambda: False
        self.uid = os.getuid() if uid is None else uid
        self.own_pid = os.getpid() if own_pid is None else own_pid
        self.own_pgid = os.getpgrp() if own_pgid is None else own_pgid
        self.log = log
        self.grace = grace
        self.kill = kill
        self.lock = threading.RLock()   # called from several worker threads (guard loop, task start / end)
        self.linux = self.proc_root.is_dir() and (self.proc_root / "self").exists()
        self.mac = not self.linux and sys.platform == "darwin"
        self.cgroup_memory = CgroupMemory(self.proc_root) if self.linux else None
        self.peer_path = None
        self.tasks: dict = self._load()

    # -- state file
    def _load(self, path=None) -> dict:
        try:
            data = json.loads((path or self.path).read_text())
            return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @_locked
    def save(self) -> None:
        """Best effort: with no room for the file the state in memory goes on, and the next save tries again."""
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self.tasks, sort_keys=True))
            os.replace(tmp, self.path)
        except OSError as e:
            _discard(tmp)
            _say(self.log, f"guard: state file not written, going on in memory: {located(e)}")

    # -- task life
    @_locked
    def start(self, tid: str, scope=None) -> None:
        self.tasks[tid] = {"started": time.time(), "ended": None, "pgids": [], "scope": scope, "tree": True,
                           "baseline": sorted(shm_entries(self.shm_root)), "shm": [], "pids": {}}
        self.save()

    @_locked
    def add_group(self, tid: str, pgid: Optional[int]) -> None:
        rec = self.tasks.get(tid)
        if rec is not None and isinstance(pgid, int) and pgid > 1 and pgid not in (self.own_pgid,) \
                and pgid not in rec["pgids"]:
            rec["pgids"].append(pgid)
            self.save()

    def _sees(self, rec) -> bool:
        return self.linux or bool(self.mac and rec.get("tree"))

    def _stat(self, pid: int):
        return proc_stat(pid, self.proc_root) if self.linux else ps_table(pid).get(pid)

    def processes(self, tid: str, table: Optional[dict] = None, live: bool = True) -> dict:
        """pid -> start of the task's live processes (never this worker, its own group, pid 1, another user)."""
        rec = self.tasks.get(tid)
        if rec is None or not self._sees(rec):
            return {}
        if table is None:
            table = proc_table(self.proc_root) if self.linux else ps_table()
        known = {int(p): s for p, s in rec.get("pids", {}).items()}
        out = {}
        below = descendants(table, rec["pgids"] if live else (),
                            {p for p, start in known.items() if p in table and table[p][1] == start})
        unit = service_unit(self.proc_root / "self") if self.linux else None
        scoped = () if self.linux else mac_marked(rec.get("scope"), self.uid, self.own_pid, self.own_pgid, strict=True)
        for pid, (pgid, start, uid, _) in table.items():
            if pid <= 1 or pid == self.own_pid or uid != self.uid or pgid == self.own_pgid:
                continue
            ours = known.get(pid) == start or pid in below or live and pgid in rec["pgids"]
            if not self.linux:
                if ours or pid in scoped:
                    out[pid] = start
            elif ((ours or marked(pid, tid, self.proc_root, rec.get("scope")))
                  and unit is not None and service_unit(self.proc_root / str(pid)) == unit):
                out[pid] = start
        return out

    @_locked
    def sample(self, tid: str, table: Optional[dict] = None, live: bool = True) -> None:
        """Note the task's processes and the /dev/shm entries they hold (new since the task started only)."""
        try:
            rec = self.tasks.get(tid)
            if rec is None or not self._sees(rec):
                return
            procs = self.processes(tid, table, live)
            baseline, shm = set(rec["baseline"]), set(rec["shm"])
            pids = dict(rec["pids"])
            for pid, start in procs.items():
                pids[str(pid)] = start
                shm |= {n for n in shm_refs(pid, self.shm_root, self.proc_root) if n not in baseline}
            # an entry named after one of the task's processes (psm_<pid>, foo.<pid>.lock, ...)
            seen = set(pids)
            for name in shm_entries(self.shm_root):
                if name not in baseline and name not in shm:
                    if any(tok in seen for tok in re.findall(r"(?<!\d)\d{3,}(?!\d)", name)):
                        shm.add(name)
            if shm != set(rec["shm"]) or pids != rec["pids"]:
                rec["shm"], rec["pids"] = sorted(shm), pids
                self.save()
        except Exception as e:   # never stops the worker
            self.log(f"guard: sample {tid} failed ({type(e).__name__})")

    @_locked
    def end_turn(self, tid, pgid):
        """Retire the group before another turn or PID reuse. Also close inherited pipes held outside it."""
        rec = self.tasks.get(tid)
        if not rec:
            return
        if pgid in rec["pgids"]:
            rec["pgids"].remove(pgid)
        try:
            if self._sees(rec):
                self.sample(tid, live=False)
                self._end(tid, live=False)
        except Exception as exc:
            self.log(f"guard: end turn {tid} failed ({type(exc).__name__})")

    @_locked
    def finish(self, tid: str) -> dict:
        """The task has ended: final look while its group still means it, then end leftovers and clear shm."""
        rec = self.tasks.get(tid)
        if rec is None:
            return {}
        self.sample(tid, live=True)
        rec["ended"] = time.time()
        out = self.reap(tid, live=True)
        self.save()
        return out

    @_locked
    def reap(self, tid: str, live: bool = False, running: Iterable[str] = ()) -> dict:
        """End the task's leftover processes, then remove its /dev/shm entries. -> {killed, removed, kept}."""
        out = {"killed": 0, "removed": 0, "kept": 0}
        rec = self.tasks.get(tid)
        if rec is None or not self._sees(rec):
            return out
        try:
            out["killed"] = self._end(tid, live)
            out["removed"], out["kept"] = self._clear_shm(tid, set(running) - {tid})
        except Exception as e:
            self.log(f"guard: cleanup of {tid} failed ({type(e).__name__})")
        if out["killed"] or out["removed"]:
            self.log(f"guard: task {tid}: ended {out['killed']} leftover process(es), "
                     f"removed {out['removed']} /dev/shm entr{'y' if out['removed'] == 1 else 'ies'}")
        return out

    def _end(self, tid: str, live: bool) -> int:
        procs = self.processes(tid, live=live)
        if not procs:
            return 0
        sent = {}
        for pid, start in procs.items():
            if self._signal(pid, start, signal.SIGTERM):
                sent[pid] = start
        pause = .05 if self.linux else .3     # one ps each time
        deadline = time.monotonic() + self.grace
        while time.monotonic() < deadline and self._left(sent):
            time.sleep(pause)
        for pid, start in self._left(sent).items():
            self._signal(pid, start, signal.SIGKILL)
        end = time.monotonic() + 2
        while time.monotonic() < end and self._left(sent):
            time.sleep(pause)
        left = self._left(sent)
        if left:
            self.log(f"guard: task {tid}: {len(left)} process(es) could not be ended")
        return len(sent) - len(left)

    def _left(self, sent: dict) -> dict:
        """Those still the same processes."""
        table = {p: self._stat(p) for p in sent} if self.linux else ps_table()
        return {p: s for p, s in sent.items() if table.get(p) and table[p][1] == s}

    def _signal(self, pid: int, start, sig: int) -> bool:
        """Signal one pid only after checking it is still the same process (start time) of this user."""
        st = self._stat(pid)
        if (not st or st[1] != start or st[2] != self.uid or pid in (self.own_pid, 1)
                or st[0] == self.own_pgid):
            return False
        if self.linux:
            unit = service_unit(self.proc_root / "self")
            if unit is None or service_unit(self.proc_root / str(pid)) != unit:
                return False
        try:
            self.kill(pid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    def _holders(self) -> dict:
        """/dev/shm entry -> pids holding it, over every process this user can see."""
        out: dict = {}
        for pid in proc_table(self.proc_root):
            for name in shm_refs(pid, self.shm_root, self.proc_root):
                out.setdefault(name, set()).add(pid)
        return out

    def _peer_claims(self):
        # Read-only protection. Never import the peer's process records into
        # this tracker: a sweep treats unknown tasks as abandoned.
        if self.peer_path is None:
            return set()
        paths = self.peer_path() if callable(self.peer_path) else [self.peer_path]
        return {name for path in paths for rec in self._load(path).values() if not rec.get("ended")
                for name in rec.get("shm", ()) if isinstance(name, str) and "/" not in name}

    @_locked
    def active_shm(self):
        names = [name for rec in self.tasks.values() if not rec.get("ended") for name in rec["shm"]]
        return [self.shm_root / name for name in (*names, *self._peer_claims())]

    def _clear_shm(self, tid: str, running: set) -> tuple:
        rec = self.tasks[tid]
        if not rec["shm"]:
            return 0, 0
        entries = shm_entries(self.shm_root)
        holders = self._holders()
        mine = set(self.processes(tid, live=False))
        claimed = {n for t in running if t in self.tasks for n in self.tasks[t]["shm"]}
        claimed.update(self._peer_claims())
        baseline = set(rec["baseline"])
        removed, kept, left = 0, 0, []
        for name in rec["shm"]:
            st = entries.get(name)
            if st is None or stat.S_ISDIR(st.st_mode):
                # Directories go through the six-hour, Git and occupancy checks in sweep_scratch.
                continue
            why = None
            if name in baseline or "/" in name or name in (".", ".."):
                why = "older than the task"
            elif st.st_uid != self.uid:
                why = "another user's"
            elif SYSTEM_SHM.search(name):
                why = "system entry"
            elif name in claimed:
                why = "claimed by a running task"
            elif holders.get(name, set()) - mine:
                why = "held by another process"
            elif holders.get(name):
                why = "still held by the task"
            if why:
                kept += 1
                left.append(name)
                continue
            path = self.shm_root / name
            if not self.allow_external():
                kept += 1
                left.append(name)
                continue
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                kept += 1
                left.append(name)
        rec["shm"] = left
        return removed, kept

    def _gone(self, tid: str) -> bool:
        try:
            return not self.processes(tid, live=False)
        except OSError:      # ps did not say: the record stays for the next sweep
            return False

    @_locked
    def sweep(self, running: Iterable[str]) -> dict:
        """Every SWEEP_SECONDS: sample running tasks; reap ended ones (also those a previous run left)."""
        running = set(running)
        total = {"killed": 0, "removed": 0, "kept": 0, "tasks": 0}
        now = time.time()
        for tid in list(self.tasks):
            rec = self.tasks[tid]
            if tid in running:
                self.sample(tid, live=True)
                continue
            if not rec.get("ended"):
                rec["ended"] = now           # the worker restarted while it ran
            out = self.reap(tid, live=False, running=running)
            total["tasks"] += 1
            for k in ("killed", "removed", "kept"):
                total[k] += out[k]
            if now - rec["ended"] > KEEP_ENDED_S or not rec["shm"] and self._gone(tid):
                self.tasks.pop(tid, None)
        self.save()
        if self.cgroup_memory is not None:
            self.cgroup_memory.record(self.log)
        return total


# ---------------------------------------------------------------- render frames

def render_dir(workdir: Path) -> Path:
    return Path(workdir) / RENDER_DIR


def make_render_dir(workdir: Path) -> Path:
    d = render_dir(workdir)
    d.mkdir(parents=True, exist_ok=True)
    if d.is_symlink():
        raise OSError("unsafe render directory")
    return d


def tmp_env(tmp: str) -> dict:
    """TMPDIR, TEMP and TMP (pytest's basetemp follows them) and uv's cache inside."""
    return {"TMPDIR": tmp, "TEMP": tmp, "TMP": tmp, "UV_CACHE_DIR": str(Path(tmp) / "uv-cache")}


def task_tmp_env(render: Path, tid: str = None, state: Path = None) -> dict:
    """One private tree per task, including retries. remove_render owns its entire lifetime.
    a path too long for the Unix sockets tools make below it (tmp_expire.TMP_MAX_LEN) gives way to a short
    /tmp/ar-<tid>-XXXXXXXX the worker records and removes when the task has ended (Worker.task_tmp_sweep)."""
    if render.is_symlink():
        raise OSError("unsafe render directory")
    tmp = tempfile.mkdtemp(prefix="tmp-", dir=render.resolve(strict=True))
    from worker import tmp_expire
    if tid and state is not None and len(tmp) > tmp_expire.TMP_MAX_LEN:
        try:
            short = tmp_expire.fallback(tid, state, Path(render).parent)
        except OSError:
            short = None
        if short:
            os.rmdir(tmp)
            tmp = short
    return tmp_env(tmp)


def exclude_from_git(workdir: Path, name: str = RENDER_DIR) -> bool:
    """A task directory that is itself a git checkout (a worktree task): keep RENDER_DIR out of `git add -A`."""
    from worker import prep
    wd = Path(workdir)
    if not (wd / ".git").exists():
        return False
    try:
        rc, out = prep._git(["rev-parse", "--git-path", "info/exclude"], cwd=wd, timeout=10)
        if rc or not out:
            return False
        path = Path(out)
        path = path if path.is_absolute() else wd / path
        line = f"/{name}/"
        text = path.read_text() if path.is_file() else ""
        if line not in text.splitlines():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(("" if not text or text.endswith("\n") else "\n") + line + "\n")
        return True
    except (OSError, ValueError):
        return False


def render_note(d: Path) -> str:
    return (f"\n\n[中间帧] 渲染等任务的中间帧、临时帧序列、缓存请写到 {d}（环境变量 {RENDER_ENV}），"
            "临时目录请用 $TMPDIR（pytest 的临时目录也跟随它），uv 缓存沿用 $UV_CACHE_DIR，勿在 /tmp 另建。"
            "任务结束后会自动删除；要交付的成品请放 outputs/。")


def _inside(root: Path, path: Path) -> bool:
    from worker.cleanup import inside
    return inside(root, path)


def remove_render(work_root: Path, workdir: Path, archive: bool = False, log: Callable = print) -> int:
    """Remove <task dir>/RENDER_DIR (evidence archived first when asked). -> bytes freed (0: nothing there)."""
    d = render_dir(workdir)
    if d.is_symlink() or not d.is_dir() or not _inside(Path(work_root), d):
        return 0
    freed = tree_bytes(d)
    if archive:
        archive_evidence(d, Path(work_root), f"{Path(workdir).name}-render", log=log)
    from worker.cleanup import _force_rmtree
    try:
        _force_rmtree(d)
    except OSError as e:
        log(f"guard: render dir of {Path(workdir).name} not removed ({type(e).__name__})")
        return 0
    return freed


def task_dirs(work_root: Path) -> list:
    """Every task / session directory: <root>/<name> and <root>/projects/<project>/<name> (hidden ones skipped)."""
    root = Path(work_root)
    out = []
    parents = [root]
    projects = root / "projects"
    if projects.is_dir() and not projects.is_symlink():
        parents += [p for p in projects.iterdir() if p.is_dir() and not p.is_symlink()]
    for parent in parents:
        try:
            for d in parent.iterdir():
                if not d.name.startswith(".") and d.name != "projects" and d.is_dir() and not d.is_symlink():
                    out.append(d)
        except OSError:
            continue
    return out


def stale_renders(work_root: Path, busy: set, archive: bool = False, log: Callable = print) -> tuple:
    """Remove the render dir of every task directory not in use. -> (count, bytes)."""
    n, freed = 0, 0
    for d in task_dirs(work_root):
        if d.name in busy or not render_dir(d).is_dir():
            continue
        got = remove_render(work_root, d, archive, log)
        if got or not render_dir(d).exists():
            n += 1
            freed += got
    return n, freed


def tree_bytes(path: Path) -> int:
    total, pending = 0, [Path(path)]
    while pending:
        p = pending.pop()
        try:
            with os.scandir(p) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            pending.append(Path(e.path))
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_blocks * 512
                    except OSError:
                        continue
        except OSError:
            continue
    return total


# ---------------------------------------------------------------- evidence

EVIDENCE_DEFAULT = "*evidence*,*.log,receipt*"
EVIDENCE_FILE_MAX = 16 * MB
EVIDENCE_ARCHIVE_MAX = 64 * MB
EVIDENCE_KEEP_MB = 512


def evidence_patterns(raw: Optional[str] = None) -> list:
    raw = os.getenv("AGENT_RUNTIME_GUARD_EVIDENCE") if raw is None else raw
    pats = [p.strip() for p in (raw or EVIDENCE_DEFAULT).split(",") if p.strip()]
    return pats or EVIDENCE_DEFAULT.split(",")


def evidence_files(src: Path, patterns: list) -> list:
    """(path, relative name) of the evidence under src: a file or a directory matching a pattern (case folded),
    symlinks never followed, credential-like names never packed."""
    found, pending = [], [(Path(src), False)]
    while pending:
        parent, hit = pending.pop()
        try:
            entries = list(os.scandir(parent))
        except OSError:
            continue
        for e in entries:
            name = e.name
            if SECRET.search(name):
                continue
            match = hit or any(fnmatch.fnmatch(name.lower(), p.lower()) for p in patterns)
            try:
                if e.is_symlink():
                    continue
                if e.is_dir():
                    pending.append((Path(e.path), match))
                elif e.is_file() and match:
                    found.append((Path(e.path), Path(e.path).relative_to(src).as_posix()))
            except (OSError, ValueError):
                continue
    return sorted(found, key=lambda f: f[1])


def archive_evidence(src: Path, work_root: Path, label: str, patterns: Optional[list] = None,
                     log: Callable = print, keep_mb: int = EVIDENCE_KEEP_MB) -> Optional[Path]:
    """Pack src's evidence into <work root>/EVIDENCE_DIR/<label>-<time>.tar.gz. None: nothing to pack (or it could
    not be packed: a failure is logged and never blocks the delete, which is what frees the disk)."""
    tmp = None
    try:
        files, total = [], 0
        for path, rel in evidence_files(Path(src), patterns or evidence_patterns()):
            size = path.stat().st_size
            if size > EVIDENCE_FILE_MAX or total + size > EVIDENCE_ARCHIVE_MAX:
                continue
            files.append((path, rel))
            total += size
        if not files:
            return None
        store = Path(work_root) / EVIDENCE_DIR
        store.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(store).free < 2 * total + 16 * MB:
            _say(log, f"guard: evidence of {label} not archived (disk too full)")
            return None
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", label)[:80] or "task"
        dest = store / f"{safe}-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}.tar.gz"
        tmp = dest.with_name("." + dest.name + ".part")
        with tarfile.open(tmp, "w:gz") as tar:
            for path, rel in files:
                tar.add(path, arcname=f"{safe}/{rel}", recursive=False)
        os.replace(tmp, dest)
        prune_archives(store, keep_mb)
        return dest
    except Exception as e:
        logging.debug("evidence archive failed", exc_info=True)
        if tmp is not None:
            _discard(tmp)
        _say(log, f"guard: evidence of {label} not archived: {located(e)}")
        return None


def prune_archives(store: Path, keep_mb: int = EVIDENCE_KEEP_MB) -> int:
    """Oldest archives go until the store is within keep_mb. -> how many went."""
    try:
        items = sorted((p for p in store.glob("*.tar.gz") if p.is_file() and not p.is_symlink()),
                       key=lambda p: p.stat().st_mtime)
    except OSError:
        return 0
    total, n = sum(p.stat().st_size for p in items), 0
    while items and total > keep_mb * MB:
        p = items.pop(0)
        total -= p.stat().st_size
        p.unlink()
        n += 1
    return n
