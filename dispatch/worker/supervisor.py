"""Stable ar.py service PID. No leases, HTTP client, or executor belongs to this process.

A private socketpair per worker carries control messages. Only the current poller
can propose a release. The poll right changes hands *between* lease requests.
This works with launchd process groups and systemd KillMode=mixed alike.

owner    has the poll right
peer     the other side of a handover in progress: the candidate, then the previous owner until the
         candidate's first heartbeat as the owner. Until then the previous owner can take over again.
drainers earlier generations. They only finish their own orders and then leave, however long that takes. They hold
         up nothing: the next release is taken while they run, up to generations.cap() processes in all. A fresh
         process of the same version leaves the last place to a release, and a release that has waited for
         FULL_WAIT gets one place more.

The owner says "alive" while its event loop turns and "beat" after each successful heartbeat. No beat for
SILENT_SECONDS although the server answers this process: the worker is at fault, and another process of the same
version takes over in an ordinary handover. Nothing is ever killed for it; the orders of the silent one go on.
"""
import asyncio
import contextlib
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path

from common import config, shield
from common.version import USER_AGENT
from worker import generations, trial, upgrade
from worker.procstate import ProcState, state_file, work_paths

START_TIMEOUT = 90
BEAT_TIMEOUT = 90
FAILED = "UPGRADE_START_FAILED"
UNHEALTHY = "UPGRADE_HEARTBEAT_FAILED"
SWITCH_TIMEOUT = "UPGRADE_SWITCH_TIMEOUT"   # the candidate was ready, the previous worker did not hand over
CLEANUP_TIMEOUT = "UPGRADE_CLEANUP_TIMEOUT"  # said by the worker: a cleanup did not stop, no candidate was asked for
PREFLIGHT_FAILED = "UPGRADE_PREFLIGHT_FAILED"  # download or comparison before proposing a handover
FULL_WAIT = 1800                  # with every place taken for so long, a release gets one more
CLEANUP_WAIT = 900
LEAVE_TIMEOUT = 60                # a candidate which never had the poll right, and so no order, must be gone by then
RESTART_GAPS = (0, 300, 600, 1200)   # before each new start in place of an owner that died beside earlier generations
RESTART_RESET = 3600
SILENT_SECONDS = 180              # without a successful heartbeat before the owner is looked at
STUCK_SECONDS = 60                # without "alive": its event loop does not turn
YIELD_SECONDS = 60                # a silent owner that has not yielded by then loses the poll right all the same
CHECK_SECONDS = 5
PROBE_SECONDS = 5
PROBE_GAP = 15
RETURN_SECONDS = 60               # the server is back after an outage: the owner's own time to beat again
RECOVERY_GAPS = (300, 600, 1200)  # after the first, second and any later recovery
RECOVERY_LIMIT = 3                # in RECOVERY_WINDOW
RECOVERY_WINDOW = 3600
GONE_SECONDS = 1800               # an earlier generation without orders that has said nothing for so long is ended
ASK_SECONDS = 300                 # between two questions whether the server still counts its orders
# From here on a fresh process of the same version takes over from the owner. AGENT_RUNTIME_RECYCLE_<name>; 0: never.
LIMITS = {"HOURS": 12, "CLOSE_WAIT": 20, "FDS": 600, "RSS_MB": 500, "TASKS": 3000}
LEAK_SECONDS = 120                # connections in CLOSE-WAIT: a few come and go
RENEW_RETRY = 3600                # before the next one for the same reason
RENEW_WAIT = 7200                 # at most, for a cleanup, a check or a pending release (it brings a fresh process anyway)
SILENT, STUCK = "heartbeat_silent", "loop_stuck"


def cleanup_wait_seconds():
    """Longest an upgrade waits for running cleanups (AGENT_RUNTIME_UPGRADE_CLEANUP_WAIT_SECONDS)."""
    try:
        return max(0, int(config.get("AGENT_RUNTIME_UPGRADE_CLEANUP_WAIT_SECONDS") or CLEANUP_WAIT))
    except (TypeError, ValueError):
        return CLEANUP_WAIT


def limit(name):
    try:
        return max(0.0, float(config.get("AGENT_RUNTIME_RECYCLE_" + name) or LIMITS[name]))
    except (TypeError, ValueError):
        return float(LIMITS[name])


