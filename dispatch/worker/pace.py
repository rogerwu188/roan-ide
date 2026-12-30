"""How hard a cleanup round may work (2026-12-24, 示例工位/示例工位: a round scanned for 20 minutes beside running orders, the worker
said nothing for 332 s and was taken for offline).

- run(): the cleanup's own thread, never one of the default pool the heartbeat and the orders use.
- quiet(): git, du and the like run at the lowest CPU and I/O priority. The cleanup's own thread keeps its priority: a
  thread put to sleep while it holds the interpreter lock stops everybody.
- Pace: outside an emergency, a busy round gets BUSY_SECONDS of work within BUSY_WALL. Pressure
  sleeps count against the wall only. TimeUp is raised between files, never in the middle of a removal.
- Cursor: where the round was stopped, for the next one.

The scans call scandir() / walk() / tick() from here. Without a round (CURRENT is None) those are the plain ones."""
import asyncio
import json
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import partial
from pathlib import Path

FILES = 2000                     # looked at between two readings of the pressure
CLOCK = 0.5                      # seconds between two looks at the time: on a slow disk 2,000 files take minutes
CRITICAL_FREE = 5 << 30
CRITICAL_GAP = 300
BUSY_SECONDS = 120
BUSY_WALL = 300
DIRECTORY_SECONDS = 30           # one task directory's first try; each cut doubles the next one


def critical_room(free, total=0):
    return free < CRITICAL_FREE or free * 20 < total


REFUSED_SECONDS = 6 * 3600
PSI = Path("/proc/pressure/io")
BEAT = 0.2


def _number(key: str, default: float) -> float:
    try:
        return float(os.environ["AGENT_RUNTIME_CLEAN_" + key])
    except (KeyError, ValueError):
        return default


def busy_seconds() -> float:
    """The longest a round goes on beside running orders."""
    return _number("BUSY_SECONDS", BUSY_SECONDS)


def busy_gap() -> float:
    """From the end of one round to the start of the next, beside running orders."""
    return _number("BUSY_GAP_SECONDS", 900)


class TimeUp(Exception):
    """The round's time is over. No Keep and no OSError: nothing on the way may take it for a verdict."""


CURRENT = ContextVar("cleanup_pace", default=None)
LOW = ContextVar("low_priority", default=False)      # commands of other background work (worker/mirror_fresh.py)
_pool = None
PROGRESS = None                  # called by Pace.look with the pace, for a child process to report a sign of life
DELETE = None                    # context manager factory(path) in the cleaner process: ask before a directory goes
STOP = threading.Event()         # the parent of a cleaner process is gone: stop at once, delete nothing more


class Stopped(BaseException):
    """The parent of the cleaner process is gone. Never caught as a cleanup failure: the process ends."""


def stop() -> None:
    STOP.set()


def pool() -> ThreadPoolExecutor:
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(1, thread_name_prefix="cleanup")
    return _pool


class Workers(ThreadPoolExecutor):
    """Several scans side by side, each still within the round; one after another beside running orders."""
    def __init__(self, most: int):
        super().__init__(max_workers=1 if limited() else most)

    def submit(self, fn, *args, **kwargs):
        return super().submit(copy_context().run, fn, *args, **kwargs)


