"""One in-memory balance observation per DB lifetime.

Bind before serving, then run the poller after listen. Manual and authorized
page refreshes share sync(). Admission reads only memory and the clock.
"""
import asyncio
from dataclasses import dataclass
import math
import sqlite3
import threading
from time import monotonic, time as utc_now

from fastapi import HTTPException

from common import config
from server import mirror_storage, site_identity as sites
from server.ha_gate import uptime


INSUFFICIENT = "SETTLEMENT_BALANCE_INSUFFICIENT"
UNAVAILABLE = "SETTLEMENT_BALANCE_UNAVAILABLE"
# Strict proof lifetime for balance displays. Admission has a separate deadline.
MAX_AGE = 30
# The primary restarts with every release and may move to the other host. A site that never switched its balance on
# does not depend on it at all, one with credit left goes on for this long without a fresh proof.
OUTAGE_GRACE = 15 * 60


class PageAccessLost(HTTPException):
    """The page caller lost access, independently of the deployment checks."""


def _duration(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


@dataclass(frozen=True)
class RefreshPolicy:
    """Seconds. disabled_grace is kept for callers of the old policy API."""
    interval: float
    max_age: float
    disabled_grace: float

    def __post_init__(self):
        if (not _duration(self.interval) or not _duration(self.max_age)
                or type(self.disabled_grace) not in (int, float)
                or not 0 <= self.disabled_grace <= self.max_age):
            raise ValueError("invalid balance observation durations")


@dataclass(frozen=True)
class Facts:
    """Last verified book, age and outcome of the last attempt are independent.

    last_enabled and observed_at are None until a verified reply. fresh is
    None without a measurable age. failed includes missing proof. disconnected
    requires a transport failure between successful local identity checks.
    """
    last_enabled: bool | None = None
    observed_at: float | None = None
    fresh: bool | None = None
    failed: bool = False
    reason: str | None = UNAVAILABLE
    disconnected: bool = False

    @property
    def expired(self):
        return self.fresh is False


def _verified(reply, classify):
    # Keep only the two public fields, with exactly the wire reader's grammar.
    if type(reply) is dict:
        if reply == {"status": "disabled"}:
            return dict(status="disabled")
        if set(reply) == {"status", "remaining"}:
            result = classify(reply["remaining"])
            if result == reply:
                return result
    return None


async def _bounded(work, timeout):
    # On Python 3.10/3.11 wait_for can swallow the listener's cancellation
    # if a thread finishes in the same event-loop turn. Keep the two signals
    # independent. aclose drains any worker that already entered _work.
    task = asyncio.create_task(work)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            raise asyncio.TimeoutError
        return task.result()
    finally:
        if not task.done():
            task.cancel()


class SettlementAdmission:
    def __init__(self, db, primary, *, max_age, clock=uptime, app=None, policy=None):
        """max_age is in seconds on a monotonic clock, including suspend on Linux."""
        if not _duration(max_age):
            raise ValueError("max_age must be a finite positive duration")
        self._db = db
        self._conn = getattr(db, "conn", None)
        self._site = getattr(db, "settlement_site", None)
        self._primary = primary
        self._main = type(self._site) is sites.Site and self._site == sites.Site("main", primary, "main")
        self._app = app
        self._policy = policy
        self._max_age = max_age
        self._hosted_link = mirror_storage.remote_hosted()
        self._grace = 86400 if mirror_storage.remote_accounting() else OUTAGE_GRACE
        self._clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        self._version = -1
        self._closed = False
        self._failed = self._disconnected = self._binding_lost = False
        self._last = self._observed_at = None
        self._loop = self._pending = None
        self._active = 0
        self._idle = threading.Event()
        self._idle.set()
        self._known, self._known_at = self._stored()

    def _now(self):
        try:
            return self._clock()
        except (OSError, ArithmeticError, TypeError, ValueError):
            return None

    def _stored(self):
        """Restore only this deployment's decision, never a fresh proof or amount."""
        if self._main:
            return None, None
        # media imports admission before site_models can be initialized.
        from server import site_models

        try:
            if self._site is None:
                # An unregistered installation can have no balance history at all.
                # Never borrow a positive book's outage allowance without an owner.
                enabled = self._conn.execute("""SELECT 1 FROM internal_balance_version
                    WHERE status IS NOT 'disabled' LIMIT 1""").fetchone()
                return ("unknown" if enabled else None), None
            if type(self._site) is not sites.Site:
                return "unknown", None
            row = self._conn.execute("""SELECT v.version,v.status,v.verified_at FROM internal_origin o
                LEFT JOIN internal_balance_version v USING(owner)
                WHERE o.primary_site=0 AND o.owner=?""", (site_models.owner(self._site),)).fetchone()
            if row is None:
                self._binding_lost = True
                return None, None
            version, status, verified_at = row
            if version is None:
                return None, None
            self._version = int(version)
            if status == "positive" and verified_at is not None:
                # Translate UTC once. Process lifetime decisions use the suspend-aware clock.
                elapsed = utc_now() - verified_at
                if 0 <= elapsed < self._grace:
                    return status, self._clock() - elapsed
            return status or "unknown", None
        except (sqlite3.Error, AttributeError, TypeError, ValueError, OSError, ArithmeticError):
            return "unknown", None

    def _attached(self, db):
        # Pin the DB lifetime as well as its immutable (name, host, instance).
        return (db is self._db and getattr(db, "settlement_admission", None) is self
                and getattr(db, "conn", None) is self._conn
                and getattr(db, "settlement_site", None) is self._site
                and (self._app is None or (self._app.db is db and self._app.PRIMARY_HOST == self._primary)))

    def _bound(self, db):
        return type(self._site) is sites.Site and self._attached(db)

    def expect_initial(self):
        """Arm before serving. Only after_listen starts the first read."""
        self._loop = asyncio.get_running_loop()
        self._pending = self._loop.create_future()

    def _release(self):
        # Under _lock. Manual publications and close may run on another thread.
        pending, self._pending = self._pending, None
        if pending is not None:
            pending.get_loop().call_soon_threadsafe(pending.set_result, None)

    async def before_submission(self, db):
        """Only a previously enabled site may need the listener's first read."""
        with self._lock:
            if self._pending is None or self._loop is not asyncio.get_running_loop():
                return
            if self._closed or not self._bound(db) or self._decision() is None:
                return
            pending = self._pending
        from server import settlement_balance

        # asyncio.wait neither cancels the shared signal on timeout nor
        # lets a disconnected client cancel the listener's observation.
        await asyncio.wait({pending}, timeout=settlement_balance.TIMEOUT)
        with self._lock:
            if self._closed or not self._bound(db):
                raise HTTPException(503, {"error_code": UNAVAILABLE})

    def _work(self, generation, operation, *args, **kwargs):
        # The work may have sat in the thread pool queue across close or replacement.
        with self._lock:
            if generation != self._generation or not self._bound(self._db):
                return None
            self._active += 1
            self._idle.clear()
        try:
            return operation(*args, **kwargs)
        finally:
            with self._lock:
                self._active -= 1
                if not self._active:
                    self._idle.set()

    async def _record(self, generation, reply, deadline, verified_at):
        """Persist a checked reply within the original deadline, outside the event loop."""
        from server import settlement_balance

        if type(reply) is not dict or type(reply.get("version")) is not int or reply["version"] < 0:
            return None, None, False
        state = reply.copy()
        version = state.pop("version")
        extra = (state.pop("meter", None),) if self._hosted_link else ()
        candidate = _verified(state, settlement_balance.classify)
        if candidate is None:
            return None, None, False
        if verified_at is None and candidate["status"] == "disabled":
            # A rejected page cannot switch management off. Keep any prior
            # decision, including the no-history default, across restart.
            return candidate, version, False
        record = asyncio.to_thread(self._work, generation, settlement_balance.record_version,
                                   self._conn, self._site, version, candidate, deadline, verified_at, *extra)
        saved = await _bounded(record, deadline - monotonic())
        return (candidate if saved else None), version, saved is False

    async def sync(self, *, verify=None):
        """One bounded refresh. Only the most recently started attempt can publish.

        A page must repeat its access checks before publication, including on
        failure. Its response comes from the winning observation via public().
        """
        with self._lock:
            if self._closed or self._main or not self._bound(self._db):
                return
            # A worker thread cannot detect the awaiting caller's own snapshot.
            try:
                busy = self._conn._lock._is_owned() or getattr(self._conn._here, "reader", None) is not None
            except AttributeError:
                self._failed = True
                self._disconnected = False
                self._release()
                return
            if busy:
                raise RuntimeError("sync requires a caller outside DB locks and snapshots")
            self._generation += 1
            generation = self._generation

        # Age from before the read. A delayed event loop must never renew a
        # result just by resuming, even if its timeout callback was delayed too.
        # media imports this module during startup. Load the ledger/relay
        # dependency only on a refresh, outside the admission path.
        from server import settlement_balance

        result = started = denied = version = None
        timeout = settlement_balance.TIMEOUT
        stale = False
        disconnected = binding_lost = False
        try:
            try:
                started = self._clock()
                verified_at = utc_now()
                deadline = monotonic() + timeout
                read = asyncio.to_thread(self._work, generation, settlement_balance.sync, self._db, self._primary,
                                         observe=True, distinguish_disconnect=self._app is not None)
                reply = await _bounded(read, timeout)
            except Exception:
                reply = None
            if verify is not None:
                try:
                    await asyncio.to_thread(verify)
                except PageAccessLost as exc:
                    # Still classify a bad frame, timeout or transport loss.
                    denied = exc
                except HTTPException:
                    binding_lost = True
                    raise
            try:
                if started is not None and 0 <= self._clock() - started < timeout:
                    disconnected = reply == {"status": "disconnected"}
                    binding_lost = reply == {"status": "unbound"}
                    stale = reply == {"status": "stale"}
                    if not (disconnected or binding_lost or stale) and reply is not None:
                        candidate, version, stale = await self._record(
                            generation, reply, deadline, verified_at if denied is None else None)
                        if 0 <= self._clock() - started < timeout:
                            result = candidate
            except settlement_balance.BindingLost:
                binding_lost = True
            except (ArithmeticError, OSError, TypeError, ValueError, RuntimeError, sqlite3.Error, asyncio.TimeoutError):
                pass
        finally:
            self._publish(generation, result, started, disconnected, denied is not None, version, stale, binding_lost)
        if denied is not None:
            raise denied

    def _publish(self, generation, result, started, disconnected, page_denied, version, stale, binding_lost):
        with self._lock:
            if self._closed:
                return
            if generation != self._generation:
                # A superseded request may have reached the primary later.
                # It cannot authorize work, but a newer book retires our proof.
                if result is not None and version > self._version:
                    self._version = version
                    self._failed = True
                    # A late disabled observation can neither grant credit nor
                    # turn a never-managed site into a blocked one.
                    if result["status"] != "disabled" or self._known not in (None, "disabled"):
                        self._known, self._known_at = "unknown", None
                return
            if not self._bound(self._db):
                result, disconnected = None, False
            elif stale or (version is not None and version < self._version):
                # Do not restart the proof clock, wake the queue or undo a
                # disconnect. A cold observer has no usable state to restore.
                self._release()
                return
            previous = self._facts()
            was_blocked = self._decision() is not None
            if binding_lost or result is not None or disconnected:
                self._binding_lost = binding_lost
            if page_denied:
                # Never publish the caller's reply or renew an existing proof.
                # Only a matching, verified reply can leave a valid observation
                # untouched. A contradiction or missing proof still invalidates it.
                if (result is not None and version == self._version and result == self._last
                        and previous.fresh and not previous.failed):
                    self._release()
                    return
                if result is not None and version > self._version and result["status"] != "disabled":
                    self._known, self._known_at = "unknown", None
                    self._version = version
                result = None
            self._failed = result is None
            self._disconnected = disconnected
            if result is not None:
                self._version = version
                self._last, self._observed_at = result, started
                self._known, self._known_at = result["status"], started
            elif self._last:
                self._last.pop("remaining", None)
            wake = was_blocked and self._decision() is None
            self._release()
        # Publish before notifying. The dispatch path may read our decision.
        if wake and not self._closed and self._bound(self._db) and hasattr(self._db, "lease_wakeup"):
            self._db.lease_wakeup.notify()

    async def run(self):
        """Periodic reads following the initial observation in after_listen."""
        interval = self._policy.interval if self._policy else self._max_age / 2
        while not self._closed and self._bound(self._db):
            await asyncio.sleep(interval)
            await self.sync()

    def close(self):
        """Invalidate in-flight reads. A closed observer is no proof of a closed book."""
        with self._lock:
            self._closed = True
            self._generation += 1
            self._release()
            if self._last:
                self._last.pop("remaining", None)

    async def aclose(self):
        self.close()
        # Cancellation of an asyncio waiter cannot stop a running SQLite/socket
        # call. No queued worker can enter _work after the generation changed.
        if not self._idle.is_set():
            await asyncio.to_thread(self._idle.wait)

    def _age(self):
        if self._observed_at is not None:
            try:
                age = self._clock() - self._observed_at
                if math.isfinite(age) and age >= 0:
                    return age
            except (OSError, ArithmeticError, TypeError, ValueError):
                pass
        return None

    def _facts(self):
        if self._main:
            return Facts(reason=None)
        age = self._age()
        fresh = None if age is None else age < self._max_age
        status = self._last["status"] if self._last else None
        enabled = None if status is None else status != "disabled"
        reason = UNAVAILABLE
        if fresh and not self._closed and not self._failed:
            reason = INSUFFICIENT if status in ("zero", "negative") else None
        return Facts(enabled, self._observed_at, fresh, self._failed, reason, self._disconnected)

    def facts(self, db) -> Facts:
        with self._lock:
            return self._facts() if self._bound(db) else Facts()

    def public(self, db):
        """For the re-authorized balance page only. Never expose historical amounts."""
        with self._lock:
            if self._bound(db) and self._last and self._facts().reason != UNAVAILABLE:
                return self._last.copy()
            return dict(status="unknown")

    def reason(self, db) -> str | None:
        """The strict proof. Whether new work may start is verdict()."""
        return self.facts(db).reason

    def _decision(self):
        """Under _lock. Only the current deployment can use its last verified status."""
        if self._binding_lost or (self._closed and not self._main):
            return UNAVAILABLE
        reason = self._facts().reason
        if reason != UNAVAILABLE:
            return reason
        if self._hosted_link and self._known is None:
            return UNAVAILABLE
        if self._known in (None, "disabled"):
            return None
        if self._known == "positive" and self._known_at is not None:
            now = self._now()
            if now is not None and 0 <= now - self._known_at < self._grace:
                return None
        return UNAVAILABLE

    def verdict(self, db) -> str | None:
        """What stops new work, including when the strict proof has expired."""
        with self._lock:
            reason = self._decision() if self._attached(db) else UNAVAILABLE
            if reason or not self._hosted_link or self._known != "positive":
                return reason
            version = self._version
        # Admission may already hold a writer transaction. Never take a DB lock
        # while holding the publication lock, and include its uncommitted events.
        from server import settlement_balance
        available = settlement_balance.credit_left(self._conn, self._site, version)
        if available is None:
            return UNAVAILABLE
        return None if available else INSUFFICIENT


def bind(app, policy: RefreshPolicy | None = None, *, clock=uptime):
    """Install synchronously, even for an unproven mirror. Never poll main."""
    db = app.db
    site = db.settlement_site
    old = getattr(db, "settlement_admission", None)
    if old is not None:
        old.close()
    if config.standalone() or (type(site) is sites.Site and site == sites.Site("main", app.PRIMARY_HOST, "main")):
        if old is not None:
            del db.settlement_admission
        return None
    observer = SettlementAdmission(db, app.PRIMARY_HOST, max_age=policy.max_age if policy else MAX_AGE,
                                   clock=clock, app=app, policy=policy)
    db.settlement_admission = observer
    return observer


async def before_submission(db):
    observer = getattr(db, "settlement_admission", None)
    if isinstance(observer, SettlementAdmission):
        await observer.before_submission(db)


def check(db):
    """Optional HTTP translation. Only the two public error codes may escape."""
    observer = getattr(db, "settlement_admission", None)
    if observer is None:
        return
    reason = balance_reason(db)
    if reason == INSUFFICIENT:
        raise HTTPException(402, {"error_code": INSUFFICIENT})
    if reason is not None:
        raise HTTPException(503, {"error_code": UNAVAILABLE})


WAIT_TEXT = {
    INSUFFICIENT: "结算余额不足，充值后自动继续。",
    UNAVAILABLE: "暂时无法核实结算余额，恢复后自动继续。",
}


def balance_reason(db) -> str | None:
    """Read the optional I/O-free decision. Only an explicit shortfall can mean insufficient funds."""
    admission = getattr(db, "settlement_admission", None)
    if admission is None:
        return None
    try:
        decision = getattr(admission, "verdict", None) or admission.reason
        reason = decision(db)
    except Exception:
        return UNAVAILABLE
    if reason is None or (type(reason) is str and reason == INSUFFICIENT):
        return reason
    return UNAVAILABLE
