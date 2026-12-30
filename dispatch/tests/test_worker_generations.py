"""More than two generations of the worker under one supervisor: real ar.py, worker and agent processes against the
loopback lease protocol of test_parallel_upgrade."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import test_parallel_upgrade as base
from test_parallel_upgrade import IDS, ROOT
from worker import generations, upgrade
from worker.procstate import proc_start

# supervisor.py and handover.py as released before generations.py: at most one earlier worker at a time.
BEFORE = ROOT / "tests/fixtures/handover_0548"
# An agent whose worker is gone: a process group of its own, no longer a child of the test.
ORPHAN = """
import subprocess
null = subprocess.DEVNULL
print(subprocess.Popen(["sleep", "300"], start_new_session=True, stdin=null, stdout=null, stderr=null).pid)
"""
WITHIN = 60     # seconds from a release to the new version taking orders


class Service(base.Service):
    def __init__(self, root, kind):
        super().__init__(root, kind)
        self.queue = self.queue[:1]     # one long order
        self.release = 1

    def tune(self, path, **values):
        text = path.read_text()
        for name, value in values.items():
            line = next(x for x in text.splitlines() if x.startswith(name + " = "))
            text = text.replace(line, f"{name} = {value!r}")
        path.write_text(text)

    def publish(self):
        self.release += 1
        (self.new / "common/build_marker.py").write_text(f"VERSION = {self.release}\n")
        super().publish()
        return self.release

    def pids(self):
        """Workers in the order of their first registration."""
        return list(dict.fromkeys(pid for pid, _ in list(self.reg)))

    def owner(self):
        """Of the last complete heartbeat: only the worker with the poll right sends one."""
        return next((pid for pid, b in reversed(list(self.beats)) if "lease_state" in b), None)

    def running_release(self):
        marker = upgrade.runtime_path(self.base, upgrade.selected(self.base)) / "common/build_marker.py"
        return int(marker.read_text().split()[-1]) if marker.exists() else 1

    def upgrade(self, seconds=WITHIN):
        """Publish, and return the pid of the new version once it polls and beats as the owner."""
        known, release = self.pids(), self.publish()
        self.wait(lambda: self.running_release() == release and self.owner() not in (None, *known)
                  and any(pid == self.owner() for pid, _ in list(self.polls)), seconds)
        return self.owner()

    def take(self, i):
        self.add(i)
        self.wait(lambda: (self.flags / IDS[i]).exists())
        return self.info(i)[1]

    def waits(self, pid):
        return [b.get("upgrade_wait") for p, b in list(self.beats) if p == pid]

    def ended(self, pid):
        return not Path(f"/proc/{pid}").exists() if sys.platform == "linux" else not proc_start(pid)


@pytest.fixture
def make(tmp_path):
    made = []

    def build(kind="package", start=True, **env):
        site = Service(tmp_path.resolve(), kind)
        made.append(site)
        site.env.update(env)
        site.serve()
        if start:
            site.start()
            site.wait(lambda: (site.flags / IDS[0]).exists())
        return site
    yield build
    for site in made:
        site.finish(*range(len(IDS)))
        site.stop()
        site.http.shutdown()
        site.http.server_close()


def test_every_release_takes_over_beside_one_long_order(make):
    site = make()
    a, supervisor = site.owner() or site.pids()[0], site.p.pid
    owners = [a]
    for i in (1, 2, 3):     # B, C, D, each with an order of its own that goes on
        started = time.monotonic()
        owners.append(site.upgrade())
        assert time.monotonic() - started < WITHIN
        assert site.take(i) == owners[-1]
        assert site.p.pid == supervisor and site.p.poll() is None
    assert len(set(owners)) == 4 and not site.done and not site.offline
    # All four count together, for the limit and for "旧进程还剩 N 张在跑". The queue is not touched at 4 of 4.
    site.wait(lambda: any(p == owners[3] and b.get("old_running") == 3 and b["lease_state"]["running"] == 4
                          for p, b in site.beats))
    site.add(4)
    time.sleep(1.5)
    assert IDS[4] not in site.leases
    for path in (".handover", ".handover-2", ".handover-3"):
        assert json.loads(next((site.work / ".state" / path).glob("agents-*.json")).read_text())
    # Every earlier one still renews its own lease.
    site.renews.clear()
    site.wait(lambda: {(t, p) for t, p, _ in site.renews} >= {(IDS[i], owners[i]) for i in range(4)})
    polls = len(site.polls)
    site.finish(0)
    site.wait(lambda: site.done and site.ended(a))
    tid, pid, body = site.done[0]
    assert (tid, pid, body["status"]) == (IDS[0], a, "succeeded") and body["result"]["final_text"] == str(a)
    assert body["attempt"] == 2 and body["leased_at"] == "original"
    site.wait(lambda: (site.flags / IDS[4]).exists())
    assert site.info(4)[1] == owners[3]
    assert {p for p, _ in site.polls[polls:]} == {owners[3]}
    site.finish(1, 2, 3, 4)
    site.wait(lambda: len(site.done) == 5 and all(site.ended(p) for p in owners[:3]))
    assert {t: p for t, p, _ in site.done} == dict(zip(IDS, [*owners, owners[3]]))
    assert all(b["status"] == "succeeded" for _, _, b in site.done)
    assert site.leases == {t: [p] for t, p in zip(IDS, [*owners, owners[3]])}
    assert site.maximum == 4 and not site.offline and site.p.pid == supervisor and site.p.poll() is None
    # The replaced runtimes are gone.
    site.wait(lambda: len(list((site.base / upgrade.RUNTIME_DIR).glob("r-*"))) == 1)


def test_at_the_limit_the_release_waits_for_any_generation_to_leave(make):
    site = make(AGENT_RUNTIME_UPGRADE_GENERATIONS="3")
    first = site.pids()[0]
    second = site.upgrade()
    assert site.take(1) == second
    third = site.upgrade()
    release = site.publish()
    site.wait(lambda: "generations_full" in site.waits(third))
    time.sleep(2)
    assert len(site.pids()) == 3 and site.running_release() == release - 1
    assert not site.errors(third)       # waiting is not a failure
    assert site.take(2) == third        # and it goes on taking orders
    site.finish(1)                      # not the oldest: any one makes room
    site.wait(lambda: site.running_release() == release and site.owner() not in (first, second, third), WITHIN)
    assert site.ended(second) and not site.ended(first)
    assert {t: p for t, p, _ in site.done} == {IDS[1]: second}
    # Its slot is used again: never two processes in one, and never more places than processes.
    assert generations.existing(site.work / ".state") == [0, 1, 2]
    site.finish(0, 2)
    site.wait(lambda: len(site.done) == 3)
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[1]: second, IDS[2]: third}
    assert not site.offline


def test_directory_of_any_earlier_generation_is_waited_for(make):
    """The next turn of a session goes to the newest worker. The turn before is two generations back."""
    site = make()
    first = site.pids()[0]
    cwd = site.info(0)[2]
    site.upgrade()
    newest = site.upgrade()
    site.add(3, session_key="bound", native_session_id="thread-1234")
    site.wait(lambda: IDS[3] in site.leases)
    time.sleep(1.5)
    assert not (site.flags / IDS[3]).exists()
    site.finish(0)
    site.wait(lambda: (site.flags / IDS[3]).exists())
    assert site.info(3)[1:3] == [newest, cwd] and first != newest
    site.finish(3)
    site.wait(lambda: len(site.done) == 2)
    assert all(b["status"] == "succeeded" for _, _, b in site.done)


def test_owner_that_dies_is_replaced_beside_earlier_orders(make):
    site = make()
    first, supervisor = site.pids()[0], site.p.pid
    second = site.upgrade()
    assert site.take(1) == second
    agent = site.info(1)[0]
    os.kill(second, signal.SIGKILL)
    site.wait(lambda: site.owner() not in (first, second))
    third = site.owner()
    site.wait(lambda: site.ended(agent))        # what the dead one left behind, as at a cold start
    assert site.take(2) == third
    assert site.p.pid == supervisor and site.p.poll() is None and not site.offline
    site.finish(0, 2)
    site.wait(lambda: len(site.done) == 2)
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[2]: third}
    site.wait(lambda: site.ended(first))


def test_cold_start_clears_every_slot(make):
    site = make(start=False)
    site.queue.clear()
    state = site.work / ".state"
    agents = []
    for slot, tid in ((0, IDS[1]), (1, IDS[2]), (2, IDS[3])):
        pid = int(subprocess.check_output([sys.executable, "-c", ORPHAN], timeout=10))
        agents.append((pid, proc_start(pid)))
        work = site.work / tid
        work.mkdir()
        home = generations.directory(state, slot)
        home.mkdir(parents=True, mode=0o700)
        (home / "agents-station.json").write_text(json.dumps({tid: dict(
            pgid=pid, task_id=tid, leader_start=proc_start(pid), workdir=str(work), persistent=False)}))
        (home / "guard-station.json").write_text(json.dumps({tid: dict(
            started=time.time() - 60, ended=None, pgids=[pid], baseline=[], shm=[], pids={})}))
    assert generations.existing(state) == [0, 1, 2]
    try:
        site.start()
        site.wait(lambda: site.polls)
        assert not any(proc_start(pid) == started for pid, started in agents)
        for slot in range(3):
            home = generations.directory(state, slot)
            assert json.loads((home / "agents-station.json").read_text()) == {}
        assert not any((site.work / tid).exists() for tid in IDS[1:4])
        site.wait(lambda: not any(json.loads((generations.directory(state, n) / "guard-station.json").read_text())
                                  for n in (1, 2)))
    finally:
        for pid, started in agents:
            if started and proc_start(pid) == started:
                os.kill(pid, signal.SIGKILL)


def test_new_worker_under_the_previous_supervisor(make):
    """The supervisor is not replaced by a parallel upgrade: this version starts under the one from before."""
    site = make("old-launcher", start=False)
    shutil.copyfile(BEFORE / "supervisor.py", site.base / "worker/supervisor.py")
    site.start()
    site.wait(lambda: (site.flags / IDS[0]).exists(), WITHIN)
    first = site.pids()[0]
    second = site.upgrade()
    assert site.take(1) == second
    # As before: one earlier worker at a time. The next release waits for it.
    release = site.publish()
    site.wait(lambda: site.waits(second).count("handover_pending") >= 2)
    assert site.pids() == [first, second] and site.owner() == second
    assert site.running_release() == release - 1 and not site.errors(second)
    site.finish(0)
    site.wait(lambda: site.running_release() == release and site.owner() not in (first, second), WITHIN)
    site.finish(1)
    site.wait(lambda: len(site.done) == 2)
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[1]: second} and not site.offline


def test_previous_worker_under_this_supervisor(make):
    """The live worker has the handover.py from before: it proposes, yields, retires and finishes its order."""
    site = make("old-worker", start=False)
    live = upgrade.runtime_path(site.base, upgrade.selected(site.base))
    shutil.copyfile(BEFORE / "handover.py", live / "worker/handover.py")
    site.start()
    site.wait(lambda: (site.flags / IDS[0]).exists())
    first = site.pids()[0]
    second = site.upgrade()
    assert site.take(1) == second
    third = site.upgrade()          # it does not hold up the next one either
    assert len({first, second, third}) == 3 and not site.done
    site.finish(0, 1)
    site.wait(lambda: len(site.done) == 2 and site.ended(first) and site.ended(second))
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[1]: second} and not site.offline


def test_slots(tmp_path, monkeypatch):
    assert [generations.directory(tmp_path, n).name for n in range(1, 4)] == [
        ".handover", ".handover-2", ".handover-3"]
    assert generations.directory(tmp_path, 0) == tmp_path
    for name in (".handover-3", ".handover", ".handover-1", ".handover-x", ".handover-02"):
        (tmp_path / name).mkdir()
    (tmp_path / ".handover-4").touch()
    assert generations.existing(tmp_path) == [0, 1, 3] and generations.existing(tmp_path / "none") == [0]
    for value, cap in (("", 4), ("6", 6), ("1", 2), ("x", 4)):
        monkeypatch.setenv("AGENT_RUNTIME_UPGRADE_GENERATIONS", value)
        assert generations.cap() == cap


def test_two_waiting_generations_do_not_wait_for_each_other(tmp_path):
    from worker.supervisor import Child, Supervisor
    sup = Supervisor(tmp_path, None)
    old, new = Child(0, ""), Child(1, "")
    old.born, new.born = 1, 2
    old.snapshot = dict(ids=["a"], dirs=["s", "a"], waiting=["s", "a"], maintenance=False)
    new.snapshot = dict(ids=["b"], dirs=["s", "b"], waiting=["s", "b"], maintenance=False)
    sup.owner, sup.drainers = new, [old]
    assert sup.merged(old)["held"] == [] and sup.merged(old)["dirs"] == ["b", "s"]      # still not to be cleaned
    assert sup.merged(new)["held"] == ["a", "s"] and sup.merged(new)["ids"] == ["a"]


# ---------------------------------------------------------------- the worker does not reach the server

FREEZE = '''
async def freeze_fixture(self, real=Worker.heartbeat_loop):
    flags = Path(os.environ["FIXTURE_FLAGS"])

    async def freezer():
        while not (flags / f"freeze-{os.getpid()}").exists():
            await asyncio.sleep(.05)
        until = time.monotonic() + 150
        while not (flags / "thaw").exists() and time.monotonic() < until:
            time.sleep(.05)     # the whole event loop stands still
        (flags / f"thawed-{os.getpid()}").touch()
    self.freezer = asyncio.create_task(freezer())
    await real(self)

Worker.heartbeat_loop = freeze_fixture

async def stuck_from_the_start(self, real=Worker.register):
    await real(self)
    flag = Path(os.environ["FIXTURE_FLAGS"]) / "stuck-from-the-start"
    if flag.exists():
        flag.rename(flag.with_name("stuck"))
        until = time.monotonic() + 150
        while not flag.with_name("thaw").exists() and time.monotonic() < until:
            time.sleep(.05)
Worker.register = stuck_from_the_start
'''


class Silent(Service):
    """Minutes are seconds here."""
    def __init__(self, root, kind):
        super().__init__(root, kind)
        for path in (self.base, self.new):
            self.tune(path / "worker/supervisor.py", SILENT_SECONDS=15, STUCK_SECONDS=8, YIELD_SECONDS=4,
                      CHECK_SECONDS=1, PROBE_GAP=1, RETURN_SECONDS=4)
            self.tune(path / "worker/handover.py", ALIVE_SECONDS=.5, LAG_SECONDS=2)
            with (path / "worker/main.py").open("a") as f:
                f.write(FREEZE)
        self.stuck = None       # heartbeats of this pid get no answer
        self.healthy = True
        self.probes = []

    def health(self, headers):
        self.probes.append(dict(headers))
        return (200, b'{"ok": true}') if self.healthy else (502, b"")

    def gate(self, path, pid):
        until = time.monotonic() + 90
        while path == "/w/heartbeat" and self.stuck == pid and time.monotonic() < until:
            time.sleep(.05)


@pytest.fixture
def silent(make, monkeypatch):
    monkeypatch.setitem(globals(), "Service", Silent)
    return make()


def reported(site, pid):
    return [b["self_recovered"] for p, b in list(site.reg) if p == pid and "self_recovered" in b]


def test_hanging_heartbeats_are_recovered_from(silent):
    site, first, supervisor = silent, silent.pids()[0], silent.p.pid
    site.stuck = first
    site.wait(lambda: site.owner() not in (None, first), 120)
    second = site.owner()
    assert site.take(1) == second and site.p.pid == supervisor and not site.offline
    site.wait(lambda: reported(site, second))
    seen = reported(site, second)[-1]
    assert seen["count"] == 1 and seen["code"] == "heartbeat_silent" and set(seen) == {"count", "last_at", "code"}
    assert site.probes and not any("authorization" in {k.lower() for k in h} for h in site.probes)
    assert "local-only" not in site.log.read_text()
    # The same version once more, from the same directory; the order of the first one goes on and is reported by it.
    assert upgrade.selected(site.base) == "" and not site.ended(first)
    site.renews.clear()
    site.wait(lambda: any((t, p) == (IDS[0], first) for t, p, _ in site.renews))
    polls = len(site.polls)
    site.finish(0, 1)
    site.wait(lambda: len(site.done) == 2 and site.ended(first))
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[1]: second}
    assert all(b["status"] == "succeeded" for _, _, b in site.done) and site.leases == {IDS[0]: [first], IDS[1]: [second]}
    assert {p for p, _ in site.polls[polls:]} <= {second} and (site.base / "ar.py").exists()
    site.stop()     # the count outlives the service
    known = site.pids()
    site.start()
    site.wait(lambda: site.pids() != known)
    assert reported(site, site.pids()[-1])[-1] == seen


def test_nothing_is_done_while_the_server_does_not_answer(silent):
    site, first = silent, silent.pids()[0]
    site.healthy, site.stuck = False, first
    site.wait(lambda: len(site.probes) >= 5, 60)
    assert site.pids() == [first] and "starting another worker" not in site.log.read_text()
    assert site.log.read_text().count("the server does not answer either") == 1
    # Back again: the worker has its own time to beat first, and does.
    site.stuck, site.healthy = None, True
    count = len(site.beats)
    site.wait(lambda: len(site.beats) > count + 10)
    assert site.pids() == [first] and site.take(1) == first and not site.offline


def test_blocked_event_loop_loses_the_poll_right(silent):
    site, first = silent, silent.pids()[0]
    site.wait(lambda: sum(p == first for p, _ in list(site.beats)) >= 3)      # silence counts from its first "alive"
    (site.flags / f"freeze-{first}").touch()
    site.wait(lambda: site.owner() not in (None, first), 120)
    second = site.owner()
    assert site.take(1) == second
    site.wait(lambda: reported(site, second))
    assert reported(site, second)[-1]["code"] == "loop_stuck"
    assert "previous worker does not yield" in site.log.read_text() and not site.ended(first)
    polls = len(site.polls)
    (site.flags / "thaw").touch()
    site.wait(lambda: (site.flags / f"thawed-{first}").exists())
    site.add(2)
    site.renews.clear()
    site.wait(lambda: (site.flags / IDS[2]).exists()
              and any((t, p) == (IDS[0], first) for t, p, _ in site.renews))
    time.sleep(1)
    assert site.info(2)[1] == second and {p for p, _ in site.polls[polls:]} == {second}
    site.finish(0, 1, 2)
    site.wait(lambda: len(site.done) == 3 and site.ended(first))
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[1]: second, IDS[2]: second}
    assert not site.offline and site.p.poll() is None


def test_worker_stuck_as_soon_as_it_has_registered(make, monkeypatch):
    """Before its first heartbeat: silence counts from the start of the process."""
    monkeypatch.setitem(globals(), "Service", Silent)
    site = make(start=False)
    (site.flags / "stuck-from-the-start").touch()
    site.start()
    site.wait(lambda: (site.flags / IDS[0]).exists() and site.owner(), 120)
    first, second = site.pids()
    assert (site.flags / "stuck").exists() and not any(p == first for p, _ in site.beats)
    assert site.info(0)[1] == second == site.owner() and not site.ended(first) and site.p.poll() is None
    site.wait(lambda: reported(site, second))
    assert reported(site, second)[-1]["code"] == "loop_stuck"
    (site.flags / "thaw").touch()
    site.wait(lambda: site.ended(first))
    assert {p for p, _ in site.polls} == {second} and not site.offline


def test_a_release_gets_one_more_place_after_a_long_wait(watched, monkeypatch):
    f"""2026-12-29, {3:d}#: every place taken by orders that run for hours. They go on; the release does not wait for ever."""
    import asyncio
    from worker import supervisor
    sup, owner, name = watched, watched.owner, "r-" + "a" * 32
    monkeypatch.setattr(supervisor.upgrade, "runtime_path", lambda base, name: supervisor.Path(supervisor.__file__).parents[1])
    sup.drainers = [supervisor.Child(n, "") for n in range(1, sup.cap)]
    for child in sup.drainers:
        child.snapshot = dict(ids=[f"t{child.slot}"])
        child.heard_at = float("inf")
        child.sent = []
        child.send = lambda op, _sent=child.sent, **kw: _sent.append(op)

    def look():
        owner.beat_at = owner.alive_at = supervisor.time.monotonic()
        sup.looked_at = None
        sup.check()
    full = lambda: [kw["full"] for op, kw in owner.sent if op == "generations"]
    sup.announce()
    asyncio.run(sup.propose(dict(target="n", worker_id="w", name=name)))
    assert full()[-1] is True and sup.phase == "solo" and not sup.peer
    sup.pass_time(supervisor.FULL_WAIT - 1)
    look()
    assert full()[-1] is True
    sup.pass_time(2)
    look()
    assert full()[-1] is False and sup.full()       # a recovery or a fresh process still finds no place
    asyncio.run(sup.propose(dict(target="n", worker_id="w", name=name)))
    assert sup.phase == "boot" and sup.peer.slot == sup.cap and len(sup.children()) == sup.cap + 1
    # Never a second one more, and nobody was asked to leave.
    sup.phase, sup.peer, sup.candidate = "solo", None, None
    sup.drainers.append(supervisor.Child(sup.cap, ""))
    sup.pass_time(10 * supervisor.FULL_WAIT)
    assert sup.no_room() and not any("stop" in c.sent for c in sup.drainers[:-1])


