"""LEASE-DIAG: bounded, in-memory, per-minute facts about worker lease polling and heartbeats.

Facts only: times, counts and fixed enums. Nothing here stores task ids, files, accounts, request
parameters, content or personal data, and nothing here changes admission, queue order, handoff,
lease selection, task timeouts or worker state. No database write is made on the /w/lease hot path.

- The inclusive 1800-second window can intersect 31 calendar minutes. Each active counter
  uses 60 (count, latest microsecond) pairs per minute, independent of request volume.
  Events in one second expire together at their latest timestamp. If all 31 minutes are
  populated, the oldest partial minute is included in the next row to preserve the 30-row API.
  At most MAX_WORKERS workers are retained (least recently seen evicted).
- Everything is in this process's memory. `start()` (server lifespan) sets the restart boundary
  (`since`); nothing before it is available and the view says so.
- `/w/heartbeat` observations are counted apart from `/w/lease` observations. A heartbeat never
  stands in for a lease poll, and the view draws no conclusion or root cause from either.
- The optional worker heartbeat report (`lease_state`) is validated strictly: exactly four fixed
  fields (limit, running, waiting, phase). Any other key or type drops the whole report.
- Re-registration (`/w/register`) discards a report from the previous process and marks the worker
  as restarted until the next fresh report.
"""
from array import array
from collections import OrderedDict
from datetime import datetime, timezone
from threading import Lock
import time
from typing import Optional

WINDOW_SECONDS = 1800
BUCKET_SECONDS = 60
MAX_BUCKETS = WINDOW_SECONDS // BUCKET_SECONDS   # 30
MAX_WORKERS = 512
REPORT_STALE_SECONDS = 60                        # four 15-second heartbeats
MAX_COUNT = 1_000_000
MAX_LIMIT = 10_000
FEATURE = "lease_diag"
PHASES = ("idle", "running", "waiting", "at_limit", "backoff")
RUNTIME_STATES = ("reported", "not_reported", "stale", "restart", "missing")
ACTIVITY_STATES = ("observed", "none_in_window")
STAMP = "%Y-%m-%dT%H:%M:%S.%fZ"
COUNT_FIELDS = ("lease_requests", "accepted", "disconnect_returns", "heartbeats")


def epoch(ts: Optional[str]) -> Optional[float]:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        try:  # Python 3.10 only accepts fractional seconds of length 3 or 6 in fromisoformat
            return datetime.strptime(ts, STAMP).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime(STAMP)


