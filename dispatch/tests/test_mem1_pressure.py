"""an earlier change. Synthetic memory, process trees and temporary SQLite only."""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 2026-12-16: the memory gate is off by default (Maintainer). These tests check the gate itself, so they turn it on.
os.environ["AGENT_RUNTIME_MEM_GATE"] = "1"


def _gate_on():
    for name in ("worker.main", "server.app"):
        mod = sys.modules.get(name)
        if mod is not None:
            mod.MEM_GATE = True


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def gate_on():
    _gate_on()
    yield
from server import slots  # noqa: E402
from worker import mempressure as mp  # noqa: E402


# ---------------------------------------------------------------- pure rules

def test_mem_cap_and_reserve() -> None:
    assert slots.mem_reserve(8192) == 1536 and slots.mem_reserve(16384) == 2457 and slots.mem_reserve(None) == 1536
    assert slots.mem_cap(8192) == 13 and slots.mem_cap(7688) == 12 and slots.mem_cap(16384) == 27
    assert slots.mem_cap(3072) == 3 and slots.mem_cap(1800) == 1   # a small machine still runs one
    assert slots.mem_cap(None) is None and slots.mem_cap(0) is None and slots.mem_cap(True) is None


def test_mem_admit() -> None:
    adm = lambda *a: slots.mem_admit(*a)[0]  # noqa: E731
    assert adm(None, 8192, True, 3, 0)                   # no figure: as before
    assert adm(100, 8192, False, 3, 0)                   # stale: as before
    assert adm(1500, 8192, True, 0, 0)                   # idle: one order even on a full laptop
    assert not adm(900, 8192, True, 0, 0)                # idle but almost nothing free
    assert adm(2100, 8192, True, 1, 0)                   # 1536 + 512 = 2048 needed
    assert not adm(2000, 8192, True, 2, 0)
    assert not adm(2500, 8192, True, 1, 1)               # one order still growing: 1536 + 2 x 512 = 2560
    assert adm(2600, 8192, True, 1, 1)
    assert adm(2100, 8192, True, 9, 0)                   # ten light orders on 8 GB: memory, not a count, decides
    ok, why = slots.mem_admit(2000, 8192, True, 2, 0)
    assert not ok and "2048" in why


def test_levels() -> None:
    # 2026-12-18: MemAvailable / MemTotal decide; critical below max(500 MB, 10 %), tight below max(1000 MB, 20 %)
    assert mp.classify(4000, 8192) == mp.OK
    assert mp.classify(1600, 8192) == mp.TIGHT           # below max(1000, 1638)
    assert mp.classify(780, 8192) == mp.CRITICAL         # below max(500, 819)
    assert mp.classify(450, 2048) == mp.CRITICAL         # below max(500, 204)
    # PSI alone (system-wide, spikes on cgroup reclaim) never makes a roomy machine tight or critical
    assert mp.classify(4000, 8192, psi_some=30) == mp.OK
    assert mp.classify(4000, 8192, psi_full=25) == mp.OK
    assert mp.classify(1600, 8192, psi_full=25) == mp.CRITICAL   # short already: PSI sharpens it
    assert mp.classify(None, None, psi_full=25) == mp.CRITICAL   # nothing else to go by
    assert mp.classify(4000, 8192, mac_level=2) == mp.TIGHT
    assert mp.classify(4000, 8192, mac_level=4) == mp.CRITICAL
    assert mp.classify(None, None) == mp.OK


def test_sample_host_readings_are_ok() -> None:
    """Example memory sample: 6030 / 6045 of 7688 MB available was logged as critical, then ok, back and forth."""
    for avail in (6030, 6045):
        for prev in (None, mp.OK, mp.TIGHT, mp.CRITICAL):
            assert mp.classify(avail, 7688, psi_some=40, psi_full=30, prev=prev) == mp.OK
    files = {"/proc/meminfo": "MemTotal:  7872512 kB\nMemFree: 300000 kB\nMemAvailable:  6174720 kB\n",
             "/proc/pressure/memory": "some avg10=45.00 avg60=3.00 avg300=1.00 total=1\n"
                                      "full avg10=31.00 avg60=0.10 avg300=0.00 total=1\n"}
    info = mp.read_level("Linux", run=lambda c: "", read=lambda p: files.get(p, ""), prev=mp.CRITICAL)
    assert info["avail_mb"] == 6030 and info["total_mb"] == 7688 and info["level"] == mp.OK, info