def test_replacing_the_extra_owner_does_not_wait_for_a_drainer(watched):
    import asyncio
    from worker import supervisor
    sup = watched
    sup.drainers = [supervisor.Child(n, "") for n in range(1, sup.cap + 1)]
    for c in sup.drainers:
        c.snapshot = dict(ids=[str(c.slot)])
        c.send = lambda *a, **kw: None
    previous = list(sup.drainers)
    asyncio.run(sup.exited(sup.owner))
    assert sup.owner is None and sup.full()
    asyncio.run(sup.restart())
    assert sup.phase == "boot" and sup.peer.slot == 0
    assert sup.drainers == previous and len(sup.children()) == sup.cap + 1


@pytest.fixture
def watched(monkeypatch, tmp_path):
    """A Supervisor without processes, an owner which has beaten once, and a clock."""
    import asyncio
    from types import SimpleNamespace
    from worker import supervisor
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(
        monotonic=lambda: clock.now, strftime=time.strftime, gmtime=time.gmtime))
    monkeypatch.setattr(supervisor.upgrade, "select", lambda *a: None)
    monkeypatch.setattr(supervisor.upgrade, "discard", lambda *a: None)
    sup = supervisor.Supervisor(tmp_path, SimpleNamespace(path=tmp_path / "agents-w.json"))
    pids = iter(range(1, 99))

    def child(slot=0):
        c = supervisor.Child(slot, "")
        c.since = clock.now
        c.sent, c.proc = [], SimpleNamespace(pid=next(pids), returncode=None)
        c.send = lambda op, **kw: c.sent.append((op, kw))
        return c

    async def launch(name, slot, worker_id=None, **boot):
        return child(slot)
    sup.launch = launch
    sup.owner = child()
    sup.say = lambda who, op, **kw: asyncio.run(sup.handle(who, dict(op=op, **kw)))
    sup.pass_time = lambda s: setattr(clock, "now", clock.now + s)
    sup.say(sup.owner, "alive", worker_id="w", code="c")
    sup.say(sup.owner, "beat")
    return sup