def minute_label(minute_epoch: int) -> str:
    return datetime.fromtimestamp(minute_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:00Z")


def clean_runtime(raw) -> Optional[dict]:
    """The only shape a worker report may have: four fixed fields, bounded counts, fixed enum."""
    if not isinstance(raw, dict) or set(raw) != {"limit", "running", "waiting", "phase"}:
        return None
    limit, running, waiting, phase = raw["limit"], raw["running"], raw["waiting"], raw["phase"]
    if type(limit) is not int or not 0 <= limit <= MAX_LIMIT:
        return None
    if type(running) is not int or not 0 <= running <= MAX_COUNT:
        return None
    if type(waiting) is not bool:
        return None
    if not isinstance(phase, str) or phase not in PHASES:
        return None
    return {"limit": limit, "running": running, "waiting": waiting, "phase": phase}


def _aggregate(buckets, now_epoch):
    """Derive times and counts from the same snapshot, outside the recording lock."""
    minutes = {}
    latest = dict.fromkeys(COUNT_FIELDS)
    for minute, counters in buckets.items():
        for key, slots in counters.items():
            for second in range(BUCKET_SECONDS):
                count = slots[2 * second]
                if not count:
                    continue
                at = minute + second + slots[2 * second + 1] / 1_000_000
                if not now_epoch - WINDOW_SECONDS <= at <= now_epoch:
                    continue
                if latest[key] is None or latest[key] < at:
                    latest[key] = at
                if minute not in minutes:
                    minutes[minute] = dict.fromkeys(COUNT_FIELDS, 0)
                row = minutes[minute]
                row[key] = min(MAX_COUNT, row[key] + count)
    if len(minutes) > MAX_BUCKETS:
        edge = minutes.pop(min(minutes))
        first = minutes[min(minutes)]
        for key in COUNT_FIELDS:
            first[key] = min(MAX_COUNT, first[key] + edge[key])
    return minutes, {key: stamp(at) if at is not None else None for key, at in latest.items()}


class LeaseDiagnostics:
    def __init__(self, max_workers: int = MAX_WORKERS):
        self._lock = Lock()
        self._workers: "OrderedDict[str, dict]" = OrderedDict()
        self.max_workers = max(1, int(max_workers))
        self.started_at: Optional[str] = None
        self._last_gc: Optional[float] = None
        self._watermark = self._start_epoch = None

    # ---- process boundary -------------------------------------------------

    def start(self, ts: Optional[str] = None) -> None:
        """Reset for a new server process: the restart boundary is `ts` (default: now)."""
        at = ts if isinstance(ts, str) and epoch(ts) is not None else stamp(time.time())
        with self._lock:
            self._workers.clear()
            self.started_at = at
            self._watermark = self._start_epoch = self._last_gc = epoch(at)

    def reset(self) -> None:
        with self._lock:
            self._workers.clear()
            self.started_at = None
            self._watermark = self._start_epoch = self._last_gc = None

    def worker_count(self) -> int:
        with self._lock:
            return len(self._workers)

    # ---- recording (in memory only) --------------------------------------

    def _entry(self, wid: str, at: float) -> Optional[dict]:
        self._maybe_gc(at)
        if ((self._start_epoch is not None and at < self._start_epoch)
                or at < self._watermark - WINDOW_SECONDS):
            return None
        e = self._workers.get(wid)
        if e is None:
            if len(self._workers) >= self.max_workers:
                oldest = next(iter(self._workers.values()))
                if at < oldest["seen"]:
                    return None
            e = {"seen": at, "buckets": {}, "runtime": None, "restarted": False, "registered": None,
                 "last_event": None}
            self._workers[wid] = e
        else:
            if at >= e["seen"]:
                e["seen"] = at
                self._workers.move_to_end(wid)
            self._prune(e)
        while len(self._workers) > self.max_workers:
            self._workers.popitem(last=False)
        return e

    def _empty(self, e: dict) -> bool:
        return (not e["buckets"] and e["runtime"] is None and not e["restarted"]
                and (e["registered"] is None or e["registered"] < self._watermark - WINDOW_SECONDS))

    def _prune(self, e: dict) -> None:
        cutoff = self._watermark - WINDOW_SECONDS
        if e["last_event"] is not None and e["last_event"] < cutoff:
            e["buckets"].clear()
            e["last_event"] = None
        for minute in list(e["buckets"]):
            if minute + BUCKET_SECONDS <= cutoff:
                del e["buckets"][minute]

    def _record(self, wid: str, ts: str, counter: str) -> bool:
        at = epoch(ts)
        if at is None or not isinstance(wid, str) or not wid:
            return False
        seconds, micros = divmod(round(at * 1_000_000), 1_000_000)
        minute = seconds - seconds % BUCKET_SECONDS
        index = 2 * (seconds - minute)
        with self._lock:
            e = self._entry(wid, at)
            if e is None:
                return False
            counters = e["buckets"].setdefault(minute, {})
            if counter not in counters:
                counters[counter] = array("I", [0]) * (2 * BUCKET_SECONDS)
            slots = counters[counter]
            slots[index] = min(MAX_COUNT, slots[index] + 1)
            slots[index + 1] = max(slots[index + 1], micros)
            if e["last_event"] is None or at > e["last_event"]:
                e["last_event"] = at
            return True

    def record_lease_request(self, wid: str, ts: str) -> bool:
        """An authenticated POST /w/lease arrived (one HTTP request, not a loop iteration)."""
        return self._record(wid, ts, "lease_requests")

    def record_accepted(self, wid: str, ts: str) -> bool:
        """A task lease was returned to this worker by POST /w/lease."""
        return self._record(wid, ts, "accepted")

    def record_disconnect_return(self, wid: str, ts: str) -> bool:
        """A lease handed out by /w/lease was withdrawn because the poller disconnected (POLLER_DISCONNECTED)."""
        return self._record(wid, ts, "disconnect_returns")

    def record_heartbeat(self, wid: str, ts: str) -> bool:
        """An authenticated POST /w/heartbeat arrived; never counted as a lease poll."""
        return self._record(wid, ts, "heartbeats")

    def record_runtime(self, wid: str, raw, ts: str) -> bool:
        """The optional worker heartbeat report; an invalid shape leaves the stored report untouched."""
        cleaned = clean_runtime(raw)
        at = epoch(ts)
        if cleaned is None or at is None or not isinstance(wid, str) or not wid:
            return False
        with self._lock:
            e = self._entry(wid, at)
            if (e is None or (e["registered"] is not None and at < e["registered"])
                    or (e["runtime"] is not None and at < e["runtime"]["epoch"])):
                return False
            e["runtime"] = cleaned | {"at": ts, "epoch": at}
            e["restarted"] = False
            return True

    def note_register(self, wid: str, ts: str) -> None:
        """A worker (re-)registered: a report from the previous process is no longer current."""
        at = epoch(ts)
        if at is None or not isinstance(wid, str) or not wid:
            return
        with self._lock:
            self._maybe_gc(at)
            prior = wid in self._workers
            e = self._entry(wid, at)
            if e is None or (e["registered"] is not None and at <= e["registered"]):
                return
            e["registered"] = at
            if prior and (e["runtime"] is None or at >= e["runtime"]["epoch"]):
                e["runtime"] = None
                e["restarted"] = True

    def _maybe_gc(self, now_epoch: float) -> None:
        if self._watermark is None or now_epoch > self._watermark:
            self._watermark = now_epoch
        if self._last_gc is not None and now_epoch - self._last_gc < BUCKET_SECONDS:
            return
        self._last_gc = now_epoch
        for wid in list(self._workers):
            e = self._workers[wid]
            self._prune(e)
            if self._empty(e):
                del self._workers[wid]

    # ---- read-only view ---------------------------------------------------

    def worker_view(self, wid: str, *, features=(), active_long_polls: int = 0,
                    at: Optional[str] = None) -> dict:
        """Bounded facts for one worker. `features` is the worker's advertised feature list; a worker
        that predates FEATURE is reported as not_reported, never as zero. `active_long_polls` is
        passed in from the server's live poll count (read only)."""
        now_epoch = epoch(at) if at is not None else None
        if now_epoch is None:
            now_epoch = time.time()
        try:
            polls = max(0, int(active_long_polls))
        except (TypeError, ValueError):
            polls = 0
        with self._lock:
            self._maybe_gc(now_epoch)
            e = self._workers.get(wid)
            snapshot, runtime, restarted = {}, None, False
            if e is not None:
                self._prune(e)
                snapshot = {m: {k: slots[:] for k, slots in counters.items()}
                            for m, counters in e["buckets"].items()}
                if e["runtime"] is not None and e["runtime"]["epoch"] <= now_epoch:
                    runtime = e["runtime"]
                restarted = e["restarted"] and e["registered"] <= now_epoch
                if self._empty(e):
                    del self._workers[wid]
            since = self.started_at

        buckets, latest = _aggregate(snapshot, now_epoch)
        totals = {k: min(MAX_COUNT, sum(int(b.get(k, 0)) for b in buckets.values())) for k in COUNT_FIELDS}
        minutes = [{
            "minute": minute_label(m),
            "lease_requests": int(b.get("lease_requests", 0)),
            "accepted": int(b.get("accepted", 0)),
            "disconnect_returns": int(b.get("disconnect_returns", 0)),
            "heartbeats": int(b.get("heartbeats", 0)),
        } for m, b in sorted(buckets.items()) if any(int(b.get(k, 0)) for k in COUNT_FIELDS)]
        lease_state = "observed" if totals["lease_requests"] else "none_in_window"
        heartbeat_state = "observed" if totals["heartbeats"] else "none_in_window"
        reported = None
        try:
            feature_set = set(features or ())
        except TypeError:
            feature_set = set()
        if runtime is not None:
            age = max(0, round(now_epoch - runtime["epoch"]))
            reported = {
                "state": "stale" if age > REPORT_STALE_SECONDS else "reported",
                "reported_at": runtime["at"], "age_s": age,
                "limit": runtime["limit"], "running": runtime["running"],
                "waiting": runtime["waiting"], "phase": runtime["phase"],
            }
        else:
            if FEATURE not in feature_set:
                state = "not_reported"
            elif restarted:
                state = "restart"
            else:
                state = "missing"
            reported = {"state": state, "reported_at": None, "age_s": None,
                        "limit": None, "running": None, "waiting": None, "phase": None}
        return {
            "window_seconds": WINDOW_SECONDS,
            "bucket_seconds": BUCKET_SECONDS,
            "max_buckets": MAX_BUCKETS,
            "since": since,
            "restart_boundary": "server_start",
            "lease": {
                "last_request_at": latest["lease_requests"],
                "last_accepted_at": latest["accepted"],
                "last_disconnect_return_at": latest["disconnect_returns"],
                "active_long_polls": polls,
                "requests": totals["lease_requests"],
                "accepted": totals["accepted"],
                "disconnect_returns": totals["disconnect_returns"],
                "state": lease_state,
            },
            "heartbeat": {
                "last_request_at": latest["heartbeats"],
                "requests": totals["heartbeats"],
                "state": heartbeat_state,
            },
            "minutes": minutes,
            "runtime": reported,
        }


def meta_view(diag: "LeaseDiagnostics") -> dict:
    """Window metadata shared by the admin diagnostics response (times and fixed enums only)."""
    return {"window_seconds": WINDOW_SECONDS, "bucket_seconds": BUCKET_SECONDS, "max_buckets": MAX_BUCKETS,
            "since": diag.started_at, "restart_boundary": "server_start"}


LEASE_DIAG = LeaseDiagnostics()
