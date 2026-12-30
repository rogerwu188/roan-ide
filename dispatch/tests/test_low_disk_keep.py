"""Low-disk keep tier for finished task directories, 立即清理 on that tier, and task checkouts that borrow the
machine's git mirror. Disposable local repositories and SQLite only: no network, push or real credentials."""
import asyncio
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from lease_rows import leased
from server import app as server

ADMIN = {"Authorization": "Bearer test-admin-keep"}
SHA = "a" * 40
BASE = "b" * 40


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-admin-keep")
    db = server.DB(str(tmp_path / "keep.db"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "package_info", lambda: {})
    db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
              VALUES('w','worker','local','["codex"]','["prep"]','online',8,?)""", server.now())
    db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    db.run("INSERT INTO disk_policy(host,gib) VALUES('local',10)")
    yield db
    db.conn.close()


TASKS = {
    # name: (hours since finished, repo, result)
    "pushed": (2, "o/r", {"push": {"pushed": True, "commit_sha": SHA}, "base_commit": BASE, "commit_sha": SHA}),
    "clean": (2, "o/r", {"base_commit": BASE, "commit_sha": BASE}),
    "nothing": (2, "o/r", {"push": {"pushed": False, "reason": "no new commits"}, "base_commit": BASE,
                           "commit_sha": BASE}),
    "plain": (2, None, {}),
    "unpushed": (2, "o/r", {"push": {"pushed": False, "error": "PUSH_FAILED"}, "base_commit": BASE,
                            "commit_sha": SHA}),
    "committed": (2, "o/r", {"base_commit": BASE, "commit_sha": SHA}),
    "fresh": (0.5, "o/r", {"push": {"pushed": True, "commit_sha": SHA}, "base_commit": BASE}),
    "old_unpushed": (13, "o/r", {"push": {"pushed": False, "error": "PUSH_FAILED"}, "base_commit": BASE,
                                 "commit_sha": SHA}),
}
IDS = {name: f"t_{i:016x}" for i, name in enumerate(TASKS)}


def seed(db):
    for name, (hours, repo, result) in TASKS.items():
        db.run("""INSERT INTO tasks(id,worker_id,kind,status,finished_at,repo,result)
                  VALUES(?,'w','run','succeeded',?,?,?)""", IDS[name], server.now(-int(hours * 3600)), repo,
               json.dumps(result))
        leased(db, IDS[name])


def ask(cleanup_id=None):
    out = asyncio.run(server.cleanup_candidates(server.CleanupIn(
        worker_id="w", ids=list(IDS.values()), cleanup_id=cleanup_id)))
    names = {v: k for k, v in IDS.items()}
    return {names[t] for t in out["eligible"]}, {names[t]: sha for t, sha in out["confirmed"].items()}


def free(db, mb):
    db.run("INSERT INTO machine_info(host, disk_free_mb) VALUES('local',?) "
           "ON CONFLICT(host) DO UPDATE SET disk_free_mb=excluded.disk_free_mb", mb)


def test_normal_keeps_12_hours(runtime):
    seed(runtime)
    free(runtime, 100 * 1024)
    eligible, confirmed = ask()
    # Only the one finished more than 12 hours ago; the worker still checks its HEAD against the receipt.
    assert eligible == {"old_unpushed"} and confirmed == {"old_unpushed": BASE}


@pytest.mark.parametrize("how", ["low_flag", "under_margin"])
def test_low_disk_one_hour_for_pushed_or_clean(runtime, how):
    seed(runtime)
    if how == "low_flag":
        free(runtime, 100 * 1024)
        runtime.run("UPDATE disk_policy SET low=1 WHERE host='local'")
    else:
        free(runtime, 14 * 1024)   # above the 10 GiB red line, under 1.5x of it
    eligible, confirmed = ask()
    # an earlier change#: a finished task's results are its branch and receipt: past the short keep it goes, pushed or not
    assert eligible == {"pushed", "clean", "nothing", "plain", "unpushed", "committed", "old_unpushed"}
    assert confirmed["pushed"] == SHA and confirmed["clean"] == BASE and "plain" not in confirmed
    assert "fresh" not in eligible   # under an hour nothing goes


def test_margin_boundary(runtime):
    seed(runtime)
    free(runtime, 15 * 1024)   # exactly 1.5x: normal
    assert ask()[0] == {"old_unpushed"}


def test_setting(runtime):
    seed(runtime)
    runtime.run("UPDATE disk_policy SET low=1 WHERE host='local'")
    c = TestClient(server.app)
    assert c.get("/v1/settings/disk", headers=ADMIN).json()["low_keep_hours"] == 1
    for bad in (0, 13, 1.5, "2"):
        assert c.put("/v1/settings/disk", headers=ADMIN, json={"low_keep_hours": bad}).status_code == 422
    assert c.put("/v1/settings/disk", json={"low_keep_hours": 3}).status_code == 401
    r = c.put("/v1/settings/disk", headers=ADMIN, json={"low_keep_hours": 3})
    assert r.status_code == 200 and r.json() == {"keep_hours": 6, "low_keep_hours": 3}
    assert c.get("/v1/settings/disk", headers=ADMIN).json()["low_keep_hours"] == 3
    assert ask()[0] == {"old_unpushed"}   # 2 hours ago is inside a 3-hour keep
    runtime.run("UPDATE tasks SET finished_at=? WHERE id=?", server.now(-4 * 3600), IDS["pushed"])
    assert ask()[0] == {"old_unpushed", "pushed"}


def test_cleanup_now_uses_low_tier(runtime):
    seed(runtime)
    free(runtime, 100 * 1024)
    request = server.op_cleanup_machine("local", {"role": "admin", "email": "admin@example.invalid"})["request_id"]
    assert ask()[0] == {"old_unpushed"}                       # the timer's own sweep: 12 hours
    assert ask("someone-else")[0] == {"old_unpushed"}         # an id the server never issued: 12 hours
    runtime.run("INSERT INTO workers(id,name,host,adapters,status) VALUES('w2','w2','other','[]','online')")
    runtime.run("INSERT INTO disk_cleanup_requests VALUES('other-host','other','[]')")
    assert ask("other-host")[0] == {"old_unpushed"}           # another machine's request
    eligible, _ = ask(request)
    assert eligible == {"pushed", "clean", "nothing", "plain", "unpushed", "committed", "old_unpushed"}
    # once reported back the request is gone and the sweep is back to normal
    asyncio.run(server.heartbeat(server.HeartbeatIn(worker_id="w", machine={"disk_free_mb": 100 * 1024}, cleanup=dict(
        at=1_800_000_000, request_id=request, removed=1, freed_bytes=1, free_bytes=100 * 2**30))))
    assert ask(request)[0] == {"old_unpushed"}


# ------------------------------------------------------------------ worker: sends the request id, checks HEAD

@pytest.fixture
def worker(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("AGENT_RUNTIME_"):
            monkeypatch.delenv(key)
    root = tmp_path / "work"
    root.mkdir()
    for key, value in {"HOME": tmp_path, "AGENT_RUNTIME_DB": tmp_path / "w.db", "AGENT_RUNTIME_WORK_ROOT": root,
                       "AGENT_RUNTIME_ENV_FILE": tmp_path / "none", "AGENT_RUNTIME_WORKER_TOKEN": "test-only",
                       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(key, str(value))
    from common import config
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "none")
    from worker.main import Worker
    monkeypatch.setattr(server, "db", server.DB(str(tmp_path / "w.db")))
    server.db.run("INSERT INTO workers(id,name,host,adapters,status) VALUES('w','worker','test','[]','online')")
    server.db.run("INSERT INTO meta(key,value) VALUES(?,?)", server.SHARED_GRACE_KEY, server.now())
    w = Worker()
    asyncio.run(w.http.aclose())
    w.worker_id = "w"
    w.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), headers=w.headers)
    yield w
    asyncio.run(w.http.aclose())
    server.db.conn.close()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=test", "-c",
                                    "user.email=test@example.invalid", *args], text=True).strip()


def test_worker_cleanup_now(worker):
    """立即清理 on a machine with plenty of disk: the pushed task goes; unpushed commits are kept until they can be rescued."""
    db = server.db
    dirs = {}
    for name, extra in (("pushed", False), ("unpushed", True)):
        tid = IDS[name]
        repo = worker.work_root / tid / "repo"
        repo.mkdir(parents=True)
        git(repo, "init", "-q")
        git(repo, "commit", "-qm", "base", "--allow-empty")
        base = git(repo, "rev-parse", "HEAD")
        if extra:
            git(repo, "commit", "-qm", "local", "--allow-empty")
        head = git(repo, "rev-parse", "HEAD")
        push = {"pushed": True, "commit_sha": head} if not extra else {"pushed": False, "error": "PUSH_FAILED"}
        db.run("""INSERT INTO tasks(id,worker_id,kind,status,finished_at,repo,result)
                  VALUES(?,'w','run','succeeded',?,'o/r',?)""", tid, server.now(-2 * 3600),
               json.dumps({"push": push, "base_commit": base, "commit_sha": head}))
        leased(db, tid, host="test")
        dirs[name] = worker.work_root / tid
    assert not asyncio.run(worker.cleanup_tasks())        # the timer's own sweep: 12 hours
    db.run("INSERT INTO disk_cleanup_requests VALUES('req','test','[]')")
    worker.cleanup_running = "req"
    # the server lets both go (an earlier change#); the worker still keeps a HEAD past the receipt that it cannot push
    # anywhere (here: no reachable remote) -- in production it pushes it to a rescue branch first, then deletes
    assert asyncio.run(worker.cleanup_tasks()) == [IDS["pushed"]]
    assert not dirs["pushed"].exists() and dirs["unpushed"].exists()


def test_worker_loop_passes_request_id(worker, monkeypatch):
    seen = []

    async def sweep():
        seen.append(worker.cleanup_running)
        worker.last_cleanup_at = asyncio.get_event_loop().time()
        raise asyncio.CancelledError

    monkeypatch.setattr(worker, "cleanup_once", sweep)
    worker.cleanup_id = "req-1"
    worker.cleanup_requested.set()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(worker.cleanup_loop())
    assert seen == ["req-1"] and worker.cleanup_running is None and worker.cleanup_id is None


# ------------------------------------------------------------------ checkout borrows the machine's mirror

def test_checkout_uses_mirror(tmp_path, monkeypatch):
    from worker import prep
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    (src / "big.bin").write_bytes(os.urandom(256 * 1024))
    git(src, "add", "big.bin")
    git(src, "commit", "-qm", "base")
    origin = tmp_path / "origin.git"
    subprocess.check_call(["git", "clone", "-q", "--bare", str(src), str(origin)])
    work = tmp_path / "work"
    work.mkdir()
    mirror, url = prep.ensure_mirror(work, "file://" + str(origin))
    assert mirror.parent == work / prep.MIRRORS
    dests = []
    for i in range(2):
        dest = work / f"t_{i:016x}" / "repo"
        info = prep.checkout(mirror, url, dest, "main", f"ar/t_{i}")
        assert info["commit"] == git(src, "rev-parse", "HEAD")
        dests.append(dest)
    for dest in dests:
        alternates = (dest / ".git/objects/info/alternates").read_text().split()
        assert alternates == [str((mirror / "objects").resolve())]
        # nothing of the history is copied into the task directory: every object comes from the mirror
        stats = dict(line.split(": ") for line in git(dest, "count-objects", "-v").splitlines())
        assert stats["count"] == "0" and stats["in-pack"] == "0" and stats["packs"] == "0"
        own = sum(f.stat().st_size for f in (dest / ".git/objects").rglob("*") if f.is_file())
        assert own < 4096
        assert (dest / "big.bin").stat().st_size == 256 * 1024
        assert git(dest, "status", "--porcelain") == ""