def recover(sup, silence=200, take_over=True):
    """The owner says nothing for so long, the server answers: is another worker started?"""
    sup.pass_time(silence)
    owner = sup.owner
    sup.say(owner, "probed", ok=True)
    if not sup.peer:
        return False
    if take_over:
        sup.say(sup.peer, "ready")
        sup.say(owner, "yielded", snapshot={})
        sup.say(sup.owner, "alive", worker_id="w", code="c")
        sup.say(sup.owner, "beat")
        assert sup.phase == "solo" and sup.owner is not owner and sup.drainers[-1] is owner
        sup.drainers.clear()
    return True


def test_recoveries_are_limited(watched, capsys):
    sup = watched
    assert not recover(sup, 170)            # not silent for long enough
    assert recover(sup, 30)
    assert sup.recovered["count"] == 1 and sup.recovered["code"] == "loop_stuck"
    assert not recover(sup, 200)            # 5 minutes after the first
    assert recover(sup, 120)
    assert not recover(sup, 500)            # 10 after the second
    assert recover(sup, 120)
    assert not recover(sup, 1300)           # 20 after the third, and only three an hour
    assert recover(sup, 1400)               # the first is more than an hour ago by now
    assert sup.recovered["count"] == 4 and sup.load_recovered() == sup.recovered
    out = capsys.readouterr().out
    assert out.count("starting another worker") == 4 and out.count("no recovery now") == 3


