"""Machine lease evidence, admission and failover. No real worker or network."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-test")
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "lease.db")))
    monkeypatch.setattr(s, "package_info", lambda: {})
    monkeypatch.setattr(s, "polling", {})
    monkeypatch.setattr(s, "LEASE_SECONDS", 90)
    tick = SimpleNamespace(t=0)
    origin = s.datetime.now(s.timezone.utc)
    monkeypatch.setattr(s, "now", lambda offset=0: (origin + s.timedelta(seconds=tick.t + offset)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"))
    for wid, host in (("a", "three"), ("b", "three"), ("c", "four")):
        s.db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                    VALUES(?,?,?,'["codex"]','["prep"]','online',8,?)""", wid, wid, host, s.now())
    yield s, tick
    s.db.conn.close()


def held(s, wid="a", seconds=-1, attempts=1):
    if seconds < 0:  # simulate a real expiry, including all workers on this host
        s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE host=(SELECT host FROM workers WHERE id=?)",
                 s.now(-601), wid)
    tid = s.create_task(s.TaskIn(prompt="test", max_attempts=attempts))[0]["id"]
    s.db.run("""UPDATE tasks SET worker_id=?, status='running', leased_at=?, lease_expires_at=?
                WHERE id=?""", wid, s.now(-700 if seconds < 0 else -100), s.now(seconds), tid)
    return tid


def test_pause_and_resume(runtime, monkeypatch):
    s, tick = runtime
    held(s)
    s.reap_expired_leases()
    assert not s.lease_paused("three")
    tick.t += 1801
    held(s, "b")
    s.reap_expired_leases()
    assert not s.lease_paused("three")
    survivor = held(s, seconds=60)
    for wid in ("a", "b"):
        held(s, wid)
        s.reap_expired_leases()
    alert, = s.db.all("SELECT * FROM tasks WHERE created_by='lease-monitor'")
    assert (alert["target"], alert["kind"]) == ("Operations", "inbox")
    assert s.machine_view("three")["lease_paused"]
    assert not s.lease_paused("four")
    assert s.get_task(survivor)["status"] == "running"
    s.create_task(s.TaskIn(prompt="new"))
    for wid in ("a", "b"):
        assert not s.try_lease(s.require_worker(wid))
    assert asyncio.run(s.renew(survivor, s.WorkerIn(worker_id="a")))["ok"]
    path = "/v1/machines/three/resume-leases"
    client = TestClient(s.app)
    assert client.post(path).status_code == 401
    monkeypatch.setitem(s.app.dependency_overrides, s.api_auth, lambda: {"role": "member"})
    assert client.post(path).status_code == 403
    monkeypatch.delitem(s.app.dependency_overrides, s.api_auth)
    assert client.post(path, headers={"Authorization": "Bearer admin-test"}).is_success
    assert not s.try_lease(s.require_worker("b"))  # still offline after the expiry
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id='b'", s.now())
    assert s.try_lease(s.require_worker("b"))
    held(s)
    s.reap_expired_leases()
    assert not s.lease_paused("three")


def test_continuous_renewals(runtime):
    s, tick = runtime
    held(s)
    held(s)
    tid = held(s, seconds=90)
    s.reap_expired_leases()
    owner = s.WorkerIn(worker_id="a")
    assert s.machine_view("three")["renew_warn"]
    asyncio.run(s.renew_probe(s.WorkerIn(worker_id="b")))
    assert not s.db.one("SELECT healthy_since FROM machine_leases WHERE host='three'")["healthy_since"]
    assert asyncio.run(s.renew(tid, s.WorkerIn(worker_id="b"))).status_code == 409
    assert not s.machine_view("three")["last_renew_at"]
    assert asyncio.run(s.renew(tid, owner))["ok"]
    assert s.machine_view("three")["last_renew_at"] == s.now()
    tick.t = 45
    assert not s.machine_view("three")["renew_warn"]
    tick.t += 1
    assert s.machine_view("three")["renew_warn"]
    for i in range(61):
        assert s.lease_paused("three")
        assert asyncio.run(s.renew(tid, owner))["ok"]
        tick.t += 30
    assert not s.lease_paused("three")


