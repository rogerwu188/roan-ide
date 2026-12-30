"""no listening socket, real credentials, real caches or remote repositories."""
import asyncio
import os
import runpy
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("AGENT_RUNTIME_"):
            monkeypatch.delenv(key)
    root = tmp_path / "work"
    root.mkdir()
    for key, value in {
        "HOME": tmp_path, "AGENT_RUNTIME_DB": tmp_path / "test.db",
        "AGENT_RUNTIME_WORK_ROOT": root, "AGENT_RUNTIME_ENV_FILE": tmp_path / "none",
        "AGENT_RUNTIME_WORKER_TOKEN": "test-only", "GIT_CONFIG_GLOBAL": os.devnull,
        "AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS": "0",  # keep conftest's isolation from real host pressure
        "GIT_CONFIG_NOSYSTEM": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    from common import config
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "none")
    from server import app
    # Only the synthetic busy set holds these directories. Avoid host-wide lsof on macOS.
    from worker import clean_policy, pace
    monkeypatch.setattr(clean_policy, "opened", lambda p, **kw: not p.is_relative_to(tmp_path))
    monkeypatch.setattr(pace, "quiet", list)
    # Keep this sweep on the temporary volume, above the disk-pressure threshold.
    from worker import homecache
    monkeypatch.setattr(homecache.shutil, "disk_usage", lambda _: SimpleNamespace(
        free=80 << 30, used=20 << 30, total=100 << 30))
    monkeypatch.setattr(homecache, "measure", lambda *args: [])
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")
    from worker.main import Worker
    monkeypatch.setattr(app, "db", app.DB(str(tmp_path / "test.db")))
    app.db.run("INSERT INTO workers(id,name,host,adapters,status,max_concurrency) VALUES('w','worker','test','[]','online',1)")
    app.db.run("INSERT INTO meta(key,value) VALUES(?,?)", app.SHARED_GRACE_KEY, app.now())
    w = Worker()
    asyncio.run(w.http.aclose())
    w.worker_id = "w"
    w.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app), headers=w.headers)
    yield w, app
    asyncio.run(w.http.aclose())
    app.db.conn.close()


def test_terminal_and_busy(runtime, tmp_path):
    w, app = runtime
    dirs = []
    for i, status in enumerate(("succeeded", "failed", "cancelled", "running", "failed", "succeeded", "failed")):
        tid = f"t_{i:016x}"
        project = "demo" if i == 1 else None
        app.db.run("INSERT INTO tasks(id,worker_id,kind,status,finished_at,project) VALUES(?,'w','run',?,?,?)",
                   tid, status, app.now(-3600 if i == 4 else -50000), project)
        d = (w.work_root / "projects/demo" if project else w.work_root) / tid
        if i == 6:
            d.symlink_to(tmp_path)
        else:
            d.mkdir(parents=True)
            os.utime(d, (1, 1))
        dirs.append(d)
    w.busy_dirs.add(dirs[5].name)
    preview = asyncio.run(w.cleanup_once(dry_run=True))
    assert set(preview.planned) == set(dirs[:3]) and all(p.exists() for p in dirs), (preview.reasons, preview.notes)
    assert len(asyncio.run(w.cleanup_tasks())) == 3
    assert [p.exists() for p in dirs] == [False] * 3 + [True] * 4


def test_worktree(runtime, tmp_path, monkeypatch):
    from worker.cleanup import remove_dir
    w, _ = runtime
    repo = tmp_path / "source"
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args])
    repo.mkdir()
    git("init", "-q")
    git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base", "--allow-empty")
    path = w.work_root / "s_old"
    git("worktree", "add", "--detach", path)
    assert not remove_dir(w.work_root, path) and path.exists()
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_ROOTS", str(repo))
    git("worktree", "lock", path)
    assert not remove_dir(w.work_root, path) and path.exists()
    git("worktree", "unlock", path)
    assert remove_dir(w.work_root, path)
    assert b"s_old" not in git("worktree", "list")
    assert not remove_dir(w.work_root, repo) and repo.exists()


