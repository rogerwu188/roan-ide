"""Workload-aware choice at the lease boundary. Local database and synthetic pollers only."""
import asyncio
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import pytest

from common import machine
from server import app as s, host_spread
from test_lease_admission import client, register, submit, lease, heartbeat, occupy, WORKER  # noqa: F401
from worker import main


@pytest.fixture
def pair(client, monkeypatch):
    # Keep multiple independent HTTP requests inside one broadcast.
    start = datetime.now(timezone.utc)
    counter = count()
    monkeypatch.setattr(s, "now", lambda offset=0: (start + timedelta(seconds=offset, microseconds=next(counter)))
                        .strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    three, four = register(client, 3), register(client, 4)
    for host in ("host3", "host4"):
        s.op_set_slots(host, "codex", 10)
    return three, four


def end(c, wid, tid):
    c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json={"worker_id": wid, "status": "succeeded"}
           ).raise_for_status()


def prep(c, wid, seconds):
    tid = occupy(c, wid)
    timing = {"launched": True, "total_ms": int(seconds * 1000) + 300,
              "steps_ms": {"启动执行器": 300, "检出": int(seconds * 1000)}}
    c.post(f"/w/tasks/{tid}/events", headers=WORKER, json={
        "worker_id": wid, "events": [{"kind": "prep_timing", "payload": timing}]}).raise_for_status()
    end(c, wid, tid)


@pytest.mark.parametrize("signal", ["running", "cpu", "memory", "prep", "combined"])
def test_lighter_poll_wins_even_if_busy_machine_asks_first(client, pair, signal):
    three, four = pair
    if signal in ("running", "combined"):
        occupy(client, four)
    if signal in ("cpu", "combined"):
        heartbeat(client, three, machine={"cpu_busy_pct": 6})
        heartbeat(client, four, machine={"cpu_busy_pct": 95})
    if signal in ("memory", "combined"):
        heartbeat(client, three, machine={"mem_total_mb": 16384, "mem_avail_mb": 14336})
        heartbeat(client, four, machine={"mem_total_mb": 16384, "mem_avail_mb": 4096})
    if signal in ("prep", "combined"):
        # The most recent successful (warm) host was also the slowest one.
        prep(client, three, 2.5)
        prep(client, four, 60)
    s.polling[three] = 1
    tid = submit(client)
    assert lease(client, four) is None
    assert lease(client, three)["id"] == tid
    note = client.get("/v1/tasks/" + tid).json()["dispatch_note"]
    assert f"{3:d}#" in note
    if signal in ("prep", "combined"):
        assert "准备 2.5 秒" in note and "准备 60 秒" in note
    # Explicit pin and a sole active poll still work.
    occupy(client, four)
    s.polling.clear()
    tid = submit(client)
    assert lease(client, four)["id"] == tid


def test_equal_ready_hosts_rotate_and_unavailable_never_wins(client, pair):
    three, four = pair
    for wid in pair:
        heartbeat(client, wid, machine={"cpu_busy_pct": 10})
    first = submit(client)
    assert lease(client, four)["id"] == first
    end(client, four, first)
    s.polling[three] = 1
    second = submit(client)
    assert lease(client, four) is None
    assert lease(client, three)["id"] == second
    end(client, three, second)
    s.polling.clear()
    s.polling[four] = 1
    third = submit(client)
    assert lease(client, three) is None
    assert lease(client, four)["id"] == third
    heartbeat(client, three, machine={"mem_total_mb": 8192, "mem_avail_mb": 900, "cpu_busy_pct": 0})
    s.polling[three] = 1
    tid = submit(client)
    assert lease(client, four)["id"] == tid


def test_measurements_expire_and_noisy_reports_do_not_count_twice(client, pair, monkeypatch):
    t = [0.]
    monkeypatch.setattr(host_spread, "clock", lambda: t[0])
    def beat(cpu, avail):
        heartbeat(client, pair[0], machine={"cpu_busy_pct": cpu, "mem_total_mb": 10000, "mem_avail_mb": avail})
    def snapshot():
        return s.machine_view("host3")["recent_load"]
    beat(1, 1000)
    beat(90, 2000)
    t[0] += 30
    beat(10, 6000)
    assert snapshot() == dict(cpu_pct=50, memory_pct=60, prepare_s=None)
    t[0] += 30
    beat(True, 10001)
    assert snapshot() == dict(cpu_pct=10, memory_pct=40, prepare_s=None)
    t[0] += 30
    beat(101, -1)
    assert snapshot() == dict(cpu_pct=None, memory_pct=None, prepare_s=None)


def test_previous_five_preparations_once_per_lease_and_expiry(client):
    db = s.db
    leases = {i: s.now(i) for i in range(9)}

    def add(i, ms, launched=True):
        task = dict(id=str(i), leased_at=leases[i], worker_host="host3")
        timing = dict(launched=launched, total_ms=ms, steps_ms={"启动执行器": 100})
        host_spread.note_preparation(db, task, timing, s.now(i))
    add(0, 60000)
    for i in range(1, 6):
        add(i, i * 1000 + 100)
    add(5, 90000)
    add(6, 90000, False)
    add(7, True)
    add(8, -1)
    assert host_spread.measurements(db, "host3", s.now(-86400))["prepare_s"] == 3
    assert host_spread.measurements(db, "host3", s.now(6))["prepare_s"] is None