def test_idle_recovery(runtime, tmp_path):
    s, tick = runtime
    held(s)
    held(s)
    s.reap_expired_leases()
    s.db.conn.close()
    s.db = s.DB(str(tmp_path / "lease.db"))
    beat = s.HeartbeatIn(worker_id="a")
    tick.t += 2000
    assert asyncio.run(s.heartbeat(beat))["lease_probe"]
    for i in range(61):
        assert s.lease_paused("three")
        asyncio.run(s.renew_probe(beat))
        tick.t += 30
    assert not asyncio.run(s.heartbeat(beat))["lease_probe"]
    assert not s.machine_view("three")["last_renew_at"]


@pytest.mark.parametrize("full", [False, True])
def test_retry_host(runtime, full):
    s, _ = runtime
    tid = held(s, attempts=2)
    s.reap_expired_leases()
    s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now())
    s.polling.update(a=1, c=1)
    if full:
        s.db.run("UPDATE workers SET max_concurrency=1 WHERE id='c'")
    held(s, "c", seconds=90)
    if not full:
        for wid in ("a", "b"):
            assert not s.try_lease(s.require_worker(wid))
    retry = s.try_lease(s.require_worker("a" if full else "c"))
    assert (retry["id"], retry["attempt"]) == (tid, 1)


@pytest.mark.parametrize("status,reason", [(200, "ok"), (409, "HTTP_409"), (503, "HTTP_503"), (0, "ReadTimeout")])
def test_worker_evidence(tmp_path, monkeypatch, status, reason):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    from worker import main as w
    logs = []
    monkeypatch.setattr(w, "log", logs.append)
    monkeypatch.setattr(w.machine_info, "read_resources", lambda _: dict(mem_avail_mb=12, disk_free_mb=34))

    async def post(*args):
        if status:
            return httpx.Response(status, text="sensitive")
        raise httpx.ReadTimeout("sensitive")

    worker = object.__new__(w.Worker)
    worker.worker_id, worker.work_root, worker.post = "a", tmp_path, post
    worker.live_adapters = {"job": SimpleNamespace(proc=SimpleNamespace(returncode=None))}
    assert asyncio.run(worker.renew_once("job")) == status
    line, = logs
    assert reason in line and "elapsed_ms=" in line and "sensitive" not in line
    if status != 200:
        assert "mem_avail_mb=12 disk_free_mb=34 agent_alive=True" in line


def test_events_keep_lease_without_renew(runtime):
    s, tick = runtime
    tid = s.create_task(s.TaskIn(prompt="job", max_attempts=1))[0]["id"]
    job = s.try_lease(s.require_worker("a"))
    assert job["id"] == tid
    owner = dict(worker_id="a", attempt=job["attempt"], leased_at=job["leased_at"])
    for _ in range(4):
        tick.t += 60
        r = asyncio.run(s.post_events(tid, s.EventsIn(**owner, events=[dict(kind="log", payload={"text": "hi"})])))
        assert r == {"ok": True, "accepted": 1}
        s.reap_expired_leases()
        t = s.get_task(tid)
        assert (t["status"], t["attempt"], s._json_list(t["stops"])) == ("running", 0, [])
        assert t["lease_expires_at"] == s.now(90)
    assert s.machine_view("three")["last_renew_at"] == s.now()


def test_healthy_heartbeat_not_paused_by_expiries(runtime):
    s, tick = runtime
    for _ in range(2):
        tid = s.create_task(s.TaskIn(prompt="job", max_attempts=2))[0]["id"]
        s.db.run("""UPDATE tasks SET worker_id='a', status='running', leased_at=?, lease_expires_at=?
                    WHERE id=?""", s.now(-700), s.now(-1), tid)
        s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE host='three'", s.now())
        s.reap_expired_leases()
        t = s.get_task(tid)
        assert (t["status"], t["attempt"], s._json_list(t["stops"])[-1]["reason"]) == ("queued", 1, "LEASE_EXPIRED")
    assert not s.lease_paused("three")
    assert not s.db.all("SELECT * FROM tasks WHERE created_by='lease-monitor'")


def test_recent_event_not_counted_toward_pause(runtime):
    s, tick = runtime
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE host='three'", s.now(-601))
    tid = s.create_task(s.TaskIn(prompt="job", max_attempts=2))[0]["id"]
    s.db.run("""UPDATE tasks SET worker_id='a', status='running', leased_at=?, lease_expires_at=?,
                last_output_at=? WHERE id=?""", s.now(-700), s.now(-1), s.now(-5), tid)
    # A recent event of this order keeps it alive; an explicit stop still never pauses the machine on it.
    s.reap_expired_leases()
    assert s.get_task(tid)["status"] == "running"
    s.stop_task(s.get_task(tid), "LEASE_EXPIRED", "lease expired on worker a", "server")
    t = s.get_task(tid)
    assert (t["status"], t["attempt"], s._json_list(t["stops"])[-1]["reason"]) == ("queued", 1, "LEASE_EXPIRED")
    assert not s.lease_paused("three")


