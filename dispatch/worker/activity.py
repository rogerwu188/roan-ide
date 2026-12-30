"""an earlier change (2026-12-18): is a silent task still working?

A task that prints nothing for a long time (a long test run, a build) is not stuck while the processes it started
burn CPU or write files. Before the worker ends a task for NO_PROGRESS it asks this module:

- CPU: the task's process tree (the agent and everything under it, by parent pid; on Linux also any process that
  carries the task's TASK_ENV mark, i.e. one that was started by the task and then left its parent). A process
  whose CPU time grew between two samples, or a new one that already used CPU, is activity.
- Files: anything under the task's own directory whose mtime is newer than the last progress.

Only this task's tree and directory count, never other tasks or other processes on the machine. Linux reads /proc
(exact, no subprocess); macOS and the rest use `ps` (the same columns on both). No extra dependency (psutil is not
in the worker's requirements).

The process that was last seen working (or, with none, the newest one in the tree) goes into the stop record:
its name and its command line, cut to CMD_MAX characters with values that look like secrets hidden.
"""
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

PROC_ROOT = Path("/proc")
CMD_MAX = 200
SCAN_MAX_ENTRIES = 50_000     # a file walk stops after this many entries (a huge tree must not stall the worker)
SCAN_MAX_SECONDS = 2.0
HIDDEN = "<hidden>"

# --name=value / --name value / NAME=value / -p value where the name says it is a secret
_SECRET_NAME = r"[A-Za-z0-9_.-]*(?:token|passw(?:or)?d|passwd|secret|api[_-]?key|apikey|auth|credential|private[_-]?key|access[_-]?key|session[_-]?key|cookie|bearer)[A-Za-z0-9_.-]*"
_KV = re.compile(rf"(?i)^(-{{0,2}}{_SECRET_NAME}[=:])(.+)$")
_FLAG = re.compile(rf"(?i)^-{{1,2}}{_SECRET_NAME}$")
_SHORT_PW = {"-p", "--pass"}
_URL_CRED = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/@\s:]*(?::[^/@\s]*)?@")
_HEADER = re.compile(r"(?i)^((?:authorization|x-api-key|cookie|proxy-authorization)\s*:\s*)(.+)$")
# a bare token-shaped argument: GitHub, OpenAI / Anthropic, Slack, AWS keys, JWTs, long hex / base64 blobs
_TOKEN = re.compile(r"^(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|"
                    r"xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*|"
                    r"[A-Fa-f0-9]{40,}|(?=[^/]*\d)(?=[^/]*[a-z])(?=[^/]*[A-Z])[A-Za-z0-9+_-][A-Za-z0-9+/_-]{39,}={0,2})$")


def redact_args(args: Iterable[str]) -> list:
    """The arguments with values that look like secrets replaced by <hidden>."""
    out, hide_next = [], False
    for a in args:
        a = str(a)
        if hide_next:
            out.append(HIDDEN)
            hide_next = False
            continue
        a = _URL_CRED.sub(rf"\1{HIDDEN}@", a)
        if m := _HEADER.match(a) or _KV.match(a):
            out.append(m.group(1) + HIDDEN)
        elif _FLAG.match(a) or a in _SHORT_PW:
            out.append(a)
            hide_next = True
        elif _TOKEN.match(a):
            out.append(HIDDEN)
        else:
            out.append(a)
    return out


def safe_cmdline(args: Iterable[str], limit: int = CMD_MAX) -> str:
    text = " ".join(redact_args(args))
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------- the process table

def _run(cmd: list) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def parse_cputime(text: str) -> Optional[float]:
    """ps TIME: Linux [DD-]HH:MM:SS, macOS [[HH:]MM:]SS.ss -> seconds."""
    text = text.strip()
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        if not d.isdigit():
            return None
        days = int(d)
    try:
        secs = 0.0
        for part in text.split(":"):
            secs = secs * 60 + float(part)
    except ValueError:
        return None
    return days * 86400 + secs