def test_failed_recovery_leaves_the_owner_in_place(watched):
    sup, owner = watched, watched.owner
    assert recover(sup, take_over=False)
    sup.say(owner, "start", name="r-x", target="new", worker_id="w")    # its own proposal came too late
    assert sup.phase == "boot"
    candidate = sup.peer
    sup.say(candidate, "bad", error="UPGRADE_HEARTBEAT_FAILED")
    # Registered again, and no failure of a release: that would put off the next one.
    assert ("failed", dict(target="c", error=None, restore=True)) in owner.sent
    candidate.proc.returncode = 0
    sup.say(candidate, "exit")
    assert sup.owner is owner and sup.phase == "solo" and sup.recovered is None and owner.sent[-1][0] == "solo"


def test_no_recovery_beyond_the_limit_or_for_a_version_that_is_silent_anyway(watched, capsys):
    sup = watched
    sup.drainers = [type(sup.owner)(n, "") for n in (1, 2, 3)]
    assert not recover(sup) and "reason=generations_full" in capsys.readouterr().out
    sup.drainers.clear()
    sup.owner.beat_at = None        # from before "alive"
    assert not sup.silent(1e9)


def test_worker_stuck_before_it_registered_starts_again(watched):
    import asyncio
    sup, gone = watched, []

    async def leave():
        gone.append(sup.owner)
        return 1
    sup.leave, sup.worker_id = leave, None
    sup.pass_time(200)
    sup.owner.alive_at += 200       # it waits for a server that does not take it: not its fault
    assert asyncio.run(sup.probed(sup.owner, True)) is None and not gone and not sup.peer
    sup.pass_time(200)
    assert asyncio.run(sup.probed(sup.owner, True)) == 1 and gone == [sup.owner]