def test_lost_machine_still_expires_requeues_and_pauses(runtime):
    s, tick = runtime
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE host='three'", s.now(-601))
    for _ in range(2):
        tid = s.create_task(s.TaskIn(prompt="job", max_attempts=2))[0]["id"]
        s.db.run("""UPDATE tasks SET worker_id='a', status='running', leased_at=?, lease_expires_at=?
                    WHERE id=?""", s.now(-700), s.now(-1), tid)
        s.reap_expired_leases()
        t = s.get_task(tid)
        assert (t["status"], t["attempt"], s._json_list(t["stops"])[-1]["reason"]) == ("queued", 1, "LEASE_EXPIRED")
    assert s.lease_paused("three")
    alert, = s.db.all("SELECT * FROM tasks WHERE created_by='lease-monitor'")
    assert alert["kind"] == "inbox"


@pytest.mark.parametrize("reason,exit_code", [("WORKER_UPGRADE", None), ("AGENT_FAILED", -15), ("AGENT_FAILED", 143)])
def test_upgrade_and_signal_preserve_attempt_and_fence_old_owner(runtime, reason, exit_code):
    s, _ = runtime
    tid = held(s, seconds=90, attempts=1)
    old = s.get_task(tid)
    body = s.CompleteIn(worker_id="a", status="failed", error_code=reason, result={"exit_code": exit_code},
                        leased_at=old["leased_at"], attempt=old["attempt"])
    assert asyncio.run(s.complete(tid, body))["status"] == "queued"
    t = s.get_task(tid)
    assert t["attempt"] == old["attempt"] and not t["error_code"] and not t["finished_at"]
    assert s._json_list(t["stops"])[0]["host"] == "three"
    s.polling["c"] = 1  # the alternative to the failed machine is actually polling
    assert not s.try_lease(s.require_worker("a")) and not s.try_lease(s.require_worker("b"))
    retry = s.try_lease(s.require_worker("c"))
    assert retry["id"] == tid and retry["attempt"] == old["attempt"]
    assert asyncio.run(s.complete(tid, body)).status_code == 409
    assert not s.lease_paused("three")
    assert s.db.one("SELECT COUNT(*) n FROM receipts WHERE task_id=? AND type='retry'", tid)["n"] == 1


def test_old_worker_is_never_refused_or_stopped_for_a_new_version(runtime, monkeypatch):
    """2026-12-17 Maintainer: in the pool = takes orders, whatever the version. No server-side drain clock for a 0.4.0
    (or any) worker: its running order is never handed back, and it keeps getting new ones."""
    s, tick = runtime
    monkeypatch.setattr(s, "SERVER_CODE", "b" * 40)
    monkeypatch.setattr(s, "time", SimpleNamespace(monotonic=lambda: tick.t))
    s.db.run("UPDATE workers SET version='0.4.0', code_sha=? WHERE id='a'", "a" * 40)
    s.db.run("DELETE FROM workers WHERE id IN ('b','c')")
    long = held(s, seconds=90)
    assert not hasattr(s, "legacy_drains") and not hasattr(s, "advance_legacy_drains")
    other = s.create_task(s.TaskIn(prompt="other"))[0]["id"]
    assert s.try_lease(s.require_worker("a"))["id"] == other       # behind, busy: still gets the next order
    for _ in range(3):                                              # hours pass, the reaper runs: nothing is stopped
        tick.t += 3600
        s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id IN (?,?)", s.now(90), long, other)
        s.reap_expired_leases()
    assert s.get_task(long)["status"] == "running"
    assert asyncio.run(s.renew(long, s.WorkerIn(worker_id="a")))["ok"]
    assert not s.db.one("SELECT 1 FROM events WHERE task_id=? AND payload LIKE '%WORKER_UPGRADE%'", long)