def ps_table(run: Callable = _run) -> dict:
    """pid -> {ppid, cpu (s), name, args} from ps (Linux and macOS take the same options)."""
    out = {}
    for line in run(["ps", "-Aww", "-o", "pid=,ppid=,time=,args="]).splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        cpu = parse_cputime(parts[2])
        if cpu is None:
            continue
        args = parts[3].split() if len(parts) > 3 else []
        out[int(parts[0])] = {"ppid": int(parts[1]), "cpu": cpu,
                              "name": os.path.basename(args[0]) if args else "?", "args": args}
    return out


def proc_table(proc_root: Path = PROC_ROOT, uid: Optional[int] = None) -> dict:
    """The same from /proc (Linux): exact CPU time (utime + stime), no subprocess. Only this user's processes:
    a task never runs as anybody else. Command lines are read later, for the few processes that need one."""
    uid = os.getuid() if uid is None else uid
    tick = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    out = {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return out
    for n in names:
        if not n.isdigit():
            continue
        d = proc_root / n
        try:
            if d.stat().st_uid != uid:
                continue
            text = (d / "stat").read_text(errors="replace")
        except OSError:
            continue
        head, _, rest = text.rpartition(")")
        fields = rest.split()
        try:
            if fields[0] in ("Z", "X"):
                continue
            out[int(n)] = {"ppid": int(fields[1]), "cpu": (int(fields[11]) + int(fields[12])) / tick,
                           "start": int(fields[19]), "name": head.split("(", 1)[-1], "args": None}
        except (IndexError, ValueError):
            continue
    return out


def proc_args(pid: int, proc_root: Path = PROC_ROOT) -> list:
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


def proc_marked(pid: int, mark: bytes, proc_root: Path = PROC_ROOT) -> bool:
    try:
        return mark in (proc_root / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return False


def tree(table: dict, root: int) -> list:
    """root and every process under it (by parent pid), root first."""
    kids: dict = {}
    for pid, p in table.items():
        kids.setdefault(p["ppid"], []).append(pid)
    out, todo, seen = [], [root], set()
    while todo:
        pid = todo.pop(0)
        if pid in seen or pid not in table:
            continue
        seen.add(pid)
        out.append(pid)
        todo.extend(sorted(kids.get(pid, [])))
    return out


# ---------------------------------------------------------------- files

def newest_mtime(path: Path, since: float, max_entries: int = SCAN_MAX_ENTRIES,
                 max_seconds: float = SCAN_MAX_SECONDS) -> Optional[tuple]:
    """(mtime, relative path) of the first entry under path modified after `since` (wall clock), else None.
    Symlinks are not followed; the walk is bounded in entries and time."""
    root = Path(path)
    try:
        if root.stat().st_mtime > since:
            return root.stat().st_mtime, "."
    except OSError:
        return None
    deadline = time.monotonic() + max_seconds
    todo, n = [str(root)], 0
    while todo:
        d = todo.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                n += 1
                if n > max_entries or time.monotonic() > deadline:
                    return None
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_mtime > since:
                    return st.st_mtime, os.path.relpath(e.path, root)
                if e.is_dir(follow_symlinks=False):
                    todo.append(e.path)
    return None


# ---------------------------------------------------------------- one task

class Activity:
    """One task's activity watch. sample() is called from the worker's watchdog (in a thread) every few seconds;
    active_since(t) answers "did the tree or the directory do anything after t (monotonic)?".
    Every method swallows its own errors: a failed look counts as no activity, never stops the worker."""

    def __init__(self, workdir, tid: Optional[str] = None, mark_env: Optional[str] = None,
                 proc_root: Path = PROC_ROOT, run: Callable = _run, linux: Optional[bool] = None,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time):
        self.workdir = Path(workdir) if workdir else None
        self.proc_root = Path(proc_root)
        self.linux = (self.proc_root / "self").exists() if linux is None else linux
        self.mark = f"{mark_env}={tid}".encode() if (tid and mark_env) else None
        self.run, self.clock, self.wall = run, clock, wall
        self.cpu: dict = {}            # (pid, start) -> cpu seconds at the last sample
        self.sampled = False           # the first look is the baseline only
        self.marked: dict = {}         # (pid, start) -> carries the task's mark (environ does not change)
        self.active_at: Optional[float] = None   # monotonic time of the last CPU growth seen
        self.last: Optional[dict] = None         # the process that grew last: {pid, name, cmdline, cpu_s}
        self.newest: Optional[dict] = None       # with none, the newest process seen in the tree
        self.file: Optional[str] = None          # the last file seen written
        self.current: set = set()                # pids in the tree at the last look

    def _table(self) -> dict:
        return proc_table(self.proc_root) if self.linux else ps_table(self.run)

    def _args(self, pid: int, p: dict) -> list:
        return p["args"] if p.get("args") is not None else (proc_args(pid, self.proc_root) or [p["name"]])

    def _describe(self, pid: int, p: dict, extra: Optional[dict] = None, root: Optional[int] = None) -> dict:
        args = self._args(pid, p)
        name = p["name"] or (os.path.basename(args[0]) if args else "?")
        return {"pid": pid, "name": name[:64], "cmdline": safe_cmdline(args), "agent": pid == root, **(extra or {})}

    def pids(self, root: Optional[int], table: dict) -> list:
        out = tree(table, root) if root and root in table else []
        if self.linux and self.mark:   # started by the task, then left its parent (daemonised, nohup &)
            known, marked = set(out), {}
            for pid, p in table.items():
                key = (pid, p.get("start"))
                hit = self.marked.get(key)
                if hit is None:
                    hit = pid > 1 and pid != os.getpid() and proc_marked(pid, self.mark, self.proc_root)
                marked[key] = hit
                if hit and pid not in known:
                    for x in tree(table, pid):
                        if x not in known:
                            known.add(x)
                            out.append(x)
            self.marked = marked
        return out

    def sample(self, root: Optional[int]) -> bool:
        """Look at the tree once. -> True when some process in it used CPU since the previous look."""
        try:
            table = self._table()
            pids = self.pids(root, table)
            now, grew, best = self.clock(), False, None
            cpu = {}
            for pid in pids:
                p = table[pid]
                key = (pid, p.get("start"))
                cpu[key] = p["cpu"]
                before = self.cpu.get(key)
                delta = p["cpu"] - before if before is not None else p["cpu"]   # new since the last look
                # the agent itself (root) only counts when nothing below it did anything: children first
                if delta > 0 and (best is None or (pid != root, delta) > (best[0] != root, best[1])):
                    best = (pid, delta)
            first, self.sampled = not self.sampled, True
            self.cpu = cpu
            self.current = set(pids)
            if pids:
                young = [x for x in pids if x != root] or pids
                newest = max(young, key=lambda x: (table[x].get("start") or 0, x))
                self.newest = self._describe(newest, table[newest], {"cpu_s": round(table[newest]["cpu"], 2)}, root)
            if best and not first:
                grew = True
                self.active_at = now
                self.last = self._describe(best[0], table[best[0]], {"cpu_s": round(table[best[0]]["cpu"], 2),
                                                                     "cpu_delta_s": round(best[1], 2)}, root)
            return grew
        except Exception:
            return False

    def files_since(self, t: float) -> Optional[str]:
        """A file under the task directory written after monotonic time t -> its relative path."""
        if not self.workdir:
            return None
        try:
            since = self.wall() - (self.clock() - t)
            hit = newest_mtime(self.workdir, since)
        except Exception:
            return None
        if hit:
            self.file = hit[1]
            return hit[1]
        return None

    def active_since(self, t: float, root: Optional[int]) -> Optional[dict]:
        """Before a NO_PROGRESS stop: did anything happen after t? -> what (for the event), or None."""
        self.sample(root)
        if self.active_at is not None and self.active_at > t:
            return {"why": "cpu", "process": self.last}
        f = self.files_since(t)
        if f:
            return {"why": "files", "file": f[:200], "process": self.last or self.newest}
        return None

    def last_process(self) -> Optional[dict]:
        """For the stop record: the process last seen working while it is still there, else the newest one in
        the tree (else the last one seen working, gone since)."""
        if self.last and self.last["pid"] in self.current:
            return self.last
        return self.newest if self.newest and self.newest["pid"] in self.current else (self.last or self.newest)
