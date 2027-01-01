"""Prefer the least busy eligible host within a dispatch tier.

This only compares active requests for a lease. A heartbeat
alone cannot reserve an order. Pins and session bindings stay authoritative.
The old timeout API remains available, and a zero setting disables spreading.
"""
import os
from collections import deque
import threading
import time
from fractions import Fraction
from typing import Optional

from server import source_policy

WAIT_ENV = "AGENT_RUNTIME_SPREAD_WAIT_SECONDS"
DEFAULT_WAIT = 15.0
CPU_MAX = 4096
OVERLOAD = 4   # 1-minute load above this many times the cores: behind every other host of the tier

clock = time.monotonic   # tests inject their own clock

SCHEMA = """
CREATE TABLE IF NOT EXISTS host_cpu(host TEXT PRIMARY KEY, cpus INT NULL, reported_at TEXT NULL);
CREATE TABLE IF NOT EXISTS host_preparation(
    host TEXT NOT NULL, task_id TEXT NOT NULL, lease TEXT NOT NULL, at TEXT NOT NULL, ms INTEGER NOT NULL,
    PRIMARY KEY(host, task_id, lease));
CREATE TABLE IF NOT EXISTS dispatch_spread(task_id TEXT PRIMARY KEY, note TEXT NOT NULL, at TEXT NULL);
"""

_lock = threading.Lock()
_held: dict = {}   # task_id -> (first hold on the clock, host held back)