def test_silence_counts_from_the_start_only_for_a_version_that_speaks(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from worker import supervisor

    async def run():
        with (tmp_path / "lock").open("w") as lock:
            sup = supervisor.Supervisor(tmp_path, SimpleNamespace(_lock=lock))
            (tmp_path / "ar.py").write_text("")
            old = await sup.launch("", 0)
            (tmp_path / "worker").mkdir()
            (tmp_path / generations.MODULE).touch()
            new = await sup.launch("", 0)
            await asyncio.gather(old.watch_task, new.watch_task)
            assert old.beat_at is None and new.beat_at == new.alive_at is not None
    asyncio.run(run())


def test_a_fresh_process_takes_over_after_twelve_hours(make):
    """Here seconds. The orders of the old one go on in it, and it is neither an upgrade nor a recovery."""
    site = make(AGENT_RUNTIME_RECYCLE_HOURS=str(20 / 3600))
    first, supervisor = site.pids()[0], site.p.pid
    site.wait(lambda: site.owner() not in (None, first), 120)
    second = site.owner()
    assert site.take(1) == second and site.p.pid == supervisor and not site.ended(first) and not site.done
    site.renews.clear()
    site.wait(lambda: any((t, p) == (IDS[0], first) for t, p, _ in site.renews))
    site.finish(0, 1)
    site.wait(lambda: len(site.done) == 2 and site.ended(first))
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[1]: second} and not site.offline
    assert not reported(site, second) and not site.errors(second) and site.log.read_text().count("starting a fresh process") == 1
    assert "code=recycle_age" in site.log.read_text()