def test_local_and_caches(runtime, tmp_path, monkeypatch):
    from worker import cleanup, deps
    w, _ = runtime
    root = w.work_root
    old = (1, 1)
    for name in (".pull-old", "stale.tmp", "credentials.tmp", "fresh.tmp"):
        f = root / name
        f.touch()
        if name != "fresh.tmp":
            os.utime(f, old)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    (root / "link.tmp").symlink_to(outside / "keep")
    (root / "backups").mkdir()
    (root / "backups/db.tmp").touch()
    for i in range(deps.KEEP + 1):
        env = deps.env_dir(root, "org/repo", f"{i:012x}")
        env.mkdir(parents=True)
        (env / ".ready").touch()
        day_old = time.time() - deps.IN_USE_S - 60     # taken within a day: may be in use, never removed
        os.utime(env / ".ready", (day_old, day_old))
    assert cleanup.local_files(root, set()) == 3
    assert all((root / p).exists() for p in ("credentials.tmp", "fresh.tmp", "link.tmp", "backups/db.tmp"))
    (tmp_path / ".cache").symlink_to(outside)
    (outside / "pip").mkdir()
    npm = tmp_path / ".npm/_cacache"
    npm.mkdir(parents=True)
    free = 20
    monkeypatch.setattr(cleanup.shutil, "disk_usage", lambda _: SimpleNamespace(free=free * cleanup.GB))
    assert cleanup.caches(root, tmp_path) == 0 and npm.exists()
    free = 19
    assert cleanup.caches(root, tmp_path) == 0 and npm.exists()
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_ROOTS", str(npm.parent))
    assert cleanup.caches(root, tmp_path) == 1 and not npm.exists() and (outside / "pip").exists()


def test_pressure_and_compatibility(runtime, monkeypatch):
    from worker import homecache, deep_cleanup
    # Keep pressure constant on every test host, without probing or cleaning the real volume.
    monkeypatch.setattr(homecache.shutil, "disk_usage", lambda _: SimpleNamespace(
        free=1 << 30, used=99 << 30, total=100 << 30))
    monkeypatch.setattr(homecache, "tmp_bases", lambda: [])
    monkeypatch.setattr(homecache, "measure", lambda *args: [])
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")
    monkeypatch.setattr(deep_cleanup, "investigate", lambda *args: {
        "id": "b"*32, "measured": [], "needs_confirm": [], "unaccounted_bytes": 0})
    w, app = runtime
    async def exercise():
        # The child cleaner cannot see the mocked volume or the in-memory ASGI client.
        completed = asyncio.Event()
        cleanup_once = w.cleanup_once

        async def sweep():
            await cleanup_once()
            completed.set()

        monkeypatch.setattr(w, "cleanup_once", sweep)
        loop = asyncio.create_task(w.cleanup_loop())
        try:
            w.check_disk(5120)
            assert not w.cleanup_requested.is_set()
            w.check_disk(3072)
            assert w.cleanup_requested.is_set()
            await asyncio.wait_for(completed.wait(), 90)
            assert w.cleanup_report and w.cleanup_report["removed"] == 0
            w.check_disk(0)
            assert not w.cleanup_requested.is_set()
            w.cleanup_ended_at -= 290
            w.last_cleanup_at -= 290
            w.check_disk(0)
            assert not w.cleanup_requested.is_set()
            w.cleanup_ended_at -= 11
            w.last_cleanup_at -= 11
            w.check_disk(0)
            assert w.cleanup_requested.is_set()
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
        body = {"worker_id": "w", "cleanup": w.cleanup_report, "machine": {"disk_free_mb": 0}}
        for payload in (body, body, {"worker_id": "w"}):
            r = await w.post("/w/heartbeat", payload)
            assert r.status_code == 200, r.text
        assert app.machine_view("test")["cleanup"] == w.cleanup_report
        tickets = app.db.all("SELECT id FROM tasks WHERE target='Operations' AND status='queued'")
        assert len(tickets) == 1
        app.db.run("UPDATE machine_cleanup SET alerted_at=?", app.now(-21601))
        await w.post("/w/heartbeat", body)
        assert app.db.all("SELECT id FROM tasks WHERE target='Operations' AND status='queued'") == tickets
        assert app.op_workers()["server"]["disk_free_mb"] is not None
    asyncio.run(exercise())