def test_hysteresis() -> None:
    """A level is left only once available memory is clear of its line by max(256 MB, 5 %): no flapping."""
    total = 8192                               # critical < 819, tight < 1638, margin 409
    assert mp.lines(total) == {"critical": 819, "tight": 1638, "margin": 409}
    # hovering around the critical line: stays critical until 819 + 409
    assert mp.classify(800, total, prev=mp.OK) == mp.CRITICAL
    assert mp.classify(830, total, prev=mp.CRITICAL) == mp.CRITICAL
    assert mp.classify(1227, total, prev=mp.CRITICAL) == mp.CRITICAL
    assert mp.classify(1228, total, prev=mp.CRITICAL) == mp.TIGHT
    # tight -> ok only from 1638 + 409
    assert mp.classify(1700, total, prev=mp.TIGHT) == mp.TIGHT
    assert mp.classify(2046, total, prev=mp.TIGHT) == mp.TIGHT
    assert mp.classify(2046, total, prev=mp.CRITICAL) == mp.TIGHT
    assert mp.classify(2047, total, prev=mp.TIGHT) == mp.OK
    assert mp.classify(2047, total, prev=None) == mp.OK
    assert mp.classify(2047, total, prev=mp.OK) == mp.OK
    assert mp.classify(4000, total, prev=mp.CRITICAL) == mp.OK
    # going up needs no margin
    assert mp.classify(1600, total, prev=mp.OK) == mp.TIGHT
    # a sequence of readings around the line changes level once each way
    levels, prev = [], mp.OK
    for avail in (900, 810, 830, 805, 1000, 1100, 1300, 1250, 2100, 2000, 2100):
        prev = mp.classify(avail, total, prev=prev)
        levels.append(prev)
    changes = [b for a, b in zip([mp.OK] + levels, levels) if a != b]
    assert changes == [mp.TIGHT, mp.CRITICAL, mp.TIGHT, mp.OK], levels


def test_read_level_linux_and_macos() -> None:
    files = {"/proc/meminfo": "MemTotal:  7872512 kB\nMemFree: 100000 kB\nMemAvailable:  716800 kB\n",
             "/proc/pressure/memory": "some avg10=12.50 avg60=3.00 avg300=1.00 total=1\n"
                                      "full avg10=1.00 avg60=0.10 avg300=0.00 total=1\n"}
    info = mp.read_level("Linux", run=lambda c: "", read=lambda p: files.get(p, ""))
    assert info["total_mb"] == 7688 and info["avail_mb"] == 700 and info["psi_some"] == 12.5
    assert info["level"] == mp.CRITICAL, info            # 700 < max(500, 10 % of 7688)

    def run(cmd):
        if cmd[:2] == ["sysctl", "-n"] and cmd[2] == "hw.memsize":
            return str(8 << 30)
        if cmd[:2] == ["sysctl", "-n"] and cmd[2] == "kern.memorystatus_vm_pressure_level":
            return "4"
        if cmd == ["vm_stat"]:
            return "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 100000.\n"
        return ""
    info = mp.read_level("Darwin", run=run, read=lambda p: "")
    assert info["mac_level"] == 4 and info["level"] == mp.CRITICAL and info["avail_mb"] == 1562


PS = """    1     0   1000 launchd
  100     1  80000 python
  200   100 300000 codex
  210   200  20000 bash
  211   210 2500000 pytest
  212   210 400000 node
  300   100 250000 claude
  310   300 100000 bash
  400   100 900000 pip
"""


def test_proc_tree() -> None:
    t = mp.proc_table(run=lambda c: PS)
    assert t[211] == (210, 2441, "pytest")
    assert sorted(mp.descendants(t, 200)) == [210, 211, 212]
    assert mp.tree_mb(t, 200) == 292 + 19 + 2441 + 390
    assert mp.biggest_child(t, 200)[:1] == (211,)         # pytest, not codex itself
    assert mp.biggest_child(t, 300) is None              # nothing under claude is worth ending
    assert mp.biggest_child({200: (1, 9000, "codex")}, 200) is None


