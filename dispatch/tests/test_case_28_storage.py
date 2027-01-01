"""an earlier change. No live ports, workspaces, caches, or storage credentials."""
import asyncio
import json
import sqlite3
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from common.sessions import session_dir_name
from server import storage
from worker import storage as scanner


class Database:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(storage.SCHEMA + f"""
            CREATE TABLE projects(name TEXT);
            CREATE TABLE attachments(task_id TEXT, size INT, status TEXT);
            CREATE TABLE tasks(id TEXT, project TEXT, session_key TEXT);
            INSERT INTO projects VALUES('red'),('blue');
            INSERT INTO tasks VALUES('t_{1:016x}','red','key');
            INSERT INTO attachments VALUES('t_{1:016x}',12,'ready'),
                ('t_{1:016x}',42,'deleted'),('t_{1:016x}',99,'uploading');
        """)

    def run(self, sql, *args):
        return self.conn.execute(sql, args)

    def all(self, sql, *args):
        return [dict(r) for r in self.run(sql, *args)]

    def one(self, sql, *args):
        return next(iter(self.all(sql, *args)), None)


def put(p, n):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * n)


def test_worker_uv_cache_is_shared_without_following_links(tmp_path, monkeypatch):
    root = tmp_path / "work"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AGENT_RUNTIME_STORAGE_SHARED", raising=False)
    monkeypatch.setenv("AGENT_RUNTIME_STORAGE_MODE", "apparent")
    put(root / ".cache/uv/wheel", 72)
    put(root / ".cache/other", 20)
    assert asyncio.run(scanner.measure(root))["shared"] == 72
    (root / ".cache").rename(tmp_path / "outside")
    (root / ".cache").symlink_to(tmp_path / "outside")
    assert asyncio.run(scanner.measure(root))["shared"] == 0


def test_directories_and_scope(tmp_path):
    root = tmp_path
    put(root / "projects/red/session/attachments/input", 13)
    put(root / f"projects/red/t_{2:016x}/repo/data", 14)
    put(root / "projects/blue/private/file", 100)
    put(root / f"t_{1:016x}/output", 15)
    put(root / session_dir_name("key") / "data", 16)
    put(root / ".mirrors/m", 7)
    put(root / ".envs/e", 8)
    (root / "projects/red/link").symlink_to(root / "projects/blue", target_is_directory=True)
    report = scanner.scan(root, [root / ".mirrors", root / ".envs"], True)
    assert report["shared"] == 15
    assert report["projects"]["red"]["bytes"] == 27
    assert scanner.scan(root, [])["projects"]["red"]["bytes"] >= 0
    db = Database()
    storage.record(db, "pc", report, "2026-01-01")
    storage.record(db, "pc", None, "2026-01-02")
    storage.record(db, "pc", {"status": "timeout"}, "2026-01-03")
    view = storage.summary(db, "2026-01-03", ["red"], lambda host: {"title":host})
    row, = view["projects"]
    assert "private" not in json.dumps(view) and "blue" not in json.dumps(view)
    assert row["bytes"] == 70 and row["attachments"] == 12
    assert [d["bytes"] for d in row["top"]] == [16, 15, 14, 13]
    assert row["machines"][0]["status"] == "timeout"
    assert row["machines"][0]["at"] == "2026-01-01"
    assert storage.current(db)[""]["bytes"] == 15
    db.run("INSERT INTO attachments VALUES('draft',5,'ready')")
    assert storage.current(db)[""]["bytes"] == 20
    assert storage.current(db, []) == {}


def test_snapshots():
    db = Database()
    start = date(2026, 1, 1)
    for n in range(33):
        day = (start + timedelta(days=n)).isoformat()
        storage.snapshot(db, day)
        db.run("UPDATE attachments SET size=? WHERE status='ready'", n * 3)
        storage.snapshot(db, day)
    assert db.one("SELECT MIN(day) first FROM storage_daily")["first"] == "2026-01-03"
    r, = storage.summary(db, day, ["red"], None)["projects"]
    assert [r[k] for k in ("delta_1d", "delta_7d", "delta_30d", "per_day")] == [3, 21, 90, 3]
    db.run("UPDATE attachments SET status='deleted'")
    assert storage.summary(db, day, ["red"], None)["projects"][0]["delta_1d"] == -93


def test_config_and_top(tmp_path, monkeypatch):
    root = tmp_path / "nas"
    for n in range(12):
        put(root / f"projects/red/s{n}/input", n)
    put(tmp_path / "external/cache", 33)
    monkeypatch.setenv("AGENT_RUNTIME_STORAGE_ROOT", str(root))
    monkeypatch.setenv("AGENT_RUNTIME_STORAGE_SHARED", str(tmp_path / "external"))
    monkeypatch.setenv("AGENT_RUNTIME_STORAGE_MODE", "apparent")
    worker = SimpleNamespace(work_root=tmp_path, storage_report=None)

    async def exercise():
        task = asyncio.create_task(scanner.loop(worker))
        while not worker.storage_report or worker.storage_report["status"] == "scanning":
            await asyncio.sleep(.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(exercise(), 5))
    assert worker.storage_report["shared"] == 33
    group = worker.storage_report["projects"]["red"]
    assert group["bytes"] == 66
    assert [d["bytes"] for d in group["top"]] == list(range(11, 1, -1))


