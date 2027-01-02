"""Thread-safe, process-local lease notifications. SQLite remains authoritative."""
import asyncio
import contextvars
import re
import threading
import time
from functools import lru_cache

# Settings that decide who may take an order. A write to one of these wakes the open polls wherever it is made,
# so no editor has to remember to. Rows that change with every heartbeat, renewal or order (workers, tasks,
# adapter_usage, machine_info, worker_mem) are not here: their writers notify when admission really changes.
SETTINGS = {"machines", "machine_slots", "machine_heavy_limit", "machine_heavy_rules_log", "pool_audit", "projects",
            "project_repos", "project_repo_grants", "member_projects", "dispatcher_scopes", "dispatcher_projects",
            "merge_policy", "dispatch_policies", "worker_tokens", "repo_denials", "media_providers", "gateway_cooldown", "task_additions"}
# Inserts and deletes are significant for worker membership and merge gates too.
COLUMNS = {"workers": {"maintenance_at", "features", "capabilities", "adapters", "max_concurrency", "owner_email"},
           "merge_releases": {"state", "problem", "until"}, "merge_jobs": {"batch", "release_task", "job_id"},
           "machine_leases": {"paused_at"}, "project_sessions": {"closed_at"}, "attachments": {"status"}}
META_KEYS = {"heavy_limit_default", "heavy_limit_mode", "model_catalog", "model_policy", "claude_default_model"}
_WRITE = re.compile(r"\s*(INSERT|REPLACE|UPDATE|DELETE)\b(?:\s+OR\s+\w+)?\s+(?:INTO\s+|FROM\s+)?(\w+)(.*)", re.I | re.S)


@lru_cache(maxsize=2048)
def affects(sql):
    """True: this statement may let a waiting order go. "meta": only for one of META_KEYS."""
    m = _WRITE.match(sql)
    if not m:
        return False
    verb, table, rest = m[1].upper(), m[2].lower(), m[3]
    if table == "meta":
        return "meta"
    if table == "media_providers" and verb == "UPDATE" and re.match(r"\s*SET\s+last_status\s*=\s*\?\s+WHERE\b", rest, re.I):
        return False  # a diagnostic written after every upstream response
    if table in SETTINGS:
        return True
    if table not in COLUMNS:
        return False
    if verb != "UPDATE":
        return table in ("workers", "merge_releases", "merge_jobs")
    assigned = re.split(r"\bWHERE\b", rest, maxsplit=1, flags=re.I)[0]
    return not COLUMNS[table].isdisjoint(re.findall(r"(\w+)\s*=", assigned))


def changed(sql, args, rowcount):
    hit = rowcount and affects(sql)
    return bool(hit) and (hit is True or any(a in META_KEYS for a in args if isinstance(a, str)))


class LeaseWakeup:
    def __init__(self, dispatch=None):
        self.dispatch = dispatch
        self._lock = threading.Lock()
        self._generation = 0
        self._admission = 0
        self._waiters = set()

    def snapshot(self):
        with self._lock:
            return self._generation

    def admission(self):
        """Enqueueing another independent order leaves cached admission facts intact."""
        with self._lock:
            return self._admission

    def enqueued(self):
        self._notify(queued=True)

    def notify(self):
        self._notify(queued=False)

    def _notify(self, queued):
        if self.dispatch:
            self.dispatch.changed(queued)
        # REST, MCP and the reaper can run on different threads. Never wait on a
        # poller here: the caller may still hold the database transaction lock.
        with self._lock:
            self._generation += 1
            if not queued:
                self._admission += 1
            waiters, self._waiters = self._waiters, set()
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # this connection's event loop has already closed

    async def wait(self, generation, timeout):
        if isinstance(generation, Poll):
            try:
                await asyncio.wait_for(generation.event.wait(), timeout)
            except asyncio.TimeoutError:
                pass
            finally:
                generation.event.clear()
            return
        entry = asyncio.get_running_loop(), asyncio.Event()
        with self._lock:
            # A notification between the candidate scan and wait must also wake us.
            if generation != self._generation:
                return
            self._waiters.add(entry)
        try:
            await asyncio.wait_for(entry[1].wait(), timeout)
        except asyncio.TimeoutError:
            pass  # recheck time-based limits, heartbeats, disconnects and shutdown
        finally:
            with self._lock:
                self._waiters.discard(entry)


class Poll:
    """One open HTTP request, not a worker id (two simultaneous polls may differ)."""

    def __init__(self, worker, flags=None):
        self.loop = asyncio.get_running_loop()
        self.worker = worker
        self.wid = worker["id"]
        self.key = (self.wid, frozenset(worker["_exclude_adapters"]), frozenset(worker["_checkout_poll"]),
                    worker["_gateway_poll"], worker["_internal_poll"])
        self.flags = flags if flags is not None else {
            k: worker[k] for k in ("_checkout_poll", "_repair_poll", "_gateway_poll", "_exclude_adapters")}
        self.event = asyncio.Event()
        self.choice = None
        self.alarm = None
        self.checking = False
        self.until = 0.0

    def ready(self):
        return not self.choice and not self.checking and not self.flags.get("retired") and not self.loop.is_closed()