def test_when_a_fresh_process_is_due(watched, monkeypatch, capsys):
    import asyncio
    from worker import supervisor
    sup, owner = watched, watched.owner
    owner.since = 1000.0

    def due(hours, stats=None, **snapshot):
        owner.snapshot, owner.stats, now = snapshot, stats or {}, 1000 + hours * 3600
        owner.beat_at = now
        return sup.renew_due(now)
    age = "recycle_age"
    assert not due(11.9) and due(12) == age and due(12, ids=["t"]) == age
    assert not due(13, sweeping=True) and not due(13, upgrading=True) and due(14.1, upgrading=True, onboarding=True)
    assert not due(20, maintenance=True)
    for stats, reason in ((dict(fds=601), "recycle_fds"), (dict(rss_mb=501), "recycle_rss"), (dict(tasks=3001), "recycle_tasks"),
                          (dict(fds=600, rss_mb=500, tasks=3000, close_wait=20), None), (dict(fds=None, rss_mb=None), None)):
        assert due(1, stats, sweeping=True, ids=["t"]) == reason
    monkeypatch.setenv("AGENT_RUNTIME_RECYCLE_FDS", "900")
    assert not due(1, dict(fds=601)) and due(1, dict(fds=901)) == "recycle_fds"
    monkeypatch.setenv("AGENT_RUNTIME_RECYCLE_RSS_MB", "0")
    assert not due(1, dict(rss_mb=9999))
    leak = dict(close_wait=25)
    sup.say(owner, "alive", worker_id="w", code="c", self=leak)
    since = owner.leak_since
    assert not due((since - 1000 + 119) / 3600, leak) and due((since - 1000 + 121) / 3600, leak) == "recycle_sockets"
    sup.say(owner, "alive", worker_id="w", code="c", self=dict(close_wait=3))
    assert owner.leak_since is None

    sup.drainers = [supervisor.Child(1, "")]
    assert due(12)
    sup.drainers.append(supervisor.Child(2, ""))
    capsys.readouterr()
    assert not due(12, dict(fds=901)) and not due(12, dict(fds=901))    # the last place is a release's: said once
    assert capsys.readouterr().out.count("code=recycle_fds reason=generations_full") == 1
    sup.drainers.clear()
    sup.cap = 2
    assert due(12) and not due(12, ids=["t"])
    sup.cap = 4
    # A pending release brings a fresh process itself: one of the same version lets it go first, but not for ever.
    assert not due(30, dict(fds=901), upgrading=True) and not due(31.9, dict(fds=901), upgrading=True)
    assert due(32.1, dict(fds=901), upgrading=True) == "recycle_fds"
    for hours, expected in (("0", None), ("30", None), ("x", age), ("", age)):
        monkeypatch.setenv("AGENT_RUNTIME_RECYCLE_HOURS", hours)
        assert due(20) == expected
    # One that does not come up is no failed release, and is tried again an hour later.
    due(12)
    sup.pass_time(13 * 3600)
    asyncio.run(sup.renew(age))
    candidate = sup.peer
    assert sup.phase == "boot" and candidate
    sup.say(candidate, "bad", error="UPGRADE_START_FAILED")
    assert ("failed", dict(target="c", error=None, restore=True)) in owner.sent
    sup.say(candidate, "exit")
    now = 1000 + 13 * 3600
    owner.beat_at = now + 1800
    assert sup.owner is owner and sup.recovered is None and not sup.renew_due(now + 1800)
    owner.beat_at = now + 3700
    assert sup.renew_due(now + 3700) == age