def test_timeout_does_not_block_lease(tmp_path, monkeypatch):
    sleeper = tmp_path / "slow.py"
    sleeper.write_text("import time; time.sleep(10)")
    monkeypatch.setattr(scanner, "__file__", str(sleeper))

    async def exercise():
        scan = asyncio.create_task(scanner.measure(tmp_path, .2))
        await asyncio.sleep(.03)  # lease loop gets to run before the deadline
        assert not scan.done()
        assert await scan == {"status": "timeout"}

    asyncio.run(asyncio.wait_for(exercise(), 2))


def test_heartbeat_and_owner_api(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "test.db"))
    from server import app
    db = app.DB(str(tmp_path / "test.db"))
    monkeypatch.setattr(app, "db", db)
    db.run("INSERT INTO workers(id,name,host,adapters,status) VALUES('w','worker','pc','[]','online')")
    monkeypatch.setitem(app.app.dependency_overrides, app.worker_auth, lambda: None)
    monkeypatch.setitem(app.app.dependency_overrides, app.api_auth,
                        lambda: {"role": app.OWNER, "projects": ["red"], "via": "session"})
    c = TestClient(app.app)
    try:
        report = dict(status="ok", shared=100, projects={p:dict(bytes=7, top=[]) for p in ("red","blue")})
        for body in ({}, {"storage": report}, {}):
            assert c.post("/w/heartbeat", json={"worker_id":"w", **body}).status_code == 200
        row, = c.get("/v1/storage").json()["projects"]
        assert row["project"] == "red" and row["bytes"] == 7
        assert "disk_free_mb" not in json.dumps(row)
    finally:
        c.close()
        db.conn.close()


def test_worker_leases_while_scanning(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    import httpx
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_REPOS", "")
    from common import config
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "none")
    from worker import main
    monkeypatch.setattr(main, "reap_leftovers", AsyncMock())
    monkeypatch.setattr(main, "PROBE_SECONDS", 0)
    monkeypatch.setenv("AGENT_RUNTIME_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_STORAGE_TIMEOUT", "1")

    async def exercise():
        started = asyncio.Event()
        leased = asyncio.Event()
        stop = asyncio.Event()

        async def slow(root, timeout, *, state_dir, busy):
            assert root == tmp_path and timeout == 1 and busy == ("active-session",)
            started.set()
            await stop.wait()
            return {"status": "timeout"}

        async def post(path, body):
            assert path == "/w/lease"
            await started.wait()
            assert worker.storage_report == {"status": "scanning"}
            leased.set()
            await asyncio.Future()

        monkeypatch.setattr(scanner, "measure", slow)
        worker = SimpleNamespace(work_root=tmp_path, worker_id="w", procs=None, register=AsyncMock(),
                                 busy_dirs={"active-session"},
                                 heartbeat_loop=AsyncMock(), cleanup_loop=AsyncMock(), running={},
                                 upgrade_to=None, git_to=None, max_concurrency=1, post=post, lease_held=lambda: False,
                                 runtime_report=lambda: {})   # what a heartbeat says about mode and work root
        task = asyncio.create_task(main.Worker.serve(worker))
        try:
            await asyncio.wait_for(leased.wait(), 30)
            stop.set()
            await asyncio.sleep(0)
            worker.machine_report = AsyncMock(return_value={})
            worker.cleanup_report = None
            worker.check_disk = lambda *_: None
            worker.post = AsyncMock(return_value=httpx.Response(200))
            await main.Worker.send_heartbeat(worker, {})
            assert worker.post.call_args.args == ("/w/heartbeat", {
                "worker_id": "w", "storage": {"status": "timeout"}, "features": main.worker_features(),
                "loop_stall_max_s": 0.0, "cloud_progress": {"bps": 0, "pending": 0},
                "lease_state": {"limit": 1, "running": 0, "waiting": True, "phase": "waiting"}})
            assert worker.storage_report is None
        finally:
            for t in [task, *worker.background]:
                t.cancel()
            await asyncio.gather(task, *worker.background, return_exceptions=True)

    asyncio.run(exercise())


def test_cross_machine_top_ten_and_retries():
    db = Database()
    for host, start in (("a", 1), ("b", 2), ("b", 2)):
        items = [dict(name=f"s{i}", modified=i, bytes=i) for i in range(start, start+20, 2)]
        group = dict(bytes=sum(d["bytes"] for d in items), top=items[::-1])
        storage.record(db, host, dict(status="ok", projects={"red":group}, shared=8), "2026-01-01")
    row, = storage.summary(db, "2026-01-01", ["red"], lambda h: {"title": h})["projects"]
    assert row["bytes"] == 222 and len(row["machines"]) == 2
    assert [d["bytes"] for d in row["top"]] == list(range(20, 10, -1))
    assert row["top"][0] == dict(machine="b", name="s20", modified=20, bytes=20)
    assert row["delta_1d"] is None and row["per_day"] is None
