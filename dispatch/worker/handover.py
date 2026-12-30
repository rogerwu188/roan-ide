"""Worker end of the private ar.py control channel. Task ownership never moves."""
import asyncio
import fcntl
import json
import os
import socket
import time
from pathlib import Path

import httpx

from common.sessions import session_dir_name
from worker import cloud_space, generations, prep, resguard, trial, upgrade
from worker.procstate import ProcState
from worker.supervisor import CLEANUP_TIMEOUT, encode, FAILED, PREFLIGHT_FAILED, START_TIMEOUT, SWITCH_TIMEOUT, UNHEALTHY

DIRECTORY_RENEW_SECONDS = 15
SWEEP_REPORT_SECONDS = 10
ALIVE_SECONDS = 15
LAG_SECONDS = 5     # the event loop did not turn for this long: hear the launcher before taking any order
LAUNCHER_LATE = 24 * 3600   # an entry program that has been behind for so long is reported
BEAT_WAIT = 40      # a release restarts the server in seconds; with register() inside START_TIMEOUT


class Control:
    def __init__(self, worker, reader, writer, boot):
        self.w, self.reader, self.writer = worker, reader, writer
        self.base = Path(boot["base"])
        self.python = boot["python"]
        self.expected = boot["worker_id"]
        self.candidate = bool(self.expected)
        self.target = boot["target"]
        self.replacement = bool(boot.get("replacement"))   # for a poller that died, not a new release
        self.active = not self.candidate
        self.paired = self.candidate    # a handover is in progress: no proposal now
        # A launcher that keeps several earlier generations says so. An older one has only this worker and its peer.
        self.multi = bool(boot.get("generations"))
        self.drainers, self.full = 0, False
        self.orphaned = []      # slots whose worker died: its agents are ended before this one polls
        self.yielding = self.retire = False
        self.error = self.failed_target = None
        self.changed = asyncio.Event()
        self.peer_ids, self.peer_dirs, self.peer_held = set(), set(), set()   # of all other generations
        self.waiting = set()    # own orders which wait for a directory of another generation
        self.peer_onboarding = False
        self.reservations = {}
        self.orders = {}        # task -> {attempt, leased_at}, which lease of it this process works on
        self.failures = 0       # tries of the pending target that did not work out
        self.staging = self.resumed = False
        self.checking = None    # target being downloaded or checked before staging
        self.refused = trial.refused(self.base) or {}   # the version this machine went back from
        self.launcher = None    # {since, version} of the entry program while its code is not the one that runs here
        self.launcher_tried, self.launcher_retry_at = False, 0.0
        self.alongside = None   # a target that is staged although nothing runs
        self.restoring = False
        # From before the candidate is requested until the handover has ended either way: no new cleanup here.
        self.preparing = False
        self.cleanup_deferred = False   # a cleanup came due while it was held
        self.began, self.yield_at, self.reporter = time.monotonic(), None, None
        self.turned_at, self.pulse_task, self.synced = time.monotonic(), None, asyncio.Event()

    def log(self, event, **fields):
        fields = dict(pid=os.getpid(), elapsed=f"{time.monotonic() - self.began:.1f}s",
                      cleaning=self.sweeping(), **fields)
        self.w.tracker.log(f"handover: {event} " + " ".join(f"{k}={v}" for k, v in fields.items()))

    @classmethod
    async def connect(cls, w):
        sock = socket.socket(fileno=int(os.environ.pop("_AR_CONTROL_FD")))
        sock.set_inheritable(False)
        fd = int(os.environ.pop("_AR_STATE_FD"))
        os.set_inheritable(fd, False)
        # All children keep the same locked open file description. A new
        # launcher cannot run startup cleanup while either worker survives.
        if not os.path.samestat(os.fstat(fd), w.procs.path.with_suffix(".lock").stat()):
            raise RuntimeError("worker state changed while starting")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reader, writer = await asyncio.open_connection(sock=sock)
        boot = json.loads(await reader.readline())
        self = cls(w, reader, writer, boot)
        self.lock = os.fdopen(fd, "a")
        prep.writer_gate = w.procs.path.with_suffix(".mirrors.lock")
        self.slot, self.home, self.guard_name = boot["slot"], w.procs.path.parent, w.tracker.path.name
        if self.slot:
            own = generations.directory(self.home, self.slot)
            w.procs = ProcState(own / w.procs.path.name)
            prior = w.tracker
            w.tracker = resguard.Tracker(own / self.guard_name, log=prior.log)
            w.tracker.allow_external = getattr(prior, "allow_external", w.tracker.allow_external)
        w.tracker.peer_path = self.guards
        w.self_recovered = boot.get("recovered")
        self.listener = asyncio.create_task(self.receive())
        if self.multi:
            self.pulse_task = asyncio.create_task(self.pulse())
        return self

    async def pulse(self):
        """Says that the event loop turns, whatever the network does. The launcher takes over if it stops."""
        sent = float("-inf")
        while True:
            now = time.monotonic()
            if not self.lagging():      # else step() asks first
                self.turned_at = now
            if now - sent >= ALIVE_SECONDS and (self.active or self.retire):
                sent = now
                self.alive()
            await asyncio.sleep(min(1, ALIVE_SECONDS))

    def alive(self):
        """Also said at once after each registration: from then on the launcher can watch over this process."""
        code = getattr(self.w, "code", None) or {}
        self.send("alive", worker_id=self.w.worker_id, code=code.get("sha") or self.w.installed_code, always=True,
                  self=getattr(self.w, "self_stats", None))

    def lagging(self):
        """The loop was blocked (or the machine asleep) until just now. The poll right may have gone since."""
        return self.multi and time.monotonic() - self.turned_at > LAG_SECONDS

    async def caught_up(self):
        while self.lagging():
            self.synced.clear()
            self.send("sync")
            await self.synced.wait()
            self.log("event loop was blocked, now up to date with the launcher")

    def guards(self):
        """The shared memory records of the other generations."""
        return [generations.directory(self.home, n) / self.guard_name
                for n in generations.existing(self.home) if n != self.slot]

    def send(self, op, /, **fields):
        self.writer.write(encode(op, **fields))

    def snapshot(self):
        names = set().union(*self.reservations.values())
        held = set().union(*(v for tid, v in self.reservations.items() if tid not in self.waiting))
        lane = getattr(self.w, "openai_lane", None)
        return dict(orders={tid: self.orders[tid] for tid in self.w.running if tid in self.orders},
                    ids=list(self.w.running), dirs=list(names), waiting=list(names - held),
                    busy=bool(self.w.running or (lane and (lane.jobs or lane.polling))),
                    onboarding=self.w.onboarding_active(),
                    sweeping=self.sweeping(), cleanup_due=self.cleanup_due(),
                    upgrading=bool(self.w.pending_target() and (self.trying() or not self.error)
                                   and self.refused.get("target") != self.w.pending_target() and not getattr(self.w, "upgrade_blocked", None)
                                   and time.monotonic() >= self.w.upgrade_retry_at),
                    admission_paused=self.w.admission_paused,
                    maintenance=self.w.maintenance)

    def cleanup_due(self):
        """The cleanup held back here, for whichever generation polls next. None: nothing is due."""
        if self.cleanup_deferred or self.w.cleanup_requested.is_set():
            return {"id": self.w.cleanup_id or self.w.cleanup_running}
        return None

    def take_cleanup(self, due):
        if due:
            self.w.cleanup_id = self.w.cleanup_id or due.get("id")
            self.w.cleanup_requested.set()

    def update(self):
        if self.paired or self.multi:
            self.send("snapshot", snapshot=self.snapshot())

    def peer(self, snapshot):
        previous = self.peer_dirs
        self.peer_ids = set(snapshot.get("ids", ()))
        self.peer_dirs = set(snapshot.get("dirs", ()))
        self.peer_held = set(snapshot.get("held", self.peer_dirs))
        self.peer_onboarding = bool(snapshot.get("onboarding"))
        self.w.busy_dirs.update(self.peer_dirs)
        self.unprotect(previous)

    def unprotect(self, names):
        # A continuation and its previous turn can reserve the same session
        # while the previous agent is still finishing its local cleanup.
        preparing = getattr(self.w, "_cloud_preparing", {})
        held = [v for tid, v in self.reservations.items() if tid not in preparing]
        self.w.busy_dirs.difference_update(names.difference(self.peer_dirs, *held))

    def release(self, tid):
        self.orders.pop(tid, None)
        getattr(self.w, "_cloud_preparing", {}).pop(tid, None)
        self.unprotect(self.reservations.pop(tid, set()))
        self.update()

    def fail(self, target, code):
        if not target or target != self.w.pending_target():
            return   # a late failure of an older release must not delay the new one
        self.failed_target, self.error = target, code
        self.failures += 1
        pause = min(3600, 600 * 2 ** min(3, self.failures - 1))
        self.w.upgrade_retry_at = time.monotonic() + pause
        self.w.upgrade_failed = True
        self.w.upgrade_first_since = None       # cleanups have their turn until the next try
        self.w.git_checked = None
        self.w.tracker.log(f"parallel upgrade failed: {code}; attempt {self.failures}, next in {pause // 60} min; "
                           "continuing on previous version")
        try:
            self.tries_file().parent.mkdir(mode=0o700, exist_ok=True)
            trial._write(self.tries_file(), dict(target=target, code=code, count=self.failures,
                                                 retry_at=time.time() + pause))
        except OSError:
            pass    # only a fresh process of this version would count from one again

    def tries_file(self):
        return self.base / upgrade.RUNTIME_DIR / "attempts.json"

    def resume(self):
        """A fresh process of the same version goes on with the tries of the one before it, not from the first."""
        target = self.w.pending_target()
        if not self.replacement or self.resumed or not target:
            return
        self.resumed = True
        row = trial._read(self.tries_file()) or {}
        count, code, retry_at = (row.get(k) for k in ("count", "code", "retry_at"))
        if (row.get("target") == target and type(count) is int and 0 < count < 1 << 31
                and code in (FAILED, SWITCH_TIMEOUT, UNHEALTHY, CLEANUP_TIMEOUT, PREFLIGHT_FAILED)
                and isinstance(retry_at, (int, float))):
            self.failures, self.failed_target, self.error = count, target, code
            self.w.upgrade_retry_at = time.monotonic() + min(3600, max(0, retry_at - time.time()))
            self.w.upgrade_failed = True

    def trying(self):
        # paired also covers a failed candidate still leaving and a replacement of the same release.
        target = self.w.pending_target()
        return bool(target and (self.checking == target or (self.staging or self.preparing) and self.target == target)
                    and time.monotonic() >= self.w.upgrade_retry_at)

    def attempt_report(self):
        """With upgrade_error: which try failed, and whether the next one is on its way."""
        return {"attempt": self.failures, "trying": self.trying()} if self.failures else {}

    def look_at_launcher(self):
        """A handover leaves the entry installation, and with it the launcher, as it was. Since when is kept there."""
        path = self.base / upgrade.RUNTIME_DIR / "launcher.json"
        if upgrade.INSTALL_DIR == self.base:
            path.unlink(missing_ok=True)
            return
        try:
            since = float(json.loads(path.read_text())["since"])
        except (OSError, ValueError, TypeError, KeyError):
            since = time.time()
            try:
                path.write_text(json.dumps({"since": since}))
            except OSError:
                pass
        code = (upgrade.git_state(self.base) or {}).get("sha") or (upgrade.installed(self.base) or {}).get("sha256")
        self.launcher = {"since": since, "version": upgrade.read_version(code, self.base) or ""}

    def launcher_report(self):
        late = self.launcher and time.time() - self.launcher["since"] >= LAUNCHER_LATE
        return {"supervisor_version": self.launcher["version"], "supervisor_pending": True} if late else {}

    async def stage(self):
        self.staging = True
        try:
            await self._stage()
        finally:
            self.staging = False

    async def _stage(self):
        """Worker.upgrade_first keeps new cleanups back meanwhile. One that is running ends at a safe point; if it
        does not in time, that is a failed try like any other: said, and repeated later."""
        w = self.w
        pkg = w.upgrade_to
        target = pkg["sha256"] if pkg else w.git_to
        if not target or self.paired or self.full or not self.active or time.monotonic() < w.upgrade_retry_at:
            return
        idle_cleanup = not w.parallel_work() and self.sweeping()
        self.target = target
        try:
            data = None
            if pkg:
                response = await w.http.get(w.url + "/install/worker.tar.gz", timeout=120)
                response.raise_for_status()
                data = response.content
            name = await asyncio.to_thread(upgrade.stage, self.base, target, w.online_version, pkg, data,
                                           default_python=self.python)
            until = None
            while True:
                hold = w.upgrade_hold(busy_ok=True)
                stale = (target != w.pending_target() or self.paired or self.full or not self.active or self.yielding
                         or (not idle_cleanup and not self.error and self.alongside != target and not w.parallel_work()) or w.stopping
                         or hold not in (None, "cleaning"))
                if stale or not self.sweeping():
                    break
                if hold is None and until is None:
                    until = time.monotonic() + START_TIMEOUT
                if until is not None and time.monotonic() >= until:
                    stale = "cleaning"
                    self.log("cleanup does not stop")
                    self.fail(target, CLEANUP_TIMEOUT)
                    break
                w.cut_cleanup(force=hold is None)
                await asyncio.sleep(0.25)
            if stale:
                try:
                    await asyncio.to_thread(upgrade.discard, self.base, name)
                except Exception as e:
                    # Retirement cannot turn the same attempt into another failed start.
                    self.log("runtime retirement deferred", exception=type(e).__name__)
                return
            # No await between the last sweeping() and this: a cleanup cannot start in between.
            self.preparing = self.paired = True
            self.began, self.yield_at = time.monotonic(), None
            self.log("preparing, new cleanups wait")
            self.update()
            self.send("start", name=name, target=target, worker_id=w.worker_id)
        except upgrade.Blocked as e:
            if target == w.pending_target():
                w.upgrade_blocked, w.upgrade_retry_at = str(e)[:200], time.monotonic() + 600
        except Exception as e:
            self.preparing = self.paired = False
            self.log("candidate not prepared", exception=type(e).__name__)
            if target == w.pending_target():
                self.fail(target, PREFLIGHT_FAILED if isinstance(e, httpx.HTTPError) else FAILED)

    async def report_sweep(self):
        """Independent of the poll loop, which may be waiting for its last lease response."""
        while self.yielding:
            if self.sweeping():
                self.send("snapshot", snapshot=self.snapshot())
            await asyncio.sleep(SWEEP_REPORT_SECONDS)

    def failure(self, op, code):
        """The launcher outlives upgrades of this file. One without SWITCH_TIMEOUT calls every failure before the
        switch a failed start, although it asks for the poll right only once the candidate is ready."""
        if op == "failed" and code == FAILED and self.yield_at is not None:
            return SWITCH_TIMEOUT if time.monotonic() - self.yield_at >= START_TIMEOUT - 5 else UNHEALTHY
        return code

    async def receive(self):
        try:
            while line := await self.reader.readline():
                msg = json.loads(line)
                op = msg["op"]
                if op == "synced":
                    self.turned_at = time.monotonic()
                    self.synced.set()
                elif op == "recovered":
                    self.w.self_recovered = msg["report"]
                    self.restoring = True       # register again: the server hears of it now
                elif op == "yield":
                    self.yielding, self.yield_at = True, time.monotonic()
                    self.log("asked to yield")
                    if self.reporter:
                        self.reporter.cancel()
                    self.reporter = asyncio.create_task(self.report_sweep())
                elif op == "retire":
                    # Usually after yielding. Otherwise it took too long to: another one has the poll right.
                    if self.active:
                        self.log("the poll right has gone to another worker")
                        self.w.stop_polling()   # /w/lease returns a disconnected poll to the queue
                    self.retire = True
                    self.active = self.yielding = self.preparing = False
                elif op in ("lead", "failed"):
                    code = self.failure(op, msg.get("error"))
                    self.log("took the poll right" if op == "lead" else "keeping the poll right", error=code)
                    self.active, self.yielding, self.preparing, self.yield_at = True, False, False, None
                    self.peer(msg.get("snapshot", {}))
                    if op == "lead":
                        self.orphaned = list(msg.get("orphaned", []))
                        if not code and not self.replacement:
                            try:
                                self.tries_file().unlink(missing_ok=True)
                            except OSError:
                                pass
                        self.take_cleanup(msg["snapshot"].get("cleanup_due"))
                    # Carry hysteresis with the poll right, including rollback.
                    # Later snapshots from the drainer must not change it.
                    if op == "lead" and "admission_paused" in msg["snapshot"]:
                        self.w.admission_paused = msg["snapshot"]["admission_paused"]
                    if code:
                        self.fail(msg["target"], code)
                    self.restoring = self.restoring or bool(code or msg.get("restore"))
                    self.update()
                    if changed := getattr(self.w, "admission_changed", None):
                        changed.set()   # beat now, not in 15 seconds: it settles the handover
                elif op == "peer":
                    self.peer(msg["snapshot"])
                    if not self.active and self.w.worker_id:
                        self.w.note_maintenance(msg["snapshot"]["maintenance"])
                elif op == "leftovers":
                    self.orphaned = [*self.orphaned, *msg["slots"]]
                    self.w.stop_polling()       # step() ends the agents
                elif op == "held":
                    self.asking = asyncio.create_task(self.ask_held(msg["generation"], msg["orders"]))
                elif op in ("solo", "generations"):
                    self.paired = self.preparing = False
                    self.drainers, self.full = msg.get("count", 0), bool(msg.get("full"))
                    self.peer(msg.get("snapshot", {}))
                    self.w.wake_if_idle()
                self.changed.set()
        except asyncio.CancelledError:
            if self.pulse_task:
                self.pulse_task.cancel()
            return
        except (OSError, ValueError):
            pass
        # The launcher itself was killed. Preserve the usual hard-crash
        # contract: no /offline, no signalling agents, cold start reaps every slot.
        os._exit(1)

    async def ask_held(self, generation, orders):
        """An earlier generation has been silent for long. Does the server still count these leases as its own?
        Without a clear answer (an older server, no connection) nothing is said, and it is left alone."""
        try:
            r = await asyncio.wait_for(self.w.post("/w/tasks/held", {
                "worker_id": self.w.worker_id, "orders": [{"id": tid, **lease} for tid, lease in orders.items()]}), 30)
            held = r.json()["held"] if r.status_code == 200 else None
            if isinstance(held, list):
                self.send("held", generation=generation, asked=list(orders), held=held)
        except Exception as e:
            self.log("earlier orders not checked", exception=type(e).__name__)

    def bad(self, step, code, exc=None):
        kind = type(exc).__name__ if exc else None
        self.log("candidate failed", step=step, error=code, exception=kind)
        self.send("bad", error=code, exception=kind)
        return False

    async def first_beat(self):
        """Waits out a server that is just being restarted (502, no connection) for up to BEAT_WAIT seconds."""
        until = time.monotonic() + BEAT_WAIT
        while True:
            try:
                r = await asyncio.wait_for(self.w.post("/w/heartbeat", {"worker_id": self.expected}), 30)
                if r.status_code < 500 or time.monotonic() >= until:
                    return r
            except (httpx.HTTPError, asyncio.TimeoutError):
                if time.monotonic() >= until:
                    raise
            await asyncio.sleep(1)

    async def prepare(self):
        """A real registration and heartbeat are required before asking the old process to yield."""
        w = self.w
        if self.retire or (w.installed_code != self.target and not self.replacement):
            return self.bad("version", FAILED)
        try:
            await asyncio.wait_for(w.register(), 40)
            if w.worker_id != self.expected:
                raise ValueError("different worker identity")
        except Exception as e:
            return self.bad("register", FAILED, e)
        try:
            r = await self.first_beat()
            if r.status_code != 200 or r.json().get("ok") is not True:
                raise ValueError("heartbeat rejected")
            w.note_package(r.json())
            w.note_slots(r.json())
        except Exception as e:
            return self.bad("heartbeat", UNHEALTHY, e)
        self.log("candidate ready")
        self.send("ready")
        while not self.active and not self.retire:
            self.changed.clear()
            await self.changed.wait()
        return self.active

    async def step(self):
        """Called at poll boundaries only. Never cancel a lease response racing with a switch."""
        w = self.w
        await self.caught_up()
        if self.yielding and not (self.sweeping() or getattr(getattr(w, "openai_lane", None), "polling", False)):
            self.active = self.yielding = self.preparing = False
            self.send("yielded", snapshot=self.snapshot())
            self.log("yielded")
        if not self.active:
            if self.retire and not self.snapshot()["busy"]:
                return "exit"
            if w.maintenance and w.running:
                await w.drain_maintenance()
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 0.5)
            except asyncio.TimeoutError:
                pass
            return "wait"
        if self.orphaned:
            slots, self.orphaned = self.orphaned, []
            await w.end_leftovers(slots)
            self.send("cleared", slots=slots)
        if self.restoring:
            self.restoring = False
            # Recover the server's version/capability view. A registration
            # outage must not prevent polling with the still-valid identity.
            try:
                await asyncio.wait_for(w.register(), 10)
            except asyncio.TimeoutError:
                w.station_registering = False
        return "poll"

    def sweeping(self):
        # Only destructive sweeps must finish before the poll right moves. A check
        # or installation reserves the onboarding writer via snapshot() instead.
        lock = getattr(self.w, "_cleanup_lock", None)
        return bool((lock and lock.locked()) or getattr(self.w, "guard_active", False))

    def reserve(self, task, sub):
        # Cover preparation too, before an agent row exists. Session restore
        # can read the preceding task's outputs in addition to its own directory.
        if task.get("leased_at"):
            self.orders[task["id"]] = {"attempt": task.get("attempt"), "leased_at": task["leased_at"]}
        names = {task["id"]}
        if sub:
            names.add(Path(sub).name)
        if task.get("session_key"):
            names.add(session_dir_name(task["session_key"]))
        pin = task.get("session_restore")
        if isinstance(pin, dict) and isinstance(pin.get("parent"), str):
            names.add(pin["parent"])
        self.reservations[task["id"]] = names
        if not cloud_space.defer_claim(self.w, task, names):
            self.w.busy_dirs.update(names)

    async def wait_for_directory(self, task, owner):
        try:
            return await self._wait_for_directory(task, owner)
        finally:
            if task["id"] in self.waiting:
                self.waiting.discard(task["id"])
                self.update()

    async def _wait_for_directory(self, task, owner):
        names = self.reservations[task["id"]]
        renew_at = time.monotonic() + DIRECTORY_RENEW_SECONDS
        while self.peer_held & names:
            if self.multi and task["id"] not in self.waiting:
                self.waiting.add(task["id"])
                self.update()
            # Unrelated peer tasks may wake us constantly. Only a renewal
            # moves the deadline, never a new directory snapshot.
            remaining = renew_at - time.monotonic()
            if remaining <= 0:
                if await self.w.renew_once(task["id"], owner) == 409:
                    return False
                renew_at = time.monotonic() + DIRECTORY_RENEW_SECONDS
                continue
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), remaining)
            except asyncio.TimeoutError:
                pass
        return True