def test_silent_generation_is_ended_only_without_an_order(watched, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from worker import supervisor
    sup, owner = watched, watched.owner
    (tmp_path / "worker").mkdir()
    (tmp_path / generations.MODULE).touch()

    def earlier(slot, snapshot, says_so=True):
        child = supervisor.Child(slot, "")
        child.born, child.snapshot, child.says_so, child.heard_at, child.killed = slot, snapshot, says_so, 1000.0, []
        child.proc = SimpleNamespace(pid=90 + slot, returncode=None, kill=lambda: child.killed.append(1))
        sup.drainers.append(child)
        return child
    lease = {"t": {"attempt": 1, "leased_at": "x"}}
    idle, busy, chat = earlier(1, {}), earlier(2, dict(ids=["t"], orders=lease)), earlier(3, dict(ids=[], busy=True))
    older = earlier(4, dict(ids=["t"]), says_so=False)

    def beat():
        sup.say(owner, "alive")
        sup.say(owner, "beat")
    sup.pass_time(1790)
    beat()
    sup.check()
    assert not idle.ended
    sup.pass_time(5)
    sup.say(chat, "alive")      # heard of
    sup.pass_time(10)
    beat()
    sup.check()
    assert idle.killed and not busy.ended and not chat.ended and not older.ended
    asked = [kw for op, kw in owner.sent if op == "held"]
    assert asked == [dict(generation=2, orders=lease)]
    sup.say(owner, "held", generation=2, asked=["t"], held=["t"])
    assert not busy.ended       # still its order: never
    sup.say(owner, "held", generation=2, asked=["other"], held=[])
    assert not busy.ended
    busy.heard_at = supervisor.time.monotonic()     # it woke up meanwhile
    sup.say(owner, "held", generation=2, asked=["t"], held=[])
    assert not busy.ended
    busy.heard_at = 1000.0
    sup.say(owner, "held", generation=2, asked=["t"], held=[])
    assert busy.killed
    busy.proc.returncode = -9
    sup.say(busy, "exit")
    assert owner.sent[-2:][0] == ("leftovers", dict(slots=[2])) or ("leftovers", dict(slots=[2])) in owner.sent
    assert sup.slot("") == 5                        # not taken again before its agents are gone
    sup.say(owner, "cleared", slots=[2])
    assert sup.slot("") == 2


LEAK = """
import socket as _socket
async def leaking(self, real=Worker.heartbeat_loop):
    async def leak():
        flag = Path(os.environ["FIXTURE_FLAGS"]) / f"leak-{os.getpid()}"
        while not flag.exists():
            await asyncio.sleep(.05)
        port = int(flag.read_text())
        self.leaked = [_socket.create_connection(("127.0.0.1", port)) for _ in range(25)]
    self.leaker = asyncio.create_task(leak())
    await real(self)
Worker.heartbeat_loop = leaking
"""


class Leaking(Service):
    def __init__(self, root, kind):
        super().__init__(root, kind)
        self.tune(self.base / "worker/supervisor.py", LEAK_SECONDS=4, CHECK_SECONDS=1)
        self.tune(self.base / "worker/handover.py", ALIVE_SECONDS=.5)
        with (self.base / "worker/selfstat.py").open("a") as f:
            f.write("\nSECONDS = .5\n")
        with (self.base / "worker/main.py").open("a") as f:
            f.write(LEAK)


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_leaked_connections_bring_a_fresh_process(make, monkeypatch):
    import socket
    import threading
    monkeypatch.setitem(globals(), "Service", Leaking)
    site = make()
    first = site.pids()[0]
    with socket.create_server(("127.0.0.1", 0)) as server:
        def close():
            while True:
                try:
                    server.accept()[0].close()
                except OSError:
                    return
        threading.Thread(target=close, daemon=True).start()
        flag = site.flags / f"leak-{first}"
        flag.with_suffix(".tmp").write_text(str(server.getsockname()[1]))
        flag.with_suffix(".tmp").rename(flag)
        site.wait(lambda: site.owner() not in (None, first), 120)
    second = site.owner()
    assert "code=recycle_sockets" in site.log.read_text() and "close_wait=25" in site.log.read_text()
    assert any(p == first and b.get("self", {}).get("close_wait") == 25 for p, b in site.beats)
    assert site.take(1) == second and not site.ended(first) and not reported(site, second)
    site.wait(lambda: any(p == second and b.get("self") for p, b in site.beats))
    seen = [b["self"] for p, b in site.beats if p == second and b.get("self")][-1]
    assert seen["close_wait"] < 5 and seen["age_s"] < 60 and all(seen[k] > 0 for k in ("rss_mb", "fds", "tasks", "threads"))
    site.finish(0, 1)
    site.wait(lambda: len(site.done) == 2 and site.ended(first))
    assert {t: p for t, p, _ in site.done} == {IDS[0]: first, IDS[1]: second} and not site.offline


class Gone(Silent):
    def __init__(self, root, kind):
        super().__init__(root, kind)
        self.tune(self.base / "worker/supervisor.py", GONE_SECONDS=20, ASK_SECONDS=1)
        self.held, self.questions = [IDS[0]], []

    def request(self, path, pid, body):
        if path == "/w/tasks/held":
            self.questions.append(body)
            return 200, {"held": self.held}
        return super().request(path, pid, body)


def test_stuck_generation_is_ended_once_its_order_is_not_its_own(make, monkeypatch):
    monkeypatch.setitem(globals(), "Service", Gone)
    site = make()
    first, agent = site.pids()[0], site.info(0)[0]
    site.wait(lambda: sum(p == first for p, _ in list(site.beats)) >= 3)
    (site.flags / f"freeze-{first}").touch()
    site.wait(lambda: site.owner() not in (None, first), 120)
    second = site.owner()
    site.wait(lambda: len(site.questions) >= 3, 60)
    assert site.questions[0] == {"worker_id": "same:station",
                                 "orders": [{"id": IDS[0], "attempt": 2, "leased_at": "original"}]}
    assert not site.ended(first) and proc_start(agent)      # the server still counts it: never
    site.held = []
    site.wait(lambda: site.ended(first))
    site.wait(lambda: not proc_start(agent))                # and what it left behind goes too
    assert site.take(1) == second and site.p.poll() is None and not site.offline
    assert "stuck without an order" in site.log.read_text()


def test_time_asleep_is_not_silence(watched):
    sup = watched
    sup.check()
    sup.pass_time(4000)     # the supervisor did not run either
    sup.check()
    assert not sup.probing and not sup.silent(sup.owner.beat_at + 170)