def wait_seconds() -> float:
    raw = os.environ.get(WAIT_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_WAIT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_WAIT
    return value if value > 0 else 0.0


def enabled() -> bool:
    return wait_seconds() > 0


def init(db) -> None:
    db.conn.executescript(SCHEMA)
    db.spread_offers = {}
    db.host_samples = {}   # ephemeral, at most one sample per second per host


def offered(db, task_id, worker_id):
    """Remember a yield until claim. Bound space even for cancelled orders."""
    with _lock:
        db.spread_offers.setdefault(task_id, set()).add(worker_id)
        if len(db.spread_offers) > 4096:
            db.spread_offers.pop(next(iter(db.spread_offers)))


def was_offered(db, task_id, worker_id):
    # Each requester can yield once for a backlogged order. Another busy host
    # cannot use that first yield to jump ahead of the least busy host.
    with _lock:
        return worker_id in db.spread_offers.get(task_id, ())


def claimed(db, task_id):
    with _lock:
        db.spread_offers.pop(task_id, None)


def cpus_of(report) -> Optional[int]:
    v = report.get("cpu_count") if isinstance(report, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= CPU_MAX else None


def note_cpus(db, host: str, report, at: str) -> None:
    """From the machine report in a heartbeat / registration. An older worker says nothing: unreported."""
    db.run("""INSERT INTO host_cpu(host, cpus, reported_at) VALUES(?,?,?) ON CONFLICT(host) DO UPDATE SET
              cpus=excluded.cpus, reported_at=excluded.reported_at""", host, cpus_of(report), at)


def note_resources(db, host, report, clean):
    """Use server receipt time. Do not overweight bursts of heartbeat traffic."""
    cpu = report.get("cpu_busy_pct")
    if type(cpu) not in (int, float) or not 0 <= cpu <= 100:
        cpu = None
    avail, total = clean["mem_avail_mb"], clean["mem_total_mb"]
    memory = 100 * (total - avail) / total if total and avail is not None and avail <= total else None
    load1 = report.get("load1")
    if type(load1) not in (int, float) or not 0 <= load1 < 1e6:
        load1 = None
    if cpu is None and memory is None and load1 is None:
        return
    with _lock:
        at = clock()
        samples = db.host_samples.setdefault(host, deque(maxlen=61))
        if samples and int(samples[-1][0]) == int(at):
            _, old_cpu, old_mem, old_load = samples.pop()
            load1 = load1 if load1 is not None else old_load
            cpu = cpu if cpu is not None else old_cpu
            memory = memory if memory is not None else old_mem
        samples.append((at, cpu, memory, load1))


def note_preparation(db, task, timing, at):
    """One sample per live lease. Exclude executor launch, as in task detail."""
    host = task.get("worker_host")
    if not host or not task.get("leased_at") or not timing or timing.get("launched") is not True:
        return
    steps, total = timing.get("steps_ms"), timing.get("total_ms")
    launch = steps.get("启动执行器", 0) if isinstance(steps, dict) else 0
    if type(total) is not int or type(launch) is not int or not 0 <= launch <= total <= 86400000:
        return
    db.run("INSERT OR IGNORE INTO host_preparation(host,task_id,lease,at,ms) VALUES(?,?,?,?,?)",
           host, task["id"], task["leased_at"], at, total - launch)
    db.run("""DELETE FROM host_preparation WHERE host=? AND rowid NOT IN
              (SELECT rowid FROM host_preparation WHERE host=? ORDER BY at DESC, rowid DESC LIMIT 5)""", host, host)


def measurements(db, host, cutoff):
    with _lock:
        samples = list(db.host_samples.get(host, ()))
    start = clock() - 60

    def average(index):
        values = [row[index] for row in samples if row[0] > start and row[index] is not None]
        return round(sum(values) / len(values), 1) if values else None

    prep = source_policy.fact(
        db, "preparation", host, lambda: {r["host"]: r["mean_ms"] for r in db.all(
            "SELECT host, AVG(ms) AS mean_ms FROM host_preparation WHERE at>? GROUP BY host", cutoff)},
        lambda: db.one("SELECT AVG(ms) AS mean_ms FROM host_preparation WHERE host=? AND at>?", host, cutoff)["mean_ms"])
    return dict(cpu_pct=average(1), memory_pct=average(2),
                prepare_s=round(prep / 1000, 2) if prep is not None else None)


def overload(db, host):
    """(latest 1-minute load, cores) when it is far beyond what the machine can work off, else None. CPU use does not
    show it: processes that wait for the disk or for swap count as idle time. Unknown (an older worker): None."""
    with _lock:
        samples = list(db.host_samples.get(host, ()))
    start = clock() - 60
    load1 = next((row[3] for row in reversed(samples) if row[0] > start and row[3] is not None), None)
    cores = host_cpus(db, host) if load1 is not None else None
    return (load1, cores) if cores and load1 > OVERLOAD * cores else None


def load(db, host, running, cutoff):
    stats = measurements(db, host, cutoff)
    cpu, mem, prep = stats["cpu_pct"], stats["memory_pct"], stats["prepare_s"]
    # Unknown measurements are neutral. Retain per-core spreading as a fallback
    # for older agents. Never equate missing CPU data with a completely idle host.
    if cpu is None:
        cores = host_cpus(db, host)
        cpu = min(100, 50 + 100 * running / cores) if cores else 50
    # One additional running job costs ten points, as do ten CPU percentage
    # points, twenty memory percentage points or ten seconds of preparation.
    pressure = 10 * running + cpu + (mem if mem is not None else 50) / 2
    pressure += min(prep, 60) if prep is not None else 5
    # Use the committed lease order for ties, including across server restarts.
    # Old agents without any samples retain the existing warm-cache tie break.
    last = 0
    if any(v is not None for v in stats.values()):
        # One indexed seek per distinct host inside SQLite. GROUP BY over all
        # token_leases would read the entire lease history on every offer.
        last = source_policy.fact(
            db, "last_lease", host, lambda: {r["host"]: r["last"] for r in db.all(
                """SELECT h.host,(SELECT MAX(event_id) FROM token_leases l WHERE l.host=h.host) AS last
                   FROM (SELECT DISTINCT host FROM workers) h""")},
            lambda: db.one("SELECT MAX(event_id) AS last FROM token_leases WHERE host=?", host)["last"]) or 0
    # An order of preference like the rest: with every host overloaded the least busy one still takes it at once.
    over = overload(db, host)
    return dict(stats, overload=over, score=(over is not None, round(pressure, 2), running, last))


def summary(host):
    parts = [f"{host['running']} 个任务"]
    for key, name, unit in (("cpu_pct", "CPU", "%"), ("memory_pct", "内存", "%"), ("prepare_s", "准备", " 秒")):
        if host.get(key) is not None:
            parts.append(f"{name} {host[key]:g}{unit}")
    if host.get("overload"):
        parts.append("1 分钟负载 {:g}（{} 核）".format(*host["overload"]))
    return "、".join(parts)


def host_cpus(db, host: str) -> Optional[int]:
    row = source_policy.fact(db, "cpus", host, lambda: {r["host"]: r for r in db.all("SELECT host, cpus FROM host_cpu")},
                             lambda: db.one("SELECT cpus FROM host_cpu WHERE host=?", host))
    return row["cpus"] if row else None


def score(running: int, cpus: Optional[int]) -> Fraction:
    return Fraction(running, cpus) if cpus else Fraction(running)


def label(num) -> str:
    return f"{num}#" if num is not None else "未编号机器"


def decide(me: dict, others: list, waited: Optional[float], wait: float, held_host: Optional[str] = None):
    """me / others: {"host", "num", "running", "score"}, one per machine that could take the order on the same
    tier. Returns ("take", note-or-None) or ("hold", lighter machines, lightest first)."""
    lighter = sorted((o for o in others if o["score"] < me["score"]), key=lambda o: (o["score"], o["host"]))
    n = len(others) + 1
    if not lighter:
        heavier = [o for o in others if o["score"] > me["score"]]
        if not heavier:
            return "take", None
        vs = next((o for o in heavier if o["host"] == held_host), None) or max(
            heavier, key=lambda o: (o["score"], o["host"]))
        if me.get("heavy_running") != vs.get("heavy_running"):
            return "take", (f"{label(me['num'])} 正在运行 {me['heavy_running']} 个高负载任务，"
                            f"少于 {label(vs['num'])} 的 {vs['heavy_running']} 个")
        if me["running"] >= vs["running"] or any(
                h.get(k) is not None for h in (me, vs) for k in ("cpu_pct", "memory_pct", "prepare_s")):
            why = "轮换" if isinstance(me["score"], tuple) and me["score"][:-1] == vs["score"][:-1] else "负载较低"
            return "take", (f"同档位有 {n} 台可用，按{why}选择 {label(me['num'])}（{summary(me)}），"
                            f"对比 {label(vs['num'])}（{summary(vs)}）")
        return "take", (f"同档位有 {n} 台可用，选择运行中任务较少的 {label(me['num'])}（{me['running']} 个，"
                        f"{label(vs['num'])} 为 {vs['running']} 个）")
    if waited is not None and waited >= wait:
        best = lighter[0]
        return "take", (f"同档位有 {n} 台可用，{label(best['num'])}（{best['running']} 个任务）在 "
                        f"{wait:g} 秒内未接收，由 {label(me['num'])}（{me['running']} 个任务）接收")
    return "hold", lighter


def hold(task_id: str, host: str, wait: float) -> float:
    """Start (or continue) holding this order back; returns the seconds waited so far."""
    t = clock()
    with _lock:
        for k in [k for k, (at, _) in _held.items() if t - at > wait * 4 + 60]:
            _held.pop(k, None)
        at, _ = _held.setdefault(task_id, (t, host))
    return t - at


def waited(task_id: str) -> tuple:
    """(seconds held so far or None, host first held back or None)."""
    with _lock:
        got = _held.get(task_id)
    return (clock() - got[0], got[1]) if got else (None, None)


def release(task_id: str) -> None:
    with _lock:
        _held.pop(task_id, None)


def record(db, task_id: str, note: Optional[str], at: str) -> None:
    if note:
        db.run("INSERT OR REPLACE INTO dispatch_spread(task_id, note, at) VALUES(?,?,?)", task_id, note, at)
    else:
        db.run("DELETE FROM dispatch_spread WHERE task_id=?", task_id)


def note_of(db, task_id: str) -> Optional[str]:
    row = db.one("SELECT note FROM dispatch_spread WHERE task_id=?", task_id)
    return row["note"] if row else None