class Dispatch:
    """One transient index per database. No SQL and no callbacks into admission under the mutex.

    Only an awaiting request can be offered a task. A ticket never owns a lease.
    Enqueues preserve negative answers. Capacity and policy changes invalidate
    them, as does a single shared backstop. No task bodies in the negative cache.
    """

    def __init__(self, select, schedule):
        self.select = select
        self.schedule = schedule
        self.lock = threading.Lock()
        self.polls = {}
        self.misses = {}
        self.idle_keys = set()
        self.offers = {}
        self.revision = 0
        self.scheduled = None
        self.dirty = False
        self.retry_at = 0.0
        self.timer = None

    def _kick(self):
        self.idle_keys.clear()
        self.dirty = True
        if self.scheduled and not self.scheduled.is_closed():
            return
        for poll in self.polls:
            if poll.ready():
                try:
                    # A submitter can have a restricted project context. Never
                    # propagate its contextvars into another worker's admission.
                    poll.loop.call_soon_threadsafe(self._dispatch, context=contextvars.Context())
                except RuntimeError:
                    continue
                self.scheduled = poll.loop
                break

    def changed(self, queued=False):
        with self.lock:
            if not queued:
                if self.timer:
                    self.timer.cancel()
                    self.timer = None
                self.misses.clear()
                self.revision += 1
            self._kick()

    def park(self, poll):
        with self.lock:
            self.polls[poll] = None
            # Even the narrow queue read is unnecessary when the same poll
            # reconnects and no task, offer or admission condition changed.
            if poll.key not in self.idle_keys:
                self._kick()

    def remove(self, poll, *, failed=False):
        with self.lock:
            if poll not in self.polls:
                return
            del self.polls[poll]
            if poll.choice:
                tid = poll.choice["id"]
                if self.offers.get(tid) is poll:
                    del self.offers[tid]
                    if poll.alarm:
                        poll.alarm.cancel()
                    if failed:
                        self._remember(tid, poll.key)
                    else:
                        self.misses.pop(tid, None)
                    self._kick()
            if not self.polls and self.timer:
                self.timer.cancel()
                self.timer = None
                self.misses.clear()
                self.idle_keys.clear()

    def _remember(self, tid, key):
        # None is a task-wide wait, independent of worker capabilities.
        if len(self.misses) >= 4096 and tid not in self.misses:
            self.misses.pop(next(iter(self.misses)))
        self.misses.setdefault(tid, set()).add(key)

    def tick(self, backstop):
        with self.lock:
            now = time.monotonic()
            if now >= self.retry_at:
                self.misses.clear()
                self.revision += 1
                self.retry_at = now + backstop
                self._kick()
            for tid, poll in list(self.offers.items()):
                if now >= poll.until:
                    self._expire(tid, poll)
            return self.retry_at - now

    def wake_all(self, wid=None):
        """Wake requests without an offer on shutdown or when a worker leaves."""
        with self.lock:
            for poll in self.polls:
                if wid is not None and poll.wid != wid:
                    continue
                try:
                    poll.loop.call_soon_threadsafe(poll.event.set)
                except RuntimeError:
                    pass  # request loop already closed

    def _expire(self, tid, poll):
        del self.offers[tid]
        self._remember(tid, poll.key)
        poll.choice = None
        poll.event.clear()
        self._kick()

    def _timeout(self, tid, poll, until):
        with self.lock:
            if self.offers.get(tid) is poll and poll.until == until:
                self._expire(tid, poll)

    def _dispatch(self):
        asyncio.create_task(self._choose())

    async def _choose(self):
        with self.lock:
            self.dirty = False
            ready = [p for p in self.polls if p.ready()]
            held = set(self.offers)
            misses = {tid: keys.copy() for tid, keys in self.misses.items()}
            revision = self.revision
        try:
            if not ready:
                return
            # The same cold candidate and policy reads as a direct lease.
            # Keep timers, revision checks and delivery on the owning loop.
            poll, choice, blocked, expiry = await asyncio.to_thread(self.select, ready, held, misses)
            with self.lock:
                if revision != self.revision:
                    return
                for tid, key in blocked:
                    self._remember(tid, key)
                timer = self.schedule(expiry)
                if timer:
                    if self.timer and not self.timer.cancelled() and self.timer.when() <= timer.when():
                        timer.cancel()
                    else:
                        if self.timer:
                            self.timer.cancel()
                        self.timer = timer
                if not choice and not self.dirty:
                    self.idle_keys = {p.key for p in ready}
                if choice:
                    if poll not in self.polls:
                        self.dirty = True
                        return
                    poll.choice = choice
                    self.offers[choice["id"]] = poll
                    poll.until = time.monotonic() + 1
                    poll.alarm = asyncio.get_running_loop().call_later(
                        1, self._timeout, choice["id"], poll, poll.until)
                    try:
                        poll.loop.call_soon_threadsafe(poll.event.set)
                    except RuntimeError:
                        self._expire(choice["id"], poll)
                        return
                    # Normally the recipient runs before the next selection.
                    # A stalled poll must not prevent a second order going out.
                    self.dirty |= len(ready) > 1 and choice["more"]
        finally:
            with self.lock:
                self.scheduled = None
                if self.dirty:
                    self._kick()