# ---------------------------------------------------------------- server

def server_checks() -> None:
    from fastapi.testclient import TestClient
    os.environ.update(AGENT_RUNTIME_DB=str(Path(tempfile.mkdtemp(prefix="ar-mem1-")) / "t.db"),
                      AGENT_RUNTIME_API_KEY="test-mem1-key-0123456789abcdef", AGENT_RUNTIME_ENV_FILE="/nonexistent",
                      AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS="1", AGENT_RUNTIME_MEM_DISPATCH="1")
    from common import config
    from server import app as appmod
    KEY = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
    with TestClient(appmod.app) as c:
        def add(name, host):
            code = c.post("/v1/enroll", headers=KEY, json={}).json()["code"]
            tok = c.post("/w/enroll", json={"code": code, "name": name, "host": host}).json()["worker_token"]
            r = c.post("/w/register", headers={"Authorization": "Bearer " + tok},
                       json={"name": name, "host": host, "adapters": ["codex"], "max_concurrency": 10,
                             "features": ["slots"]})
            appmod.db.run("INSERT OR IGNORE INTO adapter_usage(host, adapter) VALUES(?,?)", host, "codex")
            appmod.db.run("UPDATE adapter_usage SET account_auto='subscription' WHERE host=? AND adapter='codex'", host)
            return r.json()["worker_id"], tok

        def mem(host, avail, total=8192, age=0):
            appmod.db.run("""INSERT INTO machine_info(host, mem_avail_mb, mem_total_mb, reported_at) VALUES(?,?,?,?)
                             ON CONFLICT(host) DO UPDATE SET mem_avail_mb=excluded.mem_avail_mb,
                             mem_total_mb=excluded.mem_total_mb, reported_at=excluded.reported_at""",
                          host, avail, total, appmod.now(-age))

        def lease(w):
            return c.post("/w/lease?wait=0", headers={"Authorization": "Bearer " + w[1]},
                          json={"worker_id": w[0]}).json()["task"]

        def submit(**kw):
            return c.post("/v1/tasks", headers=KEY, json={"prompt": "x", "adapter": "codex"} | kw).json()["id"]

        a = add("a", "mem-a")
        appmod.db.run("INSERT OR REPLACE INTO machine_slots(host, adapter, slots) VALUES(?,?,?)", "mem-a", "codex", 10)
        w = appmod.require_worker(a[0])
        mem("mem-a", 6000)
        assert appmod.worker_cap(w) == 10, appmod.worker_cap(w)         # 8 GB holds 13: the 10 slots decide
        mem("mem-a", 2000, total=3072)
        assert appmod.worker_cap(w) == 10, appmod.worker_cap(w)         # slots only, memory no longer caps
        mem("mem-a", 10, total=3072, age=121)
        assert appmod.worker_cap(w) == 10 and appmod.mem_ok(w)
        mem("mem-a", None, total=3072)
        assert appmod.worker_cap(w) == 10 and appmod.mem_ok(w)
        mem("mem-a", 10, total=3072)
        appmod.MEM_DISPATCH = False                                      # the legacy flag no longer decides
        assert appmod.worker_cap(w) == 10 and not appmod.mem_ok(w)
        appmod.MEM_DISPATCH = True

        # MEM-ROOM (2026-12-22, replaces 2026-12-17 "memory never stops order-taking" after 示例工位's OOM): a machine
        # whose available memory cannot hold one more order (1.5 GiB each by default) takes none this round.
        t1 = submit()
        mem("mem-a", 10)
        assert lease(a) is None and not appmod.mem_ok(w)
        mem("mem-a", 6000)                                               # the next report with room: it takes it
        got = lease(a)
        assert got and got["id"] == t1
        t2 = submit()
        mem("mem-a", 10)                                                 # busy and almost nothing free: holds
        assert lease(a) is None
        assert appmod.get_task(t1)["status"] in ("leased", "running")   # the running order is left alone
        mem("mem-a", 6000)
        got = lease(a)
        assert got and got["id"] == t2
        assert appmod.mem_ok(w)

        # AGENT_RUNTIME_MEM_PER_ORDER_MB=0 turns MEM-ROOM off: memory then only warns (the 2026-12-17 behaviour)
        os.environ["AGENT_RUNTIME_MEM_PER_ORDER_MB"] = "0"
        try:
            t3 = submit()
            mem("mem-a", 10)                                             # almost nothing free: still takes it
            assert appmod.mem_ok(w)
            got = lease(a)
            assert got and got["id"] == t3
        finally:
            os.environ.pop("AGENT_RUNTIME_MEM_PER_ORDER_MB", None)


