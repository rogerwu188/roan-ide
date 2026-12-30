"""The cleanup beside running orders (worker/pace.py, worker/kept.py): it rests while the machine is behind, a round is
short and goes on where it stopped, a verdict stands for six hours, and the worker's own cgroup is not swapped out."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common import shield  # noqa: E402
from worker import cleanup, clean_policy, evict, homecache, kept, main, pace  # noqa: E402


class Reply:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def raise_for_status(self):
        assert self.status_code < 400

    def json(self):
        return self.data


def tid(n):
    return f"t_{n:016x}"


def task_dir(root, n, git=False):
    d = root / tid(n)
    d.mkdir(parents=True)
    (d / "notes.tmp").write_text("x")
    if git:
        repo = d / "repo"
        repo.mkdir()
        run = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                        check=True, capture_output=True)
        run("init", "-q", "-b", "main")
        (repo / "a.txt").write_text("work")
        run("add", ".")
        run("commit", "-qm", "work nobody else has")
    os.utime(d, (time.time() - 90000,) * 2)
    return d


@pytest.fixture
def rig(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setattr(cleanup, "STRICT", False)
    monkeypatch.setattr(cleanup, "disk_room", lambda path: (50 << 30, 100 << 30))
    w = object.__new__(main.Worker)
    w.work_root, w.busy_dirs, w.cleaning, w.worker_id = root, set(), {}, "w"
    w.running, w.cleanup_running, w.cleanup_id = {"t_other": object()}, None, None
    w.cleanup_ended_at = float("-inf")
    w.asked = []

    async def post(path, body, **_):
        w.asked.append(path)
        if path == "/w/tasks/cleanup":
            return Reply({"eligible": body["ids"], "confirmed": {}, "held": {}})
        if path == "/w/tasks/status":
            # Exercise the legacy eligibility and six-hour remove verdict route.
            return Reply({}, status=404)
        return Reply({"expired": [], "active": []})
    w.post = post

    async def nothing(*_):
        return 0
    w.evict = nothing
    return w


def rounds(w, **options):
    policies = []

    async def go():
        sweep = main.Worker.sweep

        async def seen(self, policy):
            policies.append(policy)
            await self.regular_sweep(policy, Path.home())
            self.cleanup_partial = policy.timed_out or policy.partial
        main.Worker.sweep = seen
        try:
            await w._cleanup_once(quick=True, **options)
        finally:
            main.Worker.sweep = sweep
    asyncio.run(go())
    return policies[0]


# ------------------------------------------------------------------ pressure

def test_rests_while_the_disk_is_behind(tmp_path, monkeypatch):
    psi = tmp_path / "io"
    monkeypatch.setattr(pace, "PSI", psi)
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS", "30")
    psi.write_text("some avg10=90.00 avg60=0 avg300=0 total=1\nfull avg10=15.10 avg60=0.00 avg300=0.00 total=1\n")
    slept = []
    p = pace.Pace(sleep=slept.append)
    for name in range(4500):
        (tmp_path / f"f{name}").touch() if name < 10 else None
    p.tick(1999)
    assert not slept
    calm = lambda s: (slept.append(s), psi.write_text("full avg10=3.00 avg60=0.00 avg300=0.00 total=1\n"))  # noqa: E731
    p.sleep = calm
    p.tick()                                      # the 2,000th file
    assert slept == [5]
    p.tick(2000)
    assert slept == [5]                           # nothing in the way: no rest
    late = [2.0]
    p.lag, p.sleep = lambda: late[0], lambda s: (slept.append(s), late.__setitem__(0, 0.0))
    p.look()                                      # macOS: the event loop's delay alone
    assert slept == [5, 5]


def test_one_rest_is_at_most_thirty_seconds(tmp_path, monkeypatch):
    monkeypatch.setattr(pace, "PSI", tmp_path / "io")
    (tmp_path / "io").write_text("full avg10=80.00 avg60=0 avg300=0 total=1\n")
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS", "30")
    now = [1000.0]
    monkeypatch.setattr(pace.time, "monotonic", lambda: now[0])
    slept = []
    p = pace.Pace(sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))
    p.look()
    assert slept == [5] * 6
    slept.clear()
    p.free = lambda: 1 << 30                      # emergency: half as many rests
    p.look()
    assert slept == [5] * 3


def test_loop_delay_is_seen_while_the_loop_is_stuck():
    async def go():
        watch, seen = pace.LoopWatch().start(), []
        await asyncio.sleep(0.05)
        t = threading.Timer(1.4, lambda: seen.append(watch.lag()))
        t.start()
        time.sleep(1.6)
        t.join()
        watch.stop()
        return seen[0]
    assert asyncio.run(go()) > 1


def test_child_commands_run_at_the_lowest_priority(monkeypatch):
    monkeypatch.setattr(pace.sys, "platform", "linux")
    monkeypatch.setattr(pace.shutil, "which", lambda name: "/usr/bin/" + name)
    assert pace.quiet(["git", "gc"]) == ["ionice", "-c", "3", "nice", "-n", "19", "git", "gc"]
    assert pace.gently(["git"]) == ["git"]        # not a cleanup: a helper the orders use too
    monkeypatch.setattr(pace.shutil, "which", lambda name: None)
    assert pace.quiet(["du"]) == ["du"]
    monkeypatch.setattr(pace.sys, "platform", "darwin")
    monkeypatch.setattr(pace.shutil, "which", lambda name: "/usr/sbin/" + name)
    assert pace.quiet(["du"]) == ["taskpolicy", "-b", "du"]


# ------------------------------------------------------------------ short rounds

def test_a_round_beside_orders_stops_and_the_next_goes_on(rig, monkeypatch):
    dirs = [task_dir(rig.work_root, n) for n in range(8)]
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_BUSY_SECONDS", "2")
    looked, idle = [], clean_policy.Policy.idle

    def slow(self, path):
        if path.name not in looked[-1:]:
            looked.append(path.name)
            time.sleep(0.7)
        return idle(self, path)
    monkeypatch.setattr(clean_policy.Policy, "idle", slow)
    started = time.monotonic()
    first = rounds(rig)
    assert time.monotonic() - started < 20 and (first.timed_out or first.partial)
    left = [d for d in dirs if d.exists()]
    assert 0 < len(left) < 8 and rig.cleanup_partial
    began = looked[0]
    assert Path(rig.work_root / ".state/cleanup-cursor.json").exists()
    assert main.Worker.cleanup_wait(rig) > 800     # 15 minutes between two rounds
    looked.clear()
    rounds(rig)
    assert looked[0] != began and looked[0] in {d.name for d in left}
    for _ in range(8):
        rounds(rig)
    assert not [d for d in dirs if d.exists()] and not rig.cleanup_partial


def test_what_never_fits_into_a_round_comes_last(rig):
    p = pace.Pace(busy=lambda: True)
    token = pace.CURRENT.set(p)
    try:
        cursor = pace.Cursor(rig.work_root)
        cursor.cut("b")
        assert cursor.order(["a", "b", "c"]) == ["b", "c", "a"]
        cursor.cut("b")
        assert cursor.order(["a", "b", "c"]) == ["c", "a", "b"]
        cursor.done("mirrors")
        cursor.save(finished=False)
        assert not pace.Cursor(rig.work_root).due("mirrors")
        p.busy = lambda: False                     # nothing runs: a whole round, in the usual order
        assert pace.Cursor(rig.work_root).due("mirrors") and cursor.order(["a", "b"]) == ["a", "b"]
        cursor.save(finished=True)
        assert not pace.Cursor(rig.work_root).row["steps"]
    finally:
        pace.CURRENT.reset(token)


def test_deleting_is_never_cut_short(tmp_path):
    p = pace.Pace(busy=lambda: True)
    p.limit = 0
    token = pace.CURRENT.set(p)
    try:
        gone = tmp_path / "gone"
        gone.mkdir()
        for n in range(2500):
            (gone / str(n)).touch()
        with pytest.raises(pace.TimeUp):
            cleanup.dir_bytes(gone)
        cleanup._force_rmtree(gone)
        assert not gone.exists()
    finally:
        pace.CURRENT.reset(token)


@pytest.mark.parametrize("change, waits", [
    ({}, True), ({"running": {}}, False), ({"cleanup_id": "c1"}, False), ({"upgrade_cleanup_due": True}, False),
    ({"free": 1 << 30}, True)])
def test_when_the_next_round_may_start(rig, monkeypatch, change, waits):
    rig.cleanup_ended_at = time.monotonic()
    if "free" in change:
        monkeypatch.setattr(cleanup, "disk_room", lambda path: (change["free"], 100 << 30))
    else:
        rig.__dict__.update(change)
    assert bool(main.Worker.cleanup_wait(rig)) is waits
    if "free" in change:
        assert main.Worker.cleanup_wait(rig) == pytest.approx(300, abs=1)


def test_rounds_with_nothing_to_do_come_less_often(rig, monkeypatch):
    f"""{0:d}#, 2026-12-25: 15 of 228 GB free, all of it the owner's files. A round every 15 minutes, for days."""
    now = [100_000.0]
    monkeypatch.setattr(main.time, "monotonic", lambda: now[0])
    asked = []
    rig.cleanup_requested = type("Event", (), {"set": lambda self: asked.append(now[0])})()
    rig.cleanup_partial, rig.cleanup_failed = True, False

    def ended(freed=0, free=15 << 30, partial=True, failed=False, **more):
        rig._disk_sample = (free >> 20, 228 << 10)
        rig.cleanup_partial, rig.cleanup_failed = partial, failed
        rig.cleanup_report = dict(freed_bytes=freed, free_bytes=free, stages=[], **more)
        rig.last_cleanup_at = rig.cleanup_ended_at = now[0]
        main.Worker.note_round(rig)
        return main.Worker.cleanup_interval(rig) / 60, main.Worker.cleanup_wait(rig) / 60

    rig._disk_sample = (15 << 10, 228 << 10)
    assert main.Worker.cleanup_interval(rig) == 600                       # before the first round
    assert [ended() for _ in range(7)] == [(20, 30), (40, 60), (80, 60), (160, 60), (320, 60), (360, 60), (360, 60)]
    rig.space_dirty, rig.last_quick_at = False, float("-inf")
    now[0] += 5 * 3600
    main.Worker.space_check(rig)
    assert not asked                                                      # nothing has changed
    main.Worker.space_check(rig, ended=True)
    assert asked == [now[0]]                                              # an order's directory may go now
    rig._disk_sample = (13 << 10, 228 << 10)
    assert main.Worker.cleanup_interval(rig) == 360 * 60
    rig._disk_sample = (13 * 1024 - 1, 228 << 10)                         # 2 GB less than the last round left
    assert main.Worker.cleanup_interval(rig) == 600 and main.Worker.cleanup_wait(rig) == 0
    main.Worker.space_check(rig)
    assert len(asked) == 2
    assert ended(free=5 << 30) == (5, 5)                                  # below 5%: emergency
    assert ended() == (360, 60) and ended(freed=256 << 20) == (10, 15)    # there was something to do
    assert ended() == (20, 30) and ended(finished_dirs={"freed_bytes": 1 << 30}) == (10, 15)
    assert ended() == (20, 30) and ended(failed=True) == (10, 15) and ended(partial=False) == (360, 30)
    left = rig.cleanup_left
    rig.cleanup_report = dict(freed_bytes=0, free_bytes=left - (3 << 30), stages=[])
    main.Worker.note_round(rig, quick=True)                               # says nothing about the rest of the disk
    assert (rig.cleanup_idle, rig.cleanup_left) == (1, left)
    rig.cleanup_report["finished_dirs"] = {"freed_bytes": 1 << 30}
    main.Worker.note_round(rig, quick=True)
    assert rig.cleanup_idle == 0