def encode(op, **fields):
    return (json.dumps(dict(op=op, **fields)) + "\n").encode()


class Child:
    def __init__(self, slot, name):
        self.slot, self.name = slot, name
        self.born = 0           # order of the launches
        self.since = None       # when it was launched
        self.heard_at = None    # its last message of any kind
        self.says_so = False    # a version that says "alive" after it has retired as well
        self.stats, self.leak_since = {}, None      # worker/selfstat.py
        self.asked_at, self.ended = float("-inf"), False    # its orders: when asked about, killed for silence
        self.snapshot = {}
        self.code = None
        self.beat_at = self.alive_at = None   # None: a version that does not say
        self.proc = self.writer = None

    def send(self, op, /, **fields):
        if self.proc.returncode is None and not self.writer.is_closing():
            self.writer.write(encode(op, **fields))

    async def watch(self, reader, events):
        try:
            while line := await reader.readline():
                events.put_nowait((self, json.loads(line)))
        except (ValueError, OSError):
            pass
        finally:
            self.writer.close()
            await self.proc.wait()
            events.put_nowait((self, {"op": "exit"}))


class Supervisor:
    def __init__(self, base, state):
        self.base, self.state = base, state
        self.events = asyncio.Queue()
        self.owner = self.peer = None
        self.drainers = []
        self.cap = generations.cap()
        self.launched = 0
        self.phase = "solo"     # boot, switch, watch, rollback: see handle(). retire: a failed candidate is leaving
        self.deadline = None
        self.target = None
        self.worker_id = None
        self.candidate = None   # of the last proposal, for the log only
        self.began = self.switch_began = 0.0
        self.marks = {}
        self.orphaned = []      # slots of owners that died: the next one ends the agents recorded there
        self.restart_at, self.restarts, self.led_at = None, 0, 0.0
        self.recovery = None        # code, while the handover in progress is a recovery
        self.recoveries = []        # when the last ones began
        self.recovered = self.load_recovered()
        self.renewing = False       # the handover in progress only brings a fresh process
        self.renewed, self.renew_held = {}, None    # reason -> when; why there is none now
        self.renew_waits = None     # (owner, since when a fresh process is put off for a pending release)
        self.full_since, self.said_full = None, False
        self.clearing = set()       # slots of ended generations whose agents the owner is still ending
        self.again = False          # the entry installation was replaced: go on in its new code, without a gap
        self.on_trial = False       # an upgrade in place whose first heartbeat is still to come
        self.check_at = self.looked_at = None
        self.probe_at, self.probing, self.unreachable, self.held = 0.0, None, False, None

    def children(self):
        return [c for c in (self.owner, self.peer, *self.drainers) if c]

    def full(self):
        return len(self.children()) >= self.cap

    def no_room(self):
        """For a release. Orders can take many hours, and they are never ended for it."""
        now, count = time.monotonic(), len(self.children())
        if count < self.cap:
            self.full_since = None
            return False
        if self.full_since is None:
            self.full_since = now
        return count > self.cap or now - self.full_since < FULL_WAIT

    def note(self, event, **fields):
        """One log line per step of a handover. Only fixed names, numbers and exception types."""
        pid = self.candidate.proc.pid if self.candidate else None
        # of the current poller; an old one does not say
        sweeping = self.owner.snapshot.get("sweeping") if self.owner else None
        fields = {**dict(pid=pid, phase=self.phase, elapsed=f"{time.monotonic() - self.began:.1f}s",
                         **{f"{k}_at": self.marks.get(k) for k in ("ready", "yield", "yielded")},
                         cleaning="unknown" if sweeping is None else bool(sweeping),
                         generations=len(self.children())), **fields}
        with contextlib.suppress(OSError, ValueError):   # a full disk must not end the service
            print(f"handover: {event} " + " ".join(f"{k}={v}" for k, v in fields.items()), flush=True)

    def mark(self, name):
        self.marks[name] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def slot(self, name):
        """The smallest free one. A version from before generations.py puts every slot but 0 in .handover/."""
        used = {c.slot for c in self.children()} | self.clearing
        slot = next(n for n in range(max(used, default=0) + 2) if n not in used)
        if slot > 1 and not (upgrade.runtime_path(self.base, name) / generations.MODULE).is_file():
            raise RuntimeError("no slot this version can use")
        return slot

    async def launch(self, name, slot, worker_id=None, **boot):
        path = upgrade.runtime_path(self.base, name)
        child = Child(slot, name)
        self.launched += 1
        child.born, child.since = self.launched, time.monotonic()
        child.heard_at = child.since
        lock = self.state._lock.fileno()
        parent, sock = socket.socketpair()
        with sock:
            fd = sock.fileno()
            env = dict(os.environ, _AR_CONTROL_FD=str(fd), _AR_STATE_FD=str(lock))
            try:
                child.proc = await asyncio.create_subprocess_exec(
                    upgrade.interpreter(path, sys.executable) if name else sys.executable,
                    str(path / "ar.py"), "worker", cwd=path, env=env, pass_fds=(fd, lock))
            except BaseException:
                parent.close()
                raise
        reader, child.writer = await asyncio.open_connection(sock=parent)
        child.watch_task = asyncio.create_task(child.watch(reader, self.events))
        if (path / generations.MODULE).is_file():   # it says "alive": silence counts from here, not from its first word
            child.beat_at = child.alive_at = time.monotonic()
        child.send("boot", slot=slot, base=str(self.base), worker_id=worker_id, target=self.target,
                   python=sys.executable, generations=self.cap, recovered=self.recovered, **boot)
        return child

    def stop(self):
        for child in self.children():
            if child.proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.proc.terminate()  # explicit service stop only, never during a handover

    # ---------------------------------------------------------------- what each generation knows of the others

    def merged(self, child):
        """All other generations as one: orders, directories, busy, onboarding, sweeping. The machine's own state
        (maintenance, admission) is what the owner says."""
        others = [c for c in self.children() if c is not child]

        def names(key):
            return set().union(*(c.snapshot.get(key, ()) for c in others))
        # A younger generation that only waits for a directory does not hold it: two would wait for each other.
        held = set().union(*(set(c.snapshot.get("dirs", ())) - set(
            c.snapshot.get("waiting", ()) if c.born > child.born else ()) for c in others))
        out = dict(ids=sorted(names("ids")), dirs=sorted(names("dirs")), held=sorted(held),
                   **{k: any(c.snapshot.get(k) for c in others) for k in ("busy", "onboarding", "sweeping")})
        if self.owner and child is not self.owner:
            out.update({k: self.owner.snapshot[k] for k in ("maintenance", "admission_paused")
                        if k in self.owner.snapshot})
        return out

    def relay(self, source=None):
        """Not to a candidate: it hears everything at once, when it gets the poll right."""
        previous = [self.peer] if self.peer and self.phase in ("watch", "rollback") else []
        for child in (self.owner, *previous, *self.drainers):
            if child and child is not source:
                snapshot = self.merged(child)
                if child is self.owner or "maintenance" in snapshot:   # an older version relies on it
                    child.send("peer", snapshot=snapshot)

    def announce(self):
        """No handover in progress: the owner may propose the next one. A version that does not know
        "generations" proposes again after "solo", once the earlier generations have left."""
        if self.phase != "solo" or not self.owner:
            return
        self.said_full = self.no_room()
        if self.drainers:
            self.owner.send("generations", count=len(self.drainers), full=self.said_full,
                            snapshot=self.merged(self.owner))
        else:
            self.owner.send("solo")

    def failed(self, code):
        if self.owner:
            # A failed recovery says nothing about any release. The owner registers again: the candidate had.
            fields = dict(error=None, restore=True) if self.recovery or self.renewing else dict(error=code)
            self.owner.send("failed", target=self.target, **fields,
                            **({"snapshot": self.merged(self.owner)} if self.drainers else {}))

    # ---------------------------------------------------------------- one handover

    async def propose(self, msg):
        self.target, self.worker_id, self.recovery = msg["target"], msg["worker_id"], None
        self.renewing = False
        self.candidate, self.marks = None, {}
        self.began = time.monotonic()
        if self.no_room():
            self.note("no room for another generation")
            self.announce()
            await self.discard(msg["name"])
            return
        if not await self.boot(msg["name"]):
            self.failed(FAILED)
            self.announce()
            await self.discard(msg["name"])

    async def boot(self, name, **boot):
        try:
            self.peer = await self.launch(name, self.slot(name), self.worker_id, **boot)
        except Exception as e:
            self.note("candidate not launched", error=FAILED, exception=type(e).__name__)
            return False
        self.candidate = self.peer
        self.phase = "boot"
        self.deadline = time.monotonic() + START_TIMEOUT
        self.note("candidate launched", slot=self.peer.slot)
        return True

    async def discard(self, name):
        if any(c.name == name for c in self.children()):   # the same version was started once more
            return
        try:
            await asyncio.to_thread(upgrade.discard, self.base, name)
        except Exception as e:
            print(f"runtime retirement deferred ({type(e).__name__})", flush=True)

    def abort(self, code):
        # A candidate which has never polled can leave immediately. A live
        # candidate must first finish its last poll and then drain its own jobs.
        self.deadline = None
        if self.phase == "watch":
            self.phase = "rollback"
            self.mark("yield")
            self.switch_began = time.monotonic()
            self.deadline = self.switch_began + START_TIMEOUT
            self.owner.send("yield")
        elif self.phase in ("boot", "switch"):
            self.phase = "retire"
            self.deadline = time.monotonic() + LEAVE_TIMEOUT
            self.peer.send("retire")
            self.failed(code)

    def transfer(self, forced=False):
        rollback = self.phase == "rollback"
        try:
            if upgrade.selected(self.base) != self.peer.name:   # the same version again: nothing to write
                upgrade.select(self.base, self.peer.name)
        except (OSError, ValueError) as e:
            self.note("cannot persist selection", exception=type(e).__name__)
            if not rollback and self.owner:
                self.abort(SWITCH_TIMEOUT)   # it did start: this is a switch that was not completed
                return
            print("cannot persist selection, going on with the live poller", flush=True)
        self.note("rolling back" if rollback else "switching")
        self.owner, self.peer = self.peer, self.owner   # no peer: the previous owner has died
        snapshot = self.merged(self.owner)
        if self.peer:
            snapshot.update({k: self.peer.snapshot[k] for k in ("maintenance", "admission_paused", "cleanup_due")
                             if k in self.peer.snapshot})
        self.led_at = time.monotonic()
        if self.owner.beat_at is not None:
            self.owner.beat_at = self.owner.alive_at = self.led_at
        outcome = (dict(error=None, restore=True) if rollback and (self.recovery or self.renewing)
                   else dict(error=UNHEALTHY if rollback else None))
        self.owner.send("lead", snapshot=snapshot, target=self.target, **outcome,
                        **({"orphaned": left} if (left := sorted({*self.orphaned, *self.clearing})) else {}))
        self.orphaned = []
        if rollback:
            self.recovery = None
        if rollback or forced or not self.peer:
            self.settle()
        else:
            self.phase = "watch"
            self.deadline = self.led_at + BEAT_TIMEOUT

    def settle(self):
        """The owner stays the owner. The other side finishes its orders in its own time."""
        self.phase, self.deadline = "solo", None
        if self.peer:
            self.drainers.append(self.peer)
            self.peer.send("retire")
            self.peer = None
        self.note("earlier generations finish their orders")
        if self.recovery:
            self.note_recovered()
        self.relay()
        self.announce()

    # ---------------------------------------------------------------- the owner is there but does not reach the server

    def recovered_file(self):
        path = getattr(self.state, "path", None)
        return path and path.with_name(path.name.replace("agents-", "recovered-", 1))

    def load_recovered(self):
        try:
            data = json.loads(self.recovered_file().read_text())
            if (type(data["count"]) is int and data["count"] > 0 and data["code"] in (SILENT, STUCK)
                    and isinstance(data["last_at"], str)):
                return {k: data[k] for k in ("count", "last_at", "code")}
        except (AttributeError, OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def note_recovered(self):
        """Told to the server with the next registration, which the new owner does at once."""
        self.recovered = dict(count=(self.recovered or {}).get("count", 0) + 1, code=self.recovery,
                              last_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self.recovery = None
        self.note("recovered", count=self.recovered["count"], code=self.recovered["code"])
        path = self.recovered_file()
        try:
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self.recovered))
            os.replace(tmp, path)
        except (AttributeError, OSError):
            pass    # only the count is lost, with the next restart of the service
        self.owner.send("recovered", report=self.recovered)

    def silent(self, now):
        owner = self.owner
        return bool(owner and self.phase == "solo" and owner.beat_at is not None
                    and now - owner.beat_at >= SILENT_SECONDS)

    def check(self):
        now = time.monotonic()
        late = now - self.looked_at - CHECK_SECONDS if self.looked_at is not None else 0
        self.looked_at, self.check_at = now, now + CHECK_SECONDS
        if late > 2 * CHECK_SECONDS and self.owner and self.owner.beat_at is not None:
            # This process did not run either (the machine slept): the owner gets its full time again.
            self.owner.beat_at = self.owner.alive_at = now
        if late > 2 * CHECK_SECONDS:
            for child in self.children():
                child.heard_at = now
        for child in list(self.drainers):
            self.look_after(child, now)
        if self.silent(now) and not self.probing and now >= self.probe_at:
            self.probing = asyncio.create_task(self.probe(self.owner))
        if self.phase == "solo" and self.owner and self.no_room() != self.said_full:
            if self.said_full:
                self.note("one more place for a release")
            self.announce()
        return self.renew_due(now)

    def renew_reason(self, now):
        """Whatever a process gathers goes with it, before it does any harm."""
        owner, stats = self.owner, self.owner.stats

        def over(name, key):
            return limit(name) and (stats.get(key) or 0) > limit(name)
        if over("CLOSE_WAIT", "close_wait") and owner.leak_since is not None and now - owner.leak_since >= LEAK_SECONDS:
            return "recycle_sockets"
        if over("FDS", "fds"):
            return "recycle_fds"
        if over("RSS_MB", "rss_mb"):
            return "recycle_rss"
        if over("TASKS", "tasks"):
            return "recycle_tasks"
        return "recycle_age" if limit("HOURS") and now - owner.since >= limit("HOURS") * 3600 else None

    def renew_due(self, now):
        """The reason, if an ordinary handover to a fresh process can begin now. The orders go on in the old one."""
        owner = self.owner
        if not owner or self.phase != "solo" or not self.worker_id or self.on_trial or self.restart_at is not None:
            return None
        if owner.beat_at is None or now - owner.beat_at >= STUCK_SECONDS:       # see silent()
            return None
        reason, has = self.renew_reason(now), owner.snapshot.get
        if not reason or has("maintenance") or now - self.renewed.get(reason, float("-inf")) < RENEW_RETRY:
            return None
        if reason == "recycle_age":     # no hurry
            if any(has(k) for k in ("sweeping", "onboarding", "upgrading")) and (
                    now - owner.since < limit("HOURS") * 3600 + RENEW_WAIT):
                return None
        elif has("upgrading"):          # the release brings a fresh process; one of this version would be in its way
            if not self.renew_waits or self.renew_waits[0] is not owner:
                self.renew_waits = owner, now
            if now - self.renew_waits[1] < RENEW_WAIT:
                return None
        else:
            self.renew_waits = None
        # Whatever the reason, one place is left free for a release.
        if len(self.drainers) >= max(1, self.cap - 2) or self.cap == 2 and has("ids"):
            if self.renew_held != reason:
                self.note("no fresh process now", pid=owner.proc.pid, code=reason, reason="generations_full")
            self.renew_held = reason
            return None
        return reason

    async def renew(self, reason):
        now, owner = time.monotonic(), self.owner
        self.renewing, self.recovery, self.renew_held = True, None, None
        self.renewed[reason] = now
        self.target, self.began = owner.code, now
        self.candidate, self.marks = None, {}
        self.note("starting a fresh process", pid=owner.proc.pid, code=reason, age=f"{(now - owner.since) / 3600:.1f}h",
                  **{k: owner.stats.get(k) for k in ("rss_mb", "fds", "close_wait", "tasks")})
        if not await self.boot(owner.name, replacement=True):
            self.renewing = False
            self.announce()

    # ---------------------------------------------------------------- an earlier generation that never leaves

    def look_after(self, child, now):
        """One that has been silent for GONE_SECONDS is ended, but only without an order: none in its last report, or
        none that the server still counts as its own. Until then it keeps its place."""
        if child.ended or child.heard_at is None or now - child.heard_at < GONE_SECONDS:
            return
        has = child.snapshot.get
        if not (upgrade.runtime_path(self.base, child.name) / generations.MODULE).is_file() or not (child.snapshot or child.says_so):
            return      # a version that does not report each change (one that does has had no order without a report)
        if not has("ids"):
            if not has("busy") and not has("onboarding"):
                self.end(child)
        elif (child.says_so and self.owner and self.phase == "solo" and set(has("orders") or ()) == set(has("ids"))
              and now - child.asked_at >= ASK_SECONDS):
            child.asked_at = now
            self.owner.send("held", generation=child.born, orders=has("orders"))

    def end(self, child):
        child.ended = True
        self.note("earlier worker is stuck without an order, ending it", pid=child.proc.pid,
                  silent=f"{time.monotonic() - child.heard_at:.0f}s")
        with contextlib.suppress(ProcessLookupError):
            child.proc.kill()

    async def probe(self, owner):
        """A connection of its own, without any credential."""
        ok = False
        try:
            import httpx    # not before it is needed: this process stays small
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=PROBE_SECONDS) as client:
                url = config.get("AGENT_RUNTIME_SERVER_URL").rstrip("/") + "/healthz"
                reply = await asyncio.wait_for(client.get(url), PROBE_SECONDS)
                ok = reply.status_code == 200 and reply.json().get("ok") is True
        except Exception:
            pass
        self.events.put_nowait((owner, {"op": "probed", "ok": ok}))

    async def probed(self, owner, ok):
        now = time.monotonic()
        self.probing, self.probe_at = None, now + PROBE_GAP
        if owner is not self.owner or not self.silent(now):
            return
        if not ok:
            if not self.unreachable:
                self.unreachable = True
                self.note("no heartbeat, the server does not answer either: waiting", pid=owner.proc.pid)
            return
        if self.unreachable:
            self.unreachable = False
            owner.beat_at = now - SILENT_SECONDS + RETURN_SECONDS
            return
        code = STUCK if now - owner.alive_at >= STUCK_SECONDS else SILENT
        alone = not self.drainers and not owner.snapshot.get("ids")
        if self.on_trial and alone:
            self.note("the new version does not beat, going back to the previous one", pid=owner.proc.pid, code=code)
            self.on_trial = False
            if await asyncio.to_thread(trial.restore, self.base):
                return await self.leave()
        if not self.worker_id:
            # Not registered, so it holds no order, and nobody else can take over from it.
            if code == STUCK and alone:
                self.note("stuck before it registered, starting again", pid=owner.proc.pid)
                return await self.leave()
            return
        held = self.recovery_held(now)
        if held:
            if held != self.held:
                self.note("no recovery now", pid=owner.proc.pid, code=code, reason=held)
            self.held = held
            return
        self.held = None
        self.recoveries.append(now)
        self.recovery, self.target, self.began = code, owner.code, now
        self.renewing = False
        self.candidate, self.marks = None, {}
        self.note("no heartbeat, starting another worker", pid=owner.proc.pid, code=code,
                  attempt=len(self.recoveries), silent=f"{now - owner.beat_at:.0f}s")
        if not await self.boot(owner.name, replacement=True):
            self.recovery = None
            self.announce()

    async def leave(self):
        """Ends the only worker, which holds no order. The service manager starts ar.py again."""
        self.stop()
        try:
            await asyncio.wait_for(asyncio.shield(self.owner.watch_task), LEAVE_TIMEOUT)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                self.owner.proc.kill()
            await self.owner.watch_task
        return 1

    def recovery_held(self, now):
        if self.recoveries and now - self.recoveries[-1] >= RECOVERY_WINDOW:
            self.recoveries.clear()
        if self.recoveries:
            gap = RECOVERY_GAPS[min(len(self.recoveries), len(RECOVERY_GAPS)) - 1]
            recent = [t for t in self.recoveries if now - t < RECOVERY_WINDOW]
            if now - self.recoveries[-1] < gap or len(recent) >= RECOVERY_LIMIT:
                return "too_soon"
        return "generations_full" if self.full() else None

    # ---------------------------------------------------------------- the owner died beside earlier generations

    def plan_restart(self):
        now = time.monotonic()
        if now - self.led_at > RESTART_RESET:
            self.restarts = 0
        self.restart_at = now + RESTART_GAPS[min(self.restarts, len(RESTART_GAPS) - 1)]
        self.restarts += 1

    async def restart(self):
        """Their orders go on, so there is no cold start: another process of the same version takes the poll right.
        Without the worker's identity there is only the cold start once all have left."""
        self.restart_at = None
        if self.owner or self.phase != "solo" or not self.worker_id:
            return
        self.candidate, self.marks, self.began, self.renewing = None, {}, time.monotonic(), False
        # At cap + 1 an unexpected owner exit leaves cap drainers. Reuse the owner's own place immediately.
        if len(self.drainers) > self.cap or not await self.boot(upgrade.selected(self.base), replacement=True):
            self.plan_restart()

    async def exited(self, child):
        if child in self.drainers:
            self.drainers.remove(child)
            self.note("previous worker exited", pid=child.proc.pid, exit_code=child.proc.returncode)
            if child.ended and self.children():     # what is left of its agents
                self.clearing.add(child.slot)
                if self.owner:
                    self.owner.send("leftovers", slots=[child.slot])
            if not self.children():
                return 1        # no owner either: cold start
            self.relay()
            self.announce()
            await self.discard(child.name)
            return
        if self.peer or self.drainers:
            self.note("candidate exited" if child is self.candidate else "previous worker exited",
                      exit_code=child.proc.returncode)
        if child is self.peer:
            if self.phase in ("boot", "switch"):
                self.failed(FAILED if self.phase == "boot" else UNHEALTHY)
            self.peer, self.phase, self.deadline, self.recovery = None, "solo", None, None
            if not self.owner:
                if not self.drainers:
                    return 1
                self.plan_restart()
            self.relay()
            self.announce()
            await self.discard(child.name)
            return
        if self.phase in ("watch", "rollback"):
            # Even an unexpected process exit must not offline the other worker.
            self.owner, self.peer = self.peer, None
            with contextlib.suppress(OSError):
                upgrade.select(self.base, self.owner.name)
            self.led_at = time.monotonic()
            self.failed(UNHEALTHY)
            self.phase, self.deadline, self.recovery = "solo", None, None
            self.relay()
            self.announce()
            await self.discard(child.name)
            return
        if not self.drainers:
            if self.peer:
                # Original worker crashed while its candidate was starting: it has no orders, start cold.
                self.peer.send("retire")
                try:
                    await asyncio.wait_for(asyncio.shield(self.peer.watch_task), LEAVE_TIMEOUT)
                except asyncio.TimeoutError:
                    self.peer.proc.kill()
                return child.proc.returncode or 1
            self.again = (trial.pending(self.base) or {}).get("starts") == 0
            return child.proc.returncode
        self.owner = None
        self.orphaned.append(child.slot)
        if self.phase == "switch":
            self.transfer()     # the candidate is ready
        elif self.phase == "solo":
            self.plan_restart()

    async def handle(self, child, msg):
        op = msg["op"]
        if op == "exit":
            return await self.exited(child)
        if op != "probed":
            child.heard_at = time.monotonic()
        if op == "start":
            if self.phase == "solo" and child is self.owner:
                await self.propose(msg)
            else:       # its own recovery has begun meanwhile
                await self.discard(msg["name"])
        elif op == "alive":
            now = child.alive_at = time.monotonic()
            child.code, child.says_so = msg.get("code"), bool(msg.get("always"))
            if isinstance(msg.get("self"), dict):
                child.stats = msg["self"]
                leaks = limit("CLOSE_WAIT") and (child.stats.get("close_wait") or 0) > limit("CLOSE_WAIT")
                child.leak_since = (child.leak_since or now) if leaks else None
            if msg.get("worker_id"):
                child.beat_at = child.beat_at or child.alive_at
                if child is self.owner:
                    self.worker_id = msg["worker_id"]
        elif op == "cleared":
            self.clearing.difference_update(msg["slots"])
        elif op == "held":
            silent = next((c for c in self.drainers if c.born == msg["generation"]), None)
            if (silent and not silent.ended and not msg["held"] and set(msg["asked"]) == set(silent.snapshot.get("ids", ()))
                    and time.monotonic() - silent.heard_at >= GONE_SECONDS):
                self.end(silent)
        elif op == "sync":
            child.send("synced")    # everything said to it before this has been read by then
        elif op == "probed":
            return await self.probed(child, msg["ok"])
        elif op == "ready" and self.phase == "boot" and child is self.peer:
            self.mark("ready")
            if not self.owner:
                self.transfer()
                return
            self.phase = "switch"
            self.mark("yield")
            self.owner.send("yield")
            self.switch_began = time.monotonic()
            self.deadline = self.switch_began + (YIELD_SECONDS if self.recovery else START_TIMEOUT)
            self.note("candidate ready, asked previous worker to yield")
        elif op == "bad" and (self.phase == "watch" and child is self.owner
                              or self.phase in ("boot", "switch") and child is self.peer):
            error, kind = msg.get("error", UNHEALTHY), str(msg.get("exception"))
            self.note("candidate failed", error=error, exception=kind if kind.isidentifier() else None)
            self.abort(error)
        elif op == "beat":
            if child.beat_at is not None:
                child.beat_at = time.monotonic()
            if child is self.owner:
                self.unreachable, self.held = False, None
                if self.on_trial:
                    self.on_trial = False
                    self.note("the new version is up", pid=child.proc.pid)
                    try:
                        await self.discard(trial.passed(self.base))
                    except OSError as e:
                        self.note("trial not closed", exception=type(e).__name__)
                if self.phase == "watch":
                    self.settle()
        elif op in ("snapshot", "yielded"):
            child.snapshot = msg["snapshot"]
            if child is self.owner and self.phase in ("switch", "rollback"):
                if op == "yielded":
                    self.mark("yielded")
                    self.transfer()
                    return
                # Each report of a running cleanup buys another START_TIMEOUT, up to the cleanup budget.
                # Silence, or a worker too old to report it, still ends at the original deadline.
                if child.snapshot.get("sweeping"):
                    now = time.monotonic()
                    self.deadline = max(self.deadline, min(now + START_TIMEOUT,
                                                           self.switch_began + cleanup_wait_seconds()))
            self.relay(child)

    async def expired(self):
        now = time.monotonic()
        if self.deadline is not None and now >= self.deadline:
            if self.phase == "retire":
                self.deadline = None
                self.note("candidate does not leave, killing it")
                with contextlib.suppress(ProcessLookupError):
                    self.peer.proc.kill()
            elif self.phase == "rollback":
                self.note("timed out", error=SWITCH_TIMEOUT)
                self.transfer()   # it hears that it has retired before anything else
            elif self.phase == "switch" and self.recovery:
                self.note("previous worker does not yield, going on without it")
                self.transfer(forced=True)
            else:
                code = {"watch": UNHEALTHY, "switch": SWITCH_TIMEOUT}.get(self.phase, FAILED)
                self.note("timed out", error=code)
                self.abort(code)
        if self.restart_at is not None and now >= self.restart_at:
            await self.restart()
        if self.check_at is not None and now >= self.check_at:
            if reason := self.check():
                await self.renew(reason)

    def next_deadline(self):
        return min((t for t in (self.deadline, self.restart_at, self.check_at) if t is not None), default=None)

    async def run(self):
        self.state.claim()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.events.put_nowait, (None, {}))
        self.on_trial = bool(trial.pending(self.base))
        self.owner = await self.launch(upgrade.selected(self.base), 0)
        self.led_at = self.check_at = time.monotonic()
        while True:
            due = self.next_deadline()
            try:
                timeout = None if due is None else max(0, due - time.monotonic())
                child, msg = await asyncio.wait_for(self.events.get(), timeout)
            except asyncio.TimeoutError:
                await self.expired()
                continue
            if child is None:
                if self.on_trial:
                    trial.forgive(self.base)
                self.stop()
                await asyncio.gather(*(c.watch_task for c in self.children()))
                return 0
            status = await self.handle(child, msg)
            if status is not None:
                return status


def main():
    config.load_env()
    shield.setup()   # before the first worker starts: it inherits the cgroup
    _, state_dir, _ = work_paths()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = ProcState(state_file(state_dir, config.get("AGENT_RUNTIME_WORKER_NAME")))
    supervisor = Supervisor(Path(__file__).resolve().parent.parent, state)
    status = asyncio.run(supervisor.run())
    if supervisor.again:
        # Same process id, so systemd and launchd notice nothing. Should it fail, they start ar.py again.
        print("the entry program goes on in its new version", flush=True)
        os.execv(sys.executable, [sys.executable, str(supervisor.base / "ar.py"), "worker"])
    sys.exit(status)