def test_fetch_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    bench = runpy.run_path(str(Path(__file__).with_name("test_release_watch.py")))["Bench"]("fail")
    (bench.bin / "git").write_text("#!/bin/sh\necho failed >&2\nexit 1\n")
    (bench.bin / "git").chmod(0o755)
    for reason in ("fetch", "ENOSPC"):
        if reason == "ENOSPC":
            (bench.bin / "git").write_text("#!/bin/sh\necho ENOSPC >&2\nexit 1\n")
        for _ in range(2):
            assert bench.run()[0] != 0
        assert "Operations" in bench.notes()[-1] and reason in bench.notes()[-1]
    assert len(bench.notes()) == 2 and not bench.ssh_calls()


def test_old_server(runtime, monkeypatch):
    from pydantic import BaseModel
    w, _ = runtime
    class LegacyHeartbeat(BaseModel):
        worker_id: str
        machine: dict

    async def legacy(path, payload):
        if path in ("/w/tasks/cleanup", "/w/tasks/status"):   # neither route on an old server
            return httpx.Response(404)
        assert path == "/w/heartbeat" and payload["cleanup"] == w.cleanup_report
        assert "cleanup" not in LegacyHeartbeat(**payload).model_dump()
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(w, "post", legacy)
    w.cleanup_report = {"at": 1, "removed": 1, "free_bytes": 0, "freed_bytes": 0}
    d = w.work_root / f"t_{1:016x}"
    d.mkdir()
    os.utime(d, (1, 1))
    assert asyncio.run(w.send_heartbeat({})).status_code == 200
    assert not asyncio.run(w.cleanup_tasks()) and d.exists()


def test_timer(runtime, monkeypatch):
    w, _ = runtime
    waits = []
    async def timeout(coro, delay):
        coro.close()
        waits.append(delay)
        if len(waits) == 2:
            raise asyncio.CancelledError
        raise asyncio.TimeoutError

    async def sweep():
        w.last_cleanup_at = time.monotonic()

    monkeypatch.setattr(asyncio, "wait_for", timeout)
    monkeypatch.setattr(w, "cleanup_once", sweep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(w.cleanup_loop())
    assert waits[0] == 600 and waits[1] == pytest.approx(6 * 3600, abs=1)


def test_cleanup_reasons_heartbeat(runtime, tmp_path, monkeypatch):
    from worker import homecache, deep_cleanup
    # A low-volume test host must never cause a real /tmp sweep or a system scan.
    monkeypatch.setattr(homecache, "tmp_bases", lambda: [tmp_path / "tmp"])
    monkeypatch.setattr(deep_cleanup, "investigate", lambda *a: {"measured": [], "needs_confirm": []})
    w, app = runtime
    root = tmp_path / "extra"
    root.mkdir()
    (root / "tmp").mkdir()
    (root / ".tmp").mkdir()
    os.utime(root / "tmp", (1, 1))
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_ROOTS", str(root))
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PROTECT", str(root / ".tmp"))

    async def exercise():
        await w.cleanup_once()
        report = w.cleanup_report
        assert report["removed"] == 1 and report["reasons"] == {"protected": 1}
        report["reasons"].update({"dirty": True, "unknown": -1, "arbitrary": 3})
        response = await w.post("/w/heartbeat", {"worker_id": "w", "cleanup": report})
        response.raise_for_status()
        assert app.machine_view("test")["cleanup"]["reasons"] == {"protected": 1}

    asyncio.run(exercise())


def test_task_receipt(runtime):
    import json
    w, app = runtime
    tid = f"t_{2:016x}"
    repo = w.work_root / tid / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", repo], check=True)
    subprocess.run(["git", "-C", repo, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "local", "--allow-empty"], check=True)
    sha = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()
    push = {"pushed": False, "commit_sha": sha}
    app.db.run("INSERT INTO tasks(id,worker_id,kind,status,finished_at,result) VALUES(?,'w','run','failed',?,?)",
               tid, app.now(-50000), json.dumps({"push": push, "base_commit": "0" * 40}))
    assert not asyncio.run(w.cleanup_tasks()) and repo.exists()
    push["pushed"] = True
    app.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps({"push": push}), tid)
    assert asyncio.run(w.cleanup_tasks()) == [tid] and not repo.exists()