# ------------------------------------------------------------------ verdicts

def test_a_verdict_stands_for_six_hours(rig, monkeypatch):
    d = task_dir(rig.work_root, 1, git=True)
    (d / "outputs").mkdir()
    (d / "outputs/result.txt").write_text("not on the server")
    checked, real = [], cleanup.remove_dir
    monkeypatch.setattr(cleanup, "remove_dir", lambda *a, **k: (checked.append(1), real(*a, **k))[1])
    first = rounds(rig)
    assert d.exists() and len(checked) == 1
    data = json.loads((rig.work_root / ".state/cleanup-kept.json").read_text())
    row = data["rows"]["remove:" + d.name]
    assert row["head"] and row["mtime"] and row["reason"]
    second = rounds(rig)
    assert len(checked) == 1 and second.memory.skipped >= 1
    assert second.finished["kept_reasons"] == first.finished["kept_reasons"]        # the report says the same
    (d / "new.txt").write_text("changed")
    rounds(rig)
    assert len(checked) == 2
    data = json.loads((rig.work_root / ".state/cleanup-kept.json").read_text())
    data["rows"]["remove:" + d.name]["at"] -= 6 * 3600 + 1
    (rig.work_root / ".state/cleanup-kept.json").write_text(json.dumps(data))
    rounds(rig)
    assert len(checked) == 3
    rig.cleanup_running = "asked"                  # 立即清理: everything is looked at
    rounds(rig)
    assert len(checked) == 4 and d.exists()


