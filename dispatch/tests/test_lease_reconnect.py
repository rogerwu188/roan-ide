"""Disconnects on a virtual clock and stranded checkouts on a local-only Git remote."""
import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "bootstrap.db"))
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(str(tmp_path / "test.db")))
    monkeypatch.setattr(s, "package_info", lambda: {})
    monkeypatch.setattr(s, "LEASE_SECONDS", 90)
    clock = SimpleNamespace(t=0)
    start = s.datetime.now(s.timezone.utc)
    monkeypatch.setattr(s, "now", lambda offset=0: (start + s.timedelta(seconds=clock.t + offset)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"))
    for wid, host in (("a", "air"), ("b", "air"), ("c", "other")):
        s.db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                    VALUES(?,?,?,'["codex"]','["prep"]','online',8,?)""", wid, wid, host, s.now())
    yield s, clock
    s.db.conn.close()


def lease(s, pinned=False):
    tid = s.create_task(s.TaskIn(prompt="job", max_attempts=1, pin_worker="a" if pinned else None))[0]["id"]
    job = s.try_lease(s.require_worker("a"))
    assert job["id"] == tid
    owner = dict(worker_id="a", attempt=job["attempt"], leased_at=job["leased_at"])
    asyncio.run(s.post_events(tid, s.EventsIn(**owner, events=[dict(kind="started", payload={})])))
    return tid, owner


def test_heartbeat_and_renew_failure(runtime):
    s, clock = runtime
    tid, owner = lease(s)
    # Another worker on the same host keeps heartbeating: it says nothing about this order's own lease.
    for clock.t in range(100, 600, 100):
        asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="b")))
        s.reap_expired_leases()
        assert s.get_task(tid)["status"] == "running"
    clock.t = 601
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="b")))
    s.reap_expired_leases()
    assert s.get_task(tid)["status"] != "running"
    assert not s.lease_paused("air")
    # The owner's own renewal (even through its heartbeat) still moves this order's lease.
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a")))
    tid2, owner2 = lease(s)
    clock.t += 30
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a", retrying={tid2: owner2})))
    assert s.get_task(tid2)["lease_expires_at"] == s.now(90)
    assert s.machine_view("air")["last_renew_at"] == s.now()


def test_reconnect_same_attempt(runtime):
    s, clock = runtime
    tid, owner = lease(s, pinned=True)
    for clock.t in (91, 180):
        s.reap_expired_leases()
    assert asyncio.run(s.renew(tid, s.WorkerIn(**owner)))["ok"]
    t = s.get_task(tid)
    assert (t["status"], t["attempt"], t["leased_at"]) == ("running", 0, owner["leased_at"])
    assert len(s.db.all("SELECT id FROM events WHERE task_id=? AND kind='leased'", tid)) == 1
    assert asyncio.run(s.complete(tid, s.CompleteIn(**owner, status="succeeded")))["ok"]


def test_pin_waits_without_spending_attempt(runtime):
    s, clock = runtime
    tid, owner = lease(s, pinned=True)
    clock.t = 599
    s.reap_expired_leases()
    assert s.get_task(tid)["status"] == "running"
    clock.t = 601
    s.reap_expired_leases()
    assert not s.try_lease(s.require_worker("c"))
    t = s.get_task(tid)
    assert (t["status"], t["attempt"], t["pin_worker"]) == ("queued", 0, "a")
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a")))
    job = s.try_lease(s.require_worker("a"))
    assert job["id"] == tid and job["attempt"] == 0
    assert asyncio.run(s.renew(tid, s.WorkerIn(**owner))).status_code == 409
    assert asyncio.run(s.complete(tid, s.CompleteIn(**owner, status="failed"))).status_code == 409
    assert asyncio.run(s.post_events(tid, s.EventsIn(**owner, events=[]))).status_code == 409
    with pytest.raises(s.HTTPException) as err:
        s.worker_owned(tid, s.WorkerIn(**owner))
    assert err.value.status_code == 409
    assert s.get_task(tid)["status"] == "leased"


@pytest.mark.parametrize("minutes", [15, 21])
def test_laptop_grace(runtime, minutes, monkeypatch):
    s, clock = runtime
    s.note_machine("air", dict(os="macos", model="MacBookAir10,1"))
    client = TestClient(s.app)
    path = "/v1/settings/leases"
    monkeypatch.setitem(s.app.dependency_overrides, s.admin_auth, lambda: {})
    assert client.get(path).json()["laptop_grace_minutes"] == 15
    assert client.put(path, json={"laptop_grace_minutes": 9}).status_code == 422
    if minutes != 15:
        assert client.put(path, json={"laptop_grace_minutes": minutes}).is_success
    tid, _ = lease(s)
    for clock.t in (601, minutes * 60 - 1):
        s.reap_expired_leases()
        s.reap_stuck()
        assert s.get_task(tid)["status"] == "running"
    clock.t += 2
    s.reap_expired_leases()
    assert s.get_task(tid)["error_code"] == "LEASE_EXPIRED"


@pytest.mark.parametrize("committed,local", [(True, False), (False, False), (True, True)])
def test_stranded_checkout(tmp_path, monkeypatch, committed, local):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-only")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    from worker import main as w

    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), "-c", "user.name=test",
                                        "-c", "user.email=test@localhost", *args], text=True).strip()

    tid = f"t_{1:016x}"
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "commit", "--allow-empty", "-qm", "base")
    if local:
        src = tmp_path / "source"
        git(tmp_path, "clone", "-q", origin.as_uri(), str(src))
        old = tmp_path / tid
        git(src, "worktree", "add", "-q", "-b", "ar/" + tid, str(old), "main")
        repo = str(src)
    else:
        old = tmp_path / tid / "repo"
        repo = origin.as_uri()
        mirror, url = w.prep.ensure_mirror(tmp_path, repo)
        w.prep.checkout(mirror, url, old, "main", "ar/" + tid)
    if committed:
        git(old, "commit", "--allow-empty", "-qm", "save")
    (old / "notes").write_text("keep")
    sha = git(old, "rev-parse", "HEAD")
    seen = []

    class Adapter:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, resume=None):
            seen.append(Path(cwd))

        async def result(self):
            return {"ok": True}

    async def post(path, body):
        return httpx.Response(200)

    monkeypatch.setattr(w, "available", lambda _: ["codex"])
    monkeypatch.setattr(w, "resolve_programs", dict)
    monkeypatch.setattr(w.httpx, "AsyncClient", lambda **kw: None)
    monkeypatch.setitem(w.ADAPTERS, "codex", Adapter)
    monkeypatch.setattr(w.deps, "ensure", lambda *args: None)
    worker = w.Worker()
    worker.post = post
    asyncio.run(worker.run_task(dict(id=tid, adapter="codex", prompt="job", attempt=1,
                                     repo=repo, base_ref="main")))
    assert seen == [tmp_path / (tid + "-retry-1")]
    assert (old / "notes").read_text() == "keep"
    assert git(origin, "branch", "--format=%(objectname)", "--list", f"ar/{tid}-rescue") == (sha if committed else "")


def test_online_worker_that_lost_the_task_is_reaped(runtime):
    # The owner keeps heartbeating but neither renews nor reports the task as retrying
    # (it crashed or restarted): its heartbeats must not extend the lease forever.
    # Only this order's own grace (10 minutes) counts.
    s, clock = runtime
    tid, owner = lease(s)
    clock.t = 599
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a")))
    s.reap_expired_leases()
    assert s.get_task(tid)["status"] == "running"
    clock.t = 601
    asyncio.run(s.heartbeat(s.HeartbeatIn(worker_id="a")))
    s.reap_expired_leases()
    t = s.get_task(tid)
    assert t["status"] != "running" and "LEASE_EXPIRED" in (t["stops"] or "")


def test_paused_machine_still_runs_work_pinned_to_it(runtime):
    s, clock = runtime
    s.db.run("INSERT OR REPLACE INTO machine_leases(host, paused_at) VALUES('air', ?)", s.now())
    free = s.create_task(s.TaskIn(prompt="pool job"))[0]["id"]
    pinned = s.create_task(s.TaskIn(prompt="only here", pin_worker="a"))[0]["id"]
    job = s.try_lease(s.require_worker("a"))
    assert job and job["id"] == pinned
    assert s.try_lease(s.require_worker("a")) is None          # pool work stays off the paused machine
    assert s.try_lease(s.require_worker("c"))["id"] == free    # and goes to a healthy one