def test_home_caches_when_disk_is_very_low(runtime, tmp_path, monkeypatch):
    f"""2026-12-16: below 5 GB free, rebuildable package/build caches in the home folder go too ({0:d}# at 382 MB)."""
    from worker import cleanup
    w, _ = runtime
    root = w.work_root
    home = tmp_path / "home"
    npm, brew, derived = home / ".npm/_cacache", home / "Library/Caches/Homebrew", home / "Library/Developer/Xcode/DerivedData"
    for p in (npm, brew, derived):
        p.mkdir(parents=True)
        (p / "blob").write_bytes(b"x")
    other = home / "Library/Caches/com.apple.Safari"
    other.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "pip").mkdir(parents=True)
    (home / ".cache").symlink_to(outside)          # never followed
    monkeypatch.delenv("AGENT_RUNTIME_CLEAN_ROOTS", raising=False)
    monkeypatch.setattr(cleanup, "old_temp_files", lambda: 0)
    free = 6
    monkeypatch.setattr(cleanup.shutil, "disk_usage", lambda _: SimpleNamespace(free=free * cleanup.GB))
    assert cleanup.caches(root, home) == 0 and npm.exists()
    free = 4
    policy = cleanup.Policy(root)
    assert cleanup.caches(root, home, policy) == 3
    assert not npm.exists() and not brew.exists() and not derived.exists()
    assert other.exists() and (outside / "pip").exists() and policy.roots == []


@pytest.mark.plain_cleanup
def test_production_removal_takes_what_holds_no_code(tmp_path):
    """No repository in it: nothing to save, it goes (but for credential-like files). A repository Git cannot read may hold work: it stays."""
    from worker import cleanup
    assert not cleanup.STRICT
    root = tmp_path / "work"
    task = root / f"projects/default/t_{1:016x}"
    (task / "repo").mkdir(parents=True)
    broken = root / f"projects/default/t_{3:016x}"
    (broken / "repo/.git").mkdir(parents=True)
    (task / "repo/secret_guard.py").write_text("x")
    (task / "repo/key.pem").write_text("-----BEGIN PRIVATE KEY-----")
    ro = task / "ro"
    ro.mkdir()
    (ro / "f").write_text("x")
    ro.chmod(0o500)
    busy = root / f"projects/default/t_{4:016x}"
    busy.mkdir(parents=True)
    policy = cleanup.Policy(root, {busy.name})
    assert cleanup.remove_dir(root, task, policy, salvage=True)
    # 2026-12-23: a key nobody committed anywhere is left where it is, with whatever has such a name
    assert sorted(p.name for p in task.rglob("*") if p.is_file()) == ["key.pem", "secret_guard.py"]
    assert not cleanup.remove_dir(root, busy, policy, salvage=True) and busy.exists()
    assert not cleanup.remove_dir(root, broken, policy, salvage=True) and broken.exists()
    assert policy.reasons["salvage_failed"] == 1
    link = root / f"projects/default/t_{5:016x}"
    link.symlink_to(tmp_path)
    assert not cleanup.remove_dir(root, link, policy, salvage=True) and tmp_path.exists()


def test_old_temp_files(tmp_path):
    from worker import cleanup
    old, new = tmp_path / "ar-old", tmp_path / "ar-new"
    (old / "d").mkdir(parents=True)
    (old / "d/f").write_text("x")
    new.mkdir()
    stale = tmp_path / "stale.txt"
    stale.write_text("x")
    past = time.time() - 7 * 3600
    for p in (old / "d/f", old / "d", old, stale):
        os.utime(p, (past, past), follow_symlinks=False)
    with (old / "d/f").open():
        assert cleanup.old_temp_files(tmp_path) == 0
    assert cleanup.old_temp_files(tmp_path) == 1
    assert not old.exists() and stale.exists() and new.exists()