def test_worker_cpu_counters_and_missing_samples(monkeypatch):
    assert machine.cpu_ticks("Linux", lambda _: "cpu  10 2 3 70 10 3 1 1 8 0\ncpu0 1") == (20, 100)
    assert machine.cpu_ticks("Linux", lambda _: "cpu bad 2 3 4") is None
    assert machine.cpu_busy_pct((20, 100), (20, 100)) is None
    assert machine.cpu_busy_pct((20, 100), (3, 5)) is None
    assert machine.cpu_busy_pct((20, 100), (20, 200)) == 0
    w = main.Worker.__new__(main.Worker)
    w.identity, w.work_root = {}, "/"
    ticks = iter([(20, 100), (80, 200), (85, 300), None])
    times = iter([0, 15, 90, 105])
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: next(times)))
    monkeypatch.setattr(machine, "read_resources", lambda _: {"mem_avail_mb": 4096})
    monkeypatch.setattr(machine, "cpu_ticks", lambda: next(ticks))
    reports = [asyncio.run(w.machine_report())["machine"] for _ in range(4)]
    assert [r.get("cpu_busy_pct") for r in reports] == [None, 60, None, None]
    assert all(r["mem_avail_mb"] == 4096 for r in reports)


def test_old_backlog_gets_one_choice_without_repeated_deferral(client, pair):
    three, four = pair
    heartbeat(client, three, machine={"cpu_busy_pct": 5})
    heartbeat(client, four, machine={"cpu_busy_pct": 90})
    s.polling[three] = 1
    middle = register(client, 5)
    heartbeat(client, middle, machine={"cpu_busy_pct": 50})
    for stale in (False, True):
        tid = submit(client)
        s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-3), tid)
        assert lease(client, four) is None
        assert lease(client, middle) is None
        assert lease(client, four if stale else three)["id"] == tid
        assert not host_spread.was_offered(s.db, tid, four)


@pytest.mark.parametrize("adapter", [None, "codex"])
def test_auto_session_uses_load_without_changing_named_session(client, pair, adapter):
    three, four = pair
    heartbeat(client, three, machine={"cpu_busy_pct": 88})
    heartbeat(client, four, machine={"cpu_busy_pct": 10})
    def create(name, pin=None):
        s.connector_session({"role": "admin"}, "default", name, machine=pin, adapter="codex",
                            staff=s.StaffFields(role="核对工位"))
        return s.psession_get("default", name)["worker_id"]
    assert create("automatic") == four
    assert create("pinned", f"{3:d}#") == three
    s.polling[four] = 1
    tid = submit(client, project="default", adapter=adapter)
    assert lease(client, three) is None
    assert lease(client, four)["id"] == tid
    assert s.get_task(tid)["psession"] == "automatic"
    fixed = submit(client, project="default", session="pinned")
    assert lease(client, three)["id"] == fixed


def test_overloaded_host_is_last_in_its_tier(client, pair):
    f"""{2:d}#, 2026-12-24: load 37 on 4 cores with most processes waiting for the disk, so its CPU use looked low."""
    three, four = pair
    heartbeat(client, three, machine={"cpu_count": 4, "cpu_busy_pct": 15, "load1": 37.2})
    heartbeat(client, four, machine={"cpu_count": 4, "cpu_busy_pct": 95, "load1": 15.9})
    occupy(client, four)
    s.polling[four] = 1
    tid = submit(client)
    assert lease(client, three) is None
    assert lease(client, four)["id"] == tid
    note = client.get("/v1/tasks/" + tid).json()["dispatch_note"]
    assert f"{4:d}#" in note and "1 分钟负载 37.2（4 核）" in note
    # nobody else asks: the overloaded machine takes it at once
    s.polling.clear()
    tid = submit(client)
    assert lease(client, three)["id"] == tid


def test_all_overloaded_dispatches_as_usual(client, pair):
    three, four = pair
    heartbeat(client, three, machine={"cpu_count": 4, "cpu_busy_pct": 90, "load1": 80})
    heartbeat(client, four, machine={"cpu_count": 4, "cpu_busy_pct": 20, "load1": 30})
    s.polling[four] = 1
    tid = submit(client)
    assert lease(client, three) is None   # the usual comparison, once
    assert lease(client, four)["id"] == tid
    s.polling.clear()
    for wid in pair:
        tid = submit(client)
        assert lease(client, wid)["id"] == tid


@pytest.mark.parametrize("report,over", [
    ({"cpu_count": 4, "load1": 16.0}, False), ({"cpu_count": 4, "load1": 16.1}, True),
    ({"cpu_count": 16, "load1": 37}, False), ({"load1": 37}, False), ({"cpu_count": 4}, False),
    ({"cpu_count": 4, "load1": "37"}, False), ({"cpu_count": 4, "load1": True}, False),
    ({"cpu_count": 4, "load1": -1}, False)])
def test_overload_needs_a_valid_load_and_the_cores(client, pair, report, over):
    heartbeat(client, pair[0], machine=report)
    assert bool(host_spread.overload(s.db, "host3")) is over


def test_overload_expires(client, pair, monkeypatch):
    t = [0.]
    monkeypatch.setattr(host_spread, "clock", lambda: t[0])
    heartbeat(client, pair[0], machine={"cpu_count": 4, "load1": 40})
    assert host_spread.overload(s.db, "host3") == (40, 4)
    t[0] += 61
    assert host_spread.overload(s.db, "host3") is None
    heartbeat(client, pair[0], machine={"cpu_count": 4, "load1": 40})
    t[0] += 1
    heartbeat(client, pair[0], machine={"cpu_count": 4, "load1": 3})
    assert host_spread.overload(s.db, "host3") is None


def test_worker_reports_load(monkeypatch, tmp_path):
    monkeypatch.setattr(machine.os, "getloadavg", lambda: (37.204, 1, 1))
    assert machine.read_resources(tmp_path, "Linux", read=lambda p: "")["load1"] == 37.2

    def unavailable():
        raise OSError

    monkeypatch.setattr(machine.os, "getloadavg", unavailable)
    assert machine.read_resources(tmp_path, "Linux", read=lambda p: "")["load1"] is None