def test_busy_old_worker_is_told_of_the_new_version_only_when_idle(runtime, monkeypatch):
    """A 0.4.0 / 0.4.1 worker stops taking orders as soon as a reply carries a new version (its own drain). So while
    it has orders it hears nothing new; idle, it gets the target and upgrades at once. A worker that says
    idle_upgrade always gets it (it keeps taking orders and upgrades by itself once idle)."""
    s, _ = runtime
    monkeypatch.setattr(s, "SERVER_CODE", "b" * 40)
    monkeypatch.setattr(s, "package_info", lambda: {"build": "0.4.1+x", "sha256": "f" * 64})
    s.db.run("UPDATE workers SET version='0.4.0' WHERE id='a'")
    s.db.run("""UPDATE workers SET version='0.4.1', features='["idle_upgrade","prep"]' WHERE id='b'""")
    old, new = s.require_worker("a"), s.require_worker("b")
    assert s.upgrade_reply(old)["code"] == "b" * 40                     # idle: upgrade now
    held(s, "a", seconds=90)
    held(s, "b", seconds=90)
    assert s.upgrade_reply(old) == {"maintenance": False, "package": None, "code": None}
    assert s.upgrade_reply(new) == {"maintenance": False, "code": "b" * 40,
                                    "package": {"build": "0.4.1+x", "sha256": "f" * 64}}
    hb = asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a")))
    assert hb["code"] is None and hb["package"] is None and hb["maintenance"] is False


def test_only_explicit_maintenance_stops_dispatch_and_survives_a_server_restart(runtime, monkeypatch):
    s, _ = runtime
    s.db.run("DELETE FROM workers WHERE id IN ('b','c')")
    s.db.run("UPDATE workers SET version='0.4.0' WHERE id='a'")
    admin = {"role": "admin", "email": "ops@example.com"}
    first = s.create_task(s.TaskIn(prompt="one"))[0]["id"]
    out = asyncio.run(s.maintenance_put("a", s.MaintenanceIn(on=True), admin))
    assert out["maintenance"] and out["by"] == "ops@example.com"
    assert s.try_lease(s.require_worker("a")) is None
    assert s.upgrade_reply(s.require_worker("a"))["maintenance"] is True
    v = s.worker_view(s.require_worker("a"))
    assert v["maintenance"] is True
    # a server restart: a fresh connection to the same database, no process memory (the flag is in the row)
    path = s.db.one("PRAGMA database_list")["file"]
    s.db.conn.close()
    monkeypatch.setattr(s, "db", s.DB(path))
    assert s.try_lease(s.require_worker("a")) is None
    asyncio.run(s.maintenance_put("a", s.MaintenanceIn(on=False), admin))
    assert s.try_lease(s.require_worker("a"))["id"] == first
    assert asyncio.run(s.maintenance_get("a"))["maintenance"] is False


def test_admin_view_says_pending_upgrade(runtime, monkeypatch):
    s, _ = runtime
    monkeypatch.setattr(s, "SERVER_CODE", "b" * 40)
    s.note_worker_code("a", "a" * 40, None, True)
    s.note_worker_code("b", None, None, True)        # a package-installed worker says so itself
    s.note_worker_code("c", None, None, None)        # an older worker says nothing
    va, vb, vc = (s.worker_view(s.require_worker(w)) for w in "abc")
    assert va["upgrade_pending"] and va["code_behind"] and vb["upgrade_pending"] and not vc["upgrade_pending"]
    s.note_worker_code("a", "a" * 40, "local changes", True)
    assert not s.worker_view(s.require_worker("a"))["upgrade_pending"]   # blocked shows as blocked instead


def test_repeated_agent_sigterm_stops_being_free_and_fails(runtime):
    """An agent that ends with SIGTERM on every machine must not stay queued forever."""
    s, _ = runtime
    tid = held(s, seconds=90, attempts=1)
    statuses = []
    for _ in range(4):
        t = s.get_task(tid)
        if t["status"] != "queued" and t["status"] != "running":
            break
        s.db.run("UPDATE tasks SET worker_id='a', status='running', leased_at=?, lease_expires_at=? WHERE id=?",
                 s.now(-100), s.now(90), tid)
        t = s.get_task(tid)
        body = s.CompleteIn(worker_id="a", status="failed", error_code="AGENT_FAILED", result={"exit_code": 143},
                            leased_at=t["leased_at"], attempt=t["attempt"])
        statuses.append(asyncio.run(s.complete(tid, body))["status"])
    assert statuses == ["queued", "queued", "failed"]
    t = s.get_task(tid)
    assert t["error_code"] == "AGENT_SIGTERM" and t["attempt"] == 1