async def run(fn, *args, **kwargs):
    """asyncio.to_thread on the cleanup's own single thread."""
    call = partial(copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(pool(), call)


def one_cpu():
    """Called only in a standalone cleaner, before spawning any helper threads or Git children."""
    if hasattr(os, "sched_setaffinity"):
        cpus = os.sched_getaffinity(0)
        if len(cpus) > 1:
            os.sched_setaffinity(0, {min(cpus)})


def quiet(cmd) -> list:
    """The command at the lowest priority; what this machine does not have is left out."""
    cmd = list(cmd)
    if sys.platform == "darwin":
        return (["taskpolicy", "-b"] if shutil.which("taskpolicy") else []) + cmd
    return ((["ionice", "-c", "3"] if shutil.which("ionice") else [])
            + (["nice", "-n", "19"] if shutil.which("nice") else []) + cmd)


def gently(cmd):
    """quiet() for a command of a cleanup round; the same helpers also serve the orders."""
    return quiet(cmd) if CURRENT.get() is not None or LOW.get() else cmd


def io_pressure(path: Path = None):
    """Share of the last 10 s in which every task waited for the disk (percent); None: this system does not say."""
    try:
        found = re.search(r"^full avg10=([0-9.]+)", (path or PSI).read_text(), re.M)
        return float(found[1]) if found else None
    except (OSError, ValueError):
        return None


class LoopWatch:
    """How late the event loop is, readable from another thread while the loop is stuck."""
    def __init__(self):
        self.at, self.late, self.late_at, self.task = time.monotonic(), 0.0, float("-inf"), None

    async def beat(self):
        while True:
            self.at = time.monotonic()
            await asyncio.sleep(BEAT)
            late = time.monotonic() - self.at - BEAT
            if late > 1 or time.monotonic() - self.late_at > 2:
                self.late, self.late_at = late, time.monotonic()

    def lag(self) -> float:
        now = time.monotonic()
        return max(now - self.at - BEAT, self.late if now - self.late_at < 2 else 0.0, 0.0)

    def start(self):
        self.at = time.monotonic()
        self.task = asyncio.get_running_loop().create_task(self.beat())
        return self

    def stop(self):
        if self.task:
            self.task.cancel()


class Pace:
    def __init__(self, *, busy=None, free=None, lag=None, sleep=time.sleep):
        self.busy, self.free, self.lag, self.sleep = busy or (lambda: False), free, lag, sleep
        self.limit = busy_seconds()
        self.most = _number("IO_PRESSURE", 15)
        self.nap, self.naps = _number("PAUSE_SECONDS", 5), _number("PAUSE_MAX_SECONDS", 30)
        self.started = time.monotonic()
        self.busy_since = self.started if self.busy() else None
        self.busy_paused = 0.0
        self.work_end = self.wall_end = float("inf")
        self.clock_at = float("inf")     # the next look at the time between two looks at the pressure: directory()
        self.files = self.seen = 0       # since the last look; in all (the sign of life of cleaner.py)
        self.where = ""                  # the directory being looked at
        self.holding = threading.local()
        self.stopped = False
        self.paused = 0.0
        self._free_at, self._critical = float("-inf"), False
        self.steps, self.timers, self.marked = {}, [], self.started

    # ---- time
    def mark(self):
        """Seconds since the last mark belong to the innermost step only, so the steps add up."""
        now = time.monotonic()
        if self.timers:
            name = self.timers[-1]
            self.steps[name] = self.steps.get(name, 0.) + now - self.marked
        self.marked = now

    def begin_round(self, seconds):
        # A full round gets its full work allowance plus the same bounded rest allowance.
        self.work_end = self.started + seconds
        self.wall_end = self.work_end + (BUSY_WALL - BUSY_SECONDS)
        return self.work_end

    def critical(self) -> bool:
        now = time.monotonic()
        if self.free is not None and now - self._free_at > 2:
            try:
                sample = self.free()
                self._critical = critical_room(*sample) if isinstance(sample, tuple) else critical_room(sample)
            except OSError:
                self._critical = False
            self._free_at = now
        return self._critical

    def limited(self) -> bool:
        """Orders are running and there is still room: this round is a short one."""
        return bool(self.busy()) and not self.critical()

    def budgets(self):
        """Seconds of active work and wall time left. An order starting mid-round gets its own limits."""
        if self.stopped or STOP.is_set():
            return 0., 0.
        now = time.monotonic()
        work, wall = self.work_end - (now - self.paused), self.wall_end - now
        if not self.limited():
            self.busy_since = None
        else:
            if self.busy_since is None:
                self.busy_since, self.busy_paused = now, self.paused
            elapsed = now - self.busy_since
            work = min(work, self.limit - elapsed + self.paused - self.busy_paused)
            wall = min(wall, BUSY_WALL - elapsed)
        return max(0., work), max(0., wall)

    def remaining(self) -> float:
        return min(self.budgets())

    def over(self) -> bool:
        return self.remaining() <= 0

    # ---- pressure
    def pressed(self) -> bool:
        full = io_pressure()
        return (full is not None and full > self.most) or (self.lag is not None and self.lag() > 1)

    def rest(self) -> None:
        """5 s at a time, at most 30, while the machine is behind."""
        if getattr(self.holding, "hurry", 0):
            return
        if self.nap <= 0:
            return
        count = int(self.naps / self.nap)
        if self.critical():
            count = (count + 1) // 2
        for _ in range(count):
            work, wall = self.budgets()
            # Keep enough wall time for the work promised to this pass, including the rescues.
            spare = wall - work if wall != float("inf") else wall
            if work <= 0 or spare <= 0 or not self.pressed():
                break
            began = time.monotonic()
            with step("waiting", self):
                self.sleep(min(self.nap, spare))
            self.paused += time.monotonic() - began
            self.seen += 1

    def look(self) -> None:
        if STOP.is_set():
            raise Stopped
        self.files = 0
        self.rest()
        report = PROGRESS
        if report is not None:
            report(self)
        if STOP.is_set():
            raise Stopped
        if self.over() and not getattr(self.holding, "depth", 0):
            raise TimeUp

    def tick(self, n: int = 1) -> None:
        if STOP.is_set():
            raise Stopped
        self.files += n
        self.seen += n
        if self.files >= FILES:
            self.look()
        elif (now := time.monotonic()) >= self.clock_at:
            self.clock_at = now + CLOCK
            if self.over() and not getattr(self.holding, "depth", 0):
                raise TimeUp

    def count(self, entries):
        for entry in entries:
            self.tick()
            yield entry


def work_now():
    clock = CURRENT.get()
    return time.monotonic() - (clock.paused if clock else 0.)


@contextmanager
def window(policy, fraction=1., *, first=False):
    """A slice of the smaller budget, enforced inside file walks and child commands as well."""
    clock, prior, now = CURRENT.get(), policy.deadline, work_now()
    available = float("inf") if prior is None else max(0., prior - now)
    wall = float("inf")
    if clock:
        old_work, old_wall = clock.work_end, clock.wall_end
        work, wall = clock.budgets()
        available = min(available, work, wall)
    end = now + available * fraction
    wall_end = time.monotonic() + wall * fraction
    if first:
        # Eligibility and low-space eviction share one first pass.
        if not hasattr(policy, "first_cut"):
            policy.first_cut = end, wall_end
        end, wall_end = policy.first_cut
    if clock:
        clock.wall_end, clock.work_end = min(old_wall, wall_end), min(old_work, end)
    if end != float("inf"):
        policy.deadline = end
    try:
        yield
    finally:
        if clock:
            clock.work_end, clock.wall_end = old_work, old_wall
        policy.deadline = prior
        policy.partial = getattr(policy, "partial", False) or policy.timed_out
        policy.timed_out = (prior is not None and work_now() >= prior) or over()


@contextmanager
def step(name, clock=None):
    """What the time of a round went into (the receipt's parts of the delete step)."""
    clock = clock or CURRENT.get()
    if clock is None:
        yield
        return
    clock.mark()
    clock.timers.append(name)
    try:
        yield
    finally:
        clock.mark()
        clock.timers.pop()


def directory_seconds(tries) -> float:
    return _number("DIRECTORY_SECONDS", DIRECTORY_SECONDS) * 2 ** min(tries, 8)


def share(policy, fraction) -> float:
    """That part of the work left in this pass."""
    clock = CURRENT.get()
    left = clock.budgets()[0] if clock else float("inf")
    return fraction * (left if policy.deadline is None else max(0., min(left, policy.deadline - work_now())))


@contextmanager
def directory(policy, seconds):
    """One directory's own share of the pass. Its TimeUp says nothing about the others: afterwards policy.timed_out
    is true only when the pass itself is over."""
    clock, prior, was, now = CURRENT.get(), policy.deadline, policy.timed_out, work_now()
    work = float("inf") if prior is None else max(0., prior - now)
    if clock:
        old_work, old_wall = clock.work_end, clock.wall_end
        active, wall = clock.budgets()
        work = min(work, active)
        # The rests of this directory come out of the pass in proportion.
        share = seconds * max(1., wall / work) if 0 < work < float("inf") and wall < float("inf") else wall
        # Only here is a cut one tried again with twice the time, so only here the time is looked at that often.
        old_look, clock.clock_at = clock.clock_at, time.monotonic() + CLOCK
        clock.work_end = min(old_work, now + min(work, seconds))
        clock.wall_end = min(old_wall, time.monotonic() + min(wall, share))
    policy.deadline = now + min(work, seconds)
    try:
        yield
    finally:
        if clock:
            clock.work_end, clock.wall_end, clock.clock_at = old_work, old_wall, old_look
        policy.deadline = prior
        policy.timed_out = was or (prior is not None and work_now() >= prior) or over()


@contextmanager
def phase(policy, name):
    """Accumulate disjoint slices of a step, including its deliberate sleeps."""
    row = policy.phases.setdefault(name, dict(processed=0, removed=0, freed_bytes=0, seconds=0., paused_s=0.))
    clock = CURRENT.get()
    began, paused = time.monotonic(), clock.paused if clock else 0.

    def totals():
        summary = getattr(policy, "finished", {})
        return (summary.get("removed", 0) + summary.get("checkout_removed", 0),
                sum(summary.get(k, 0) for k in ("freed_bytes", "checkout_freed_bytes", "promisor_freed_bytes")))

    removed, freed = totals()
    try:
        yield row
    finally:
        after, size = totals()
        row["removed"] += after - removed
        row["freed_bytes"] += size - freed
        row["paused_s"] += clock.paused - paused if clock else 0.
        row["seconds"] += time.monotonic() - began


def report(policy):
    rows = []
    for name, stats in policy.phases.items():
        missed = [Path(p).name for p, step in policy.missed.items() if step == name]
        seconds, paused = stats["seconds"], stats["paused_s"]
        rows.append(dict(stats, step=name, seconds=round(seconds, 3), paused_s=round(paused, 3),
                         work_s=round(max(0., seconds - paused), 3), not_reached=missed))
        policy.log(f"cleanup: {name} 用时 {seconds:.1f}s，让路 {paused:.1f}s，处理 {stats['processed']} 个，"
                   f"删除 {stats['removed']} 个，释放 {stats['freed_bytes'] / 2**30:.3f} GiB，没轮到 {missed}"
                   + (f"，各步秒数 {stats['parts']}" if stats.get("parts") else ""))
    return {"cleanup_steps": rows, "kept_outputs": policy.output_events}


def tick(n: int = 1) -> None:
    pace = CURRENT.get()
    if pace is not None:
        pace.tick(n)


def checkpoint(where="") -> None:
    """Before each directory: TimeUp when the round is over, a rest when the machine is behind."""
    if STOP.is_set():
        raise Stopped
    pace = CURRENT.get()
    if pace is not None:
        pace.where = str(where)
        pace.look()


def over() -> bool:
    pace = CURRENT.get()
    return pace is not None and pace.over()


def limited() -> bool:
    pace = CURRENT.get()
    return pace is not None and pace.limited()


def cut() -> bool:
    """A command that was stopped, was stopped by the end of the round."""
    pace = CURRENT.get()
    return pace is not None and not getattr(pace.holding, "depth", 0) and pace.over()


def left(seconds: float) -> float:
    """What one command may take of the round."""
    pace = CURRENT.get()
    if pace is None or getattr(pace.holding, "depth", 0):
        return seconds
    return max(1.0, min(seconds, pace.remaining()))


@contextmanager
def steady(hurry=False):
    """Something is being changed or deleted: it is finished, whatever the time. hurry: and without a rest."""
    pace = CURRENT.get()
    if pace is None:
        yield
        return
    held = pace.holding
    held.depth, held.hurry = getattr(held, "depth", 0) + 1, getattr(held, "hurry", 0) + bool(hurry)
    try:
        yield
    finally:
        held.depth, held.hurry = held.depth - 1, held.hurry - bool(hurry)


@contextmanager
def deleting(path):
    """In the cleaner process: the parent is asked before any directory is removed, and holds it meanwhile."""
    if STOP.is_set():
        raise Stopped
    factory = DELETE
    if factory is None:
        yield
        return
    with factory(Path(path)):
        yield


@contextmanager
def scandir(path):
    with os.scandir(path) as entries:
        pace = CURRENT.get()
        yield entries if pace is None else pace.count(entries)


def walk(top, **options):
    for row in os.walk(top, **options):
        tick(1 + len(row[1]) + len(row[2]))
        yield row


def nested_git(repo: Path):
    """Every .git below a checkout (repo.rglob(".git"), counted)."""
    for parent, dirs, files in walk(repo, followlinks=False):
        for name in (*dirs, *files):
            if name == ".git":
                yield Path(parent, name)


class Cursor:
    """<work root>/.state/cleanup-cursor.json: the steps an interrupted round has behind it and the directory it was
    stopped at. Only short rounds (beside orders) go by it; one that gets through everything starts afresh."""
    TRIES = 2        # a directory that did not fit into this many rounds comes after all the others

    def __init__(self, root: Path = None, kind: str = "full"):
        self.file = Path(root) / ".state/cleanup-cursor.json" if root else None
        self.kind, self.data = kind, {}
        self.interrupted = set()
        try:
            data = json.loads(self.file.read_text()) if self.file else {}
            if isinstance(data, dict):
                self.data = data
        except (OSError, ValueError):
            pass
        rows = self.data.get(kind)
        self.row = rows if isinstance(rows, dict) else {}
        self.data[kind] = self.row
        queue = self.data.get("pending", self.row.get("pending"))
        self.ranks = {n: i for i, n in enumerate(queue) if isinstance(n, str)} if isinstance(queue, list) else {}
        if self.data.get("limits") != 1:
            # Counted before a directory had a time of its own: whole rounds then ended in the first one.
            for row in self.data.values():
                if isinstance(row, dict):
                    row.pop("tries", None)
            self.data["limits"] = 1
        if not isinstance(self.row.get("steps"), list):
            self.row["steps"] = []
        if not isinstance(self.row.get("tries"), dict):
            self.row["tries"] = {}

    def due(self, step: str) -> bool:
        return not (limited() and step in self.row["steps"])

    def done(self, step: str) -> None:
        if step not in self.row["steps"]:
            self.row["steps"].append(step)

    def rank(self, name):
        return self.ranks.get(name, len(self.ranks))

    def prioritize(self, names):
        """Unvisited names stay in queue order even when the next round runs in a new process."""
        return sorted(names, key=self.rank)

    def order(self, names) -> list:
        """The one the last round was stopped at, those after it, those before it; what never fits last."""
        if not limited():
            return self.prioritize(names)
        at, tries = self.row.get("at") or "", self.row["tries"]
        slow = {n for n in names if tries.get(n, 0) >= self.TRIES}
        return self.prioritize(sorted(names, key=lambda n: (n in slow, n < at, n)))

    def slow(self, name: str) -> bool:
        return self.row["tries"].get(name, 0) >= self.TRIES

    def tries(self, name: str) -> int:
        """Cuts in any kind of round: a directory keeps its longer time when a quick and a full sweep alternate."""
        rows = (row.get("tries") for row in self.data.values() if isinstance(row, dict))
        counts = (row.get(name, 0) for row in rows if isinstance(row, dict))
        return max((n for n in counts if type(n) is int), default=0)

    def refused(self, name: str) -> bool:
        """Looked at and kept within the last hours: only the order goes by it, after what was not looked at."""
        rows = self.data.get("refused")
        at = rows.get(name) if isinstance(rows, dict) else None
        return type(at) in (int, float) and 0 <= time.time() - at < REFUSED_SECONDS

    def refuse(self, name: str) -> None:
        rows = self.data.get("refused")
        rows = self.data["refused"] = rows if isinstance(rows, dict) else {}
        rows.pop(name, None)
        rows[name] = int(time.time())
        for old in list(rows)[:-500]:
            del rows[old]

    def at(self, name: str) -> None:
        self.row["at"] = name

    def cut(self, name: str, at=True) -> None:
        """The time ran out inside this directory (at=False: this step)."""
        if at:
            self.row["at"] = name
            self.interrupted.add(name)
        tries = self.row["tries"]
        tries[name] = tries.get(name, 0) + 1
        for old in list(tries)[:-200]:
            del tries[old]

    def save(self, finished: bool) -> None:
        if not finished and "pending" in self.row:
            # A very large directory interrupted mid-walk must not strand every unvisited one behind it.
            self.row["pending"].sort(key=self.interrupted.__contains__)
        if "pending" in self.row or finished:
            # A quick and a full sweep may alternate. Only their non-task steps have separate cursors.
            self.data["pending"] = [] if finished else self.row["pending"]
        if finished:
            self.row.clear()
            self.row.update(steps=[], tries={})
        if self.file is None:
            return
        try:
            self.file.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            os.replace(tmp, self.file)
        except OSError:
            pass