def test_only_lasting_verdicts_and_at_most_two_thousand(tmp_path):
    assert kept.lasting("unverifiable", "no push receipt for HEAD") and kept.lasting("dirty", None)
    for code, detail in (("running", ""), ("salvage_deferred", ""), ("unverifiable", "remote did not answer"),
                         ("salvage_failed", "t_1: push_failed (x)"), ("not_reached", ""), ("unknown", None)):
        assert not kept.lasting(code, detail)
    store = kept.Kept(tmp_path, "v1")
    now = time.time()
    store.rows = {f"remove:{n}": {"head": "", "mtime": 1, "told": "", "reason": "dirty", "detail": "", "at": now - 5000 + n}
                  for n in range(2100)}
    store.save()
    assert len(kept.Kept(tmp_path, "v1").rows) == 2000 and "remove:2099" in kept.Kept(tmp_path, "v1").rows
    assert not kept.Kept(tmp_path, "v2").rows      # another version of the code judges for itself


# ------------------------------------------------------------------ the worker's cgroup

def test_the_worker_is_not_swapped_out(tmp_path, capsys):
    daemon = tmp_path / "ar-daemon"
    daemon.mkdir()
    (daemon / "memory.swap.max").write_text("max\n")
    (daemon / "memory.low").write_text("0\n")
    shield._stay_in_memory(daemon)
    assert (daemon / "memory.swap.max").read_text() == "0"
    assert (daemon / "memory.low").read_text() == str(256 << 20)
    (daemon / "memory.swap.max").unlink()          # no swap accounting: one line, nothing else
    shield._stay_in_memory(daemon)
    assert "memory.swap.max not set" in capsys.readouterr().out and not (daemon / "memory.swap.max").exists()