class FakeProc:
    def __init__(self, pid):
        self.pid, self.returncode = pid, None


class FakeAdapter:
    def __init__(self, pid):
        self.proc = FakeProc(pid)


def test_allowlist():
    assert mp.classify(10, 8192, mac_level=2) == mp.TIGHT
    for name in ("codex", "claude", "node", "bash", "python", "npm", "cargo", "go", "unknown"):
        assert mp.biggest_child({2: (1, 999, name)}, 1) is None
    for command in ("npm install", "yarn install", "pnpm install", "go build", "cargo build",
                    "node /bin/tsc", "node /bin/webpack", "node /bin/vite.js", "python -m pytest",
                    "python3 -m pip", "uv pip install", "node /bin/npm-cli.js install"):
        ps = "2 1 999999 " + command.split()[0] + " " + command
        assert mp.biggest_child(mp.proc_table(lambda _: ps), 1), command
    for command in ("node /bin/codex.js pytest", "node /bin/claude.js vite", "npm run install",
                    "cargo run build", "go test", "python other.py pytest"):
        ps = "2 1 999999 " + command.split()[0] + " " + command
        assert not mp.biggest_child(mp.proc_table(lambda _: ps), 1), command


def test_worker(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", "/nonexistent")
    monkeypatch.delenv("AGENT_RUNTIME_MEM_KILL", raising=False)
    from worker import main as wm
    monkeypatch.setattr(wm, "MEM_GUARD_SECONDS", 3)   # the guard is off by default; this tests the guard itself
    assert not wm.MEM_KILL
    events, killed = [], []
    w = wm.Worker.__new__(wm.Worker)
    w.mem, w.mem_acted_at, w.mem_critical_n = {"level": mp.OK}, float("-inf"), 0
    w.live_adapters = {"old": FakeAdapter(200), "new": FakeAdapter(300)}
    w.task_stops, w.installers, w.lease_poll = {}, {}, None
    for i, tid in enumerate(("old", "new")):
        async def emit(kind, payload, tid=tid):
            events.append((tid, kind, payload))
        w.task_stops[tid] = ([], asyncio.Event(), emit, float(i))

    table = mp.proc_table(lambda _: PS)
    monkeypatch.setattr(mp, "proc_table", lambda: table)
    monkeypatch.setattr(wm.os, "kill", lambda pid, sig: killed.append(pid))
    info = {"level": mp.TIGHT, "avail_mb": 200, "total_mb": 8192}
    monkeypatch.setattr(mp, "read_level", lambda **kw: info.copy())

    def tick():
        w.mem_acted_at = float("-inf")
        return asyncio.run(w.mem_guard_once())

    async def not_paused():
        w.lease_poll = asyncio.create_task(asyncio.sleep(60))
        await w.mem_guard_once()
        await asyncio.sleep(0)
        assert not w.lease_poll.cancelled()   # 2026-12-17 Maintainer: tight memory never stops order-taking
        w.lease_poll.cancel()
        w.lease_poll = None
    asyncio.run(not_paused())
    assert not events and not killed
    info["level"] = mp.CRITICAL
    assert tick() == "kill_child"
    assert asyncio.run(w.mem_guard_once()) is None  # cooldown
    assert events[-1][:2] == ("old", "mem") and events[-1][2]["pid"] == 211 and events[-1][2]["dry_run"]
    # 2026-12-18: record only, so one record per critical episode (no repeated 「本应停下本单」)
    for _ in range(5):
        assert tick() is None
    assert len(events) == 1
    # Even with AGENT_RUNTIME_MEM_KILL=1 nothing is killed or stopped: record only.
    monkeypatch.setattr(wm, "MEM_KILL", True)
    info["level"] = mp.OK
    assert tick() is None
    info["level"] = mp.CRITICAL                     # a new episode: one more record
    assert tick() in ("kill_child", "evict") and events[-1][2]["dry_run"]
    assert tick() is None and len(events) == 2
    assert not killed and not any(stop for stop, *_ in w.task_stops.values())
    assert not w.task_stops["new"][1].is_set() and not w.task_stops["old"][1].is_set()


def test_idle_guard(tmp_path, monkeypatch):
    """2026-12-17 Maintainer: a memory warning at startup does not hold the first poll."""
    from unittest.mock import AsyncMock
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", "/nonexistent")
    monkeypatch.setenv("AGENT_RUNTIME_REPOS", "")
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    from worker import main as wm
    monkeypatch.setattr(wm, "MEM_GUARD_SECONDS", 0.02)
    monkeypatch.setattr(wm, "PROBE_SECONDS", 0)
    monkeypatch.setattr(wm, "reap_leftovers", AsyncMock())
    monkeypatch.setattr(wm.storage, "loop", AsyncMock())
    levels = iter([mp.TIGHT, mp.TIGHT, mp.OK])
    monkeypatch.setattr(mp, "read_level", lambda **kw: {"level": next(levels, mp.OK)})

    async def exercise():
        w = wm.Worker.__new__(wm.Worker)
        w.work_root, w.procs, w.worker_id = tmp_path, None, "w"
        w.register, w.heartbeat_loop, w.cleanup_loop = AsyncMock(), AsyncMock(), AsyncMock()
        w.running, w.task_stops, w.max_concurrency = {}, {}, 1
        w.upgrade_to = w.git_to = w.lease_poll = None
        poll = asyncio.Event()
        observed = []

        async def post(path, body):
            if path == "/w/cloud-space/status":     # asked once at the start; not an order poll
                return SimpleNamespace(status_code=404)
            observed.append((path, w.mem["level"]))
            poll.set()
            await asyncio.Future()

        w.post = post
        service = asyncio.create_task(w.serve())
        try:
            await asyncio.wait_for(poll.wait(), 60)
            assert observed and observed[0][0] == "/w/lease"
        finally:
            service.cancel()
            for task in w.background:
                task.cancel()
            await asyncio.gather(service, *w.background, return_exceptions=True)

    asyncio.run(exercise())


def test_server() -> None:
    """In a process of its own: the app's MCP session manager starts once per process (other tests start it too)."""
    import subprocess
    r = subprocess.run([sys.executable, __file__, "--server"], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-4000:]


if __name__ == "__main__":
    server_checks()


def test_mac_warn_idle_still_leases(monkeypatch):
    """2026-12-16/17: memory never holds order-taking, at any level, busy or idle."""
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", "/nonexistent")
    from worker import main as wm
    monkeypatch.setattr(wm, "MEM_GUARD_SECONDS", 3)
    w = wm.Worker.__new__(wm.Worker)
    for running in ({}, {"t": object()}):
        for mem in ({"level": mp.TIGHT, "mac_level": 2}, {"level": mp.CRITICAL, "mac_level": 4},
                    {"level": mp.TIGHT, "mac_level": None}, {"level": mp.OK}):
            w.running, w.mem = running, mem
            assert not w.lease_held()


def test_guard_off_by_default(monkeypatch):
    """with AGENT_RUNTIME_MEM_GUARD_SECONDS unset the guard does nothing: no sampling, no stop, no kill."""
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", "/nonexistent")
    monkeypatch.delenv("AGENT_RUNTIME_MEM_GUARD_SECONDS", raising=False)
    from worker import main as wm
    assert wm.MEM_GUARD_SECONDS == 0
    w = wm.Worker.__new__(wm.Worker)
    w.running = {"t": object()}
    w.mem = {"level": mp.CRITICAL, "mac_level": 4}
    assert not w.lease_held()
    called = []
    monkeypatch.setattr(mp, "read_level", lambda **kw: called.append(1) or {"level": mp.CRITICAL})
    assert asyncio.run(w.mem_guard_once()) is None and not called
    asyncio.run(w.mem_guard_loop())
