"""an earlier change (2026-12-18): finished task directories by fixed rules on the server's facts (POST /w/tasks/status), and the
worker's own scratch directories in /tmp. Temporary directories and SQLite only: no network, push or credentials."""
import asyncio
import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from lease_rows import leased
from server import task_status
from worker import cleanup, homecache
from worker.clean_policy import Policy

H = 3600
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def stamp(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def tid(n: int) -> str:
    return f"t_{n:016x}"


# ------------------------------------------------------------------ server facts (no fastapi needed)

class FakeDB:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE workers(id TEXT PRIMARY KEY, host TEXT);
            CREATE TABLE worker_meta(worker_id TEXT PRIMARY KEY, host TEXT);
            CREATE TABLE tasks(id TEXT PRIMARY KEY, kind TEXT, status TEXT, worker_id TEXT, project TEXT,
                               finished_at TEXT, session_key TEXT, psession TEXT, result TEXT, repo TEXT,
                               continued_from TEXT, stops TEXT);
            CREATE TABLE events(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, payload TEXT);
            CREATE TABLE token_leases(event_id INTEGER PRIMARY KEY, host TEXT, account TEXT);
            CREATE TABLE attachments(id TEXT PRIMARY KEY, task_id TEXT, role TEXT, status TEXT);""")

    def all(self, sql, *args):
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, *args):
        rows = self.all(sql, *args)
        return rows[0] if rows else None

    def run(self, sql, *args):
        return self.conn.execute(sql, args)


@pytest.fixture
def facts_db():
    db = FakeDB()
    db.run("INSERT INTO workers VALUES('wa','hostA'), ('wb','hostB')")
    db.run("INSERT INTO worker_meta VALUES('wa','hostA'), ('wa-old','hostA'), ('wb','hostB')")

    def task(n, status="succeeded", worker="wa", hours=30, kind="run", **kw):
        db.run("""INSERT INTO tasks(id,kind,status,worker_id,project,finished_at,result,repo,continued_from)
                  VALUES(?,?,?,?,'default',?,?,?,?)""", tid(n), kind, status, worker,
               stamp(hours) if status in task_status.TERMINAL else None, json.dumps(kw.get("result", {})),
               kw.get("repo"), kw.get("continued_from"))
        leased(db, tid(n), worker or "wa")
    task(1)                                   # finished here 30 h ago
    task(2, status="running")
    task(3, worker="wb")                      # another machine's task
    task(4, worker=None)                      # went back to the queue / elsewhere, but leased here once
    task(5, worker="wa-old")                  # an uninstalled worker of this machine (another worker process)
    task(7)
    db.run("INSERT INTO attachments VALUES('a1', ?, 'output', 'uploading')", tid(7))
    task(8)
    db.run("INSERT INTO attachments VALUES('a2', ?, 'output', 'ready'), ('a3', ?, 'input', 'uploading')",
           tid(8), tid(8))
    task(9, hours=5)
    task(10, hours=1, continued_from=tid(9))
    task(11, kind="inbox")
    task(12, status="queued", worker=None)
    task(13, result={"commit_sha": "c" * 40}, repo=" o/r ")
    task(15, worker="wb")                     # requeued: first leased here, finished on another machine
    leased(db, tid(15), "wa")
    db.run("INSERT INTO tasks(id,kind,status,worker_id) VALUES(?,'run','succeeded','wa')", tid(16))   # never leased
    return db


def test_lookup_only_what_this_worker_was_leased(facts_db):
    ids = [tid(n) for n in range(1, 17)] + ["t_nothex", "../etc", 5]
    out = task_status.lookup(facts_db, "wa", ids, now=NOW,
                             receipt=lambda raw: json.loads(raw).get("commit_sha"))
    known, unknown = out["tasks"], out["unknown"]
    # another worker's task (3, and 5 of this machine's uninstalled worker), a row without a lease (16), an id the
    # server never had (6, 14) and a non-run row all answer exactly the same
    assert sorted(unknown) == [tid(n) for n in (3, 5, 6, 11, 14, 16)]
    assert sorted(known) == [tid(n) for n in (1, 2, 4, 7, 8, 9, 10, 12, 13, 15)]
    assert known[tid(1)] == {"status": "succeeded", "finished_at": stamp(30), "finished_age_s": 30 * H,
                             "outputs": "none", "continued": False, "session_latest": False,
                             "session_busy": False, "receipt": None, "repo": None}
    assert known[tid(2)]["status"] == "running" and known[tid(2)]["finished_age_s"] is None
    assert known[tid(12)]["status"] == "queued"
    assert known[tid(7)]["outputs"] == "pending" and known[tid(8)]["outputs"] == "uploaded"
    assert known[tid(9)]["continued"] and not known[tid(10)]["continued"]
    assert known[tid(13)]["receipt"] == "c" * 40 and known[tid(13)]["repo"] == "o/r"
    # the other machine sees its own tasks and nothing else of wa's
    other = task_status.lookup(facts_db, "wb", ids, now=NOW)
    assert sorted(other["tasks"]) == [tid(3), tid(15)]


def test_lookup_session_latest_and_batch_cap(facts_db):
    out = task_status.lookup(facts_db, "wa", [tid(1), tid(2)], now=NOW, session_keeps=lambda t: True)
    assert out["tasks"][tid(1)]["session_latest"]
    assert not out["tasks"][tid(2)]["session_latest"]          # not finished: not asked
    boom = task_status.lookup(facts_db, "wa", [tid(1)], now=NOW, session_keeps=lambda t: 1 / 0)
    assert boom["tasks"][tid(1)]["session_latest"]             # cannot tell: it stays
    many = [tid(1000 + i) for i in range(400)]
    assert len(task_status.lookup(facts_db, "wa", many, now=NOW)["unknown"]) == task_status.MAX_IDS


# ------------------------------------------------------------------ the route and its authentication (fastapi)

@pytest.fixture
def server(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from server import app as srv
    db = srv.DB(str(tmp_path / "fin1.db"))
    monkeypatch.setattr(srv, "db", db)
    monkeypatch.setattr(srv, "package_info", lambda: {}, raising=False)
    for wid, host in (("wa", "hostA"), ("wb", "hostB")):
        db.run("""INSERT INTO workers(id,name,host,adapters,features,status,max_concurrency,last_heartbeat_at)
                  VALUES(?,?,?,'["codex"]','[]','online',1,?)""", wid, wid, host, srv.now())
        db.run("INSERT INTO worker_tokens(token_hash, worker_id, created_at) VALUES(?,?,?)",
               srv.token_hash("tok-" + wid), wid, srv.now())
    for n, wid in ((1, "wa"), (2, "wb")):
        db.run("""INSERT INTO tasks(id,worker_id,kind,status,created_at,finished_at,project,result)
                  VALUES(?,?,'run','succeeded',?,?,'default','{}')""", tid(n), wid, srv.now(-90000),
               srv.now(-86400))
        leased(db, tid(n), wid)
    yield srv
    db.conn.close()


def test_status_route_auth(server):
    from fastapi.testclient import TestClient
    c = TestClient(server.app)
    body = {"worker_id": "wa", "ids": [tid(1), tid(2)]}
    bearer = lambda t: {"Authorization": "Bearer " + t}   # noqa: E731
    assert c.post("/w/tasks/status", json=body).status_code == 401                         # no token
    assert c.post("/w/tasks/status", json=body, headers=bearer("wrong")).status_code == 401
    # a machine's token acts only for its own worker id
    assert c.post("/w/tasks/status", json=body, headers=bearer("tok-wb")).status_code == 401
    r = c.post("/w/tasks/status", json=body, headers=bearer("tok-wa"))
    assert r.status_code == 200, r.text
    data = r.json()
    assert list(data["tasks"]) == [tid(1)] and data["unknown"] == [tid(2)]
    assert data["tasks"][tid(1)]["status"] == "succeeded" and data["tasks"][tid(1)]["finished_age_s"] >= 86400
    too_many = {"worker_id": "wa", "ids": [tid(i) for i in range(251)]}
    assert c.post("/w/tasks/status", json=too_many, headers=bearer("tok-wa")).status_code == 422


def test_receipt_line(server):
    f = server.cleanup_finished({"removed": 3, "freed_bytes": 13 << 30, "kept": 2,
                                 "kept_reasons": {"continuable": 1, "not_finished": 1, "x" * 80: "bad"}})
    assert f["kept_reasons"] == {"continuable": 1, "not_finished": 1}
    assert server.cleanup_finished_text(f) == \
        "已结束任务目录：删除 3 个，释放 13.00 GB；保留 2 个（24 小时内可续接 1、运行/排队/租约中 1）。"
    assert server.cleanup_finished({"removed": -1, "freed_bytes": 0, "kept": 0}) is None


# ------------------------------------------------------------------ terminal state and time

def facts(status="succeeded", hours=30, **kw):
    return {"status": status, "finished_age_s": int(hours * H) if status in cleanup.TERMINAL else None,
            "outputs": kw.pop("outputs", "none"), "continued": kw.pop("continued", False),
            "session_latest": kw.pop("session_latest", False)}


@pytest.mark.parametrize("given, age_days, outputs_here, expected", [
    (facts(), 30, False, (True, "finished_task")),
    (facts("failed", 25), 0, False, (True, "finished_task")),          # the directory's own mtime does not matter
    (facts("cancelled", 2.01), 30, False, (False, "continuable")),    # past 2 h, but continue_from may follow
    (facts("cancelled", 2.01, continued=True), 30, False, (True, "finished_task")),
    (facts("succeeded", 1.99, continued=True), 30, False, (False, "retention")),
    (facts("succeeded", 23.9), 30, False, (False, "continuable")),
    (facts("succeeded", 24), 30, False, (True, "finished_task")),
    (facts("running"), 30, False, (False, "not_finished")),
    (facts("queued"), 30, False, (False, "not_finished")),
    (facts("leased"), 30, False, (False, "not_finished")),
    ({"status": "succeeded", "finished_age_s": None}, 30, False, (False, "retention")),
    (facts(session_latest=True), 30, False, (False, "session_latest")),
    (facts(outputs="pending"), 30, False, (False, "outputs_pending")),
    (facts(outputs="none"), 30, True, (False, "outputs_not_uploaded")),
    (facts(outputs="uploaded"), 30, True, (True, "finished_task")),
    (facts(outputs="??"), 30, False, (False, "unknown")),
    (None, 7.01, False, (True, "unknown_old")),
    (None, 6.99, False, (False, "unknown_recent")),
])
def test_verdict(given, age_days, outputs_here, expected):
    assert cleanup.finished_verdict(given, age_days * 86400, outputs_here) == expected


def test_local_outputs(tmp_path):
    d = tmp_path / "t"
    (d / "outputs/empty").mkdir(parents=True)
    assert not cleanup.local_outputs(d)
    (d / "outputs/empty/a.png").write_bytes(b"x")
    assert cleanup.local_outputs(d)
    assert not cleanup.local_outputs(tmp_path / "none")


# ------------------------------------------------------------------ worker: running protection, end to end

OLD = time.time() - 30 * 86400


def age_tree(path: Path, when: float):
    for parent, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(parent, name), (when, when), follow_symlinks=False)
    os.utime(path, (when, when))


@pytest.fixture
def worker(tmp_path, monkeypatch):
    from worker import main as wm
    root = tmp_path / "work"
    (root / "projects/default").mkdir(parents=True)
    w = wm.Worker.__new__(wm.Worker)
    w.work_root, w.worker_id, w.busy_dirs, w.cleaning = root, "wa", set(), {}
    w.cleanup_policy = Policy(root, w.busy_dirs)
    w.answers = {}

    async def post(path, payload):
        if path == "/w/tasks/cleanup":
            return httpx.Response(404)    # the old eligibility route is not what is tested here
        assert path == "/w/tasks/status" and payload["worker_id"] == "wa"
        assert all(i == cleanup.task_id_of(i) for i in payload["ids"])   # bare ids, -retry-N stripped
        known = {i: w.answers[i] for i in payload["ids"] if w.answers.get(i)}
        return httpx.Response(200, json={"tasks": known, "unknown": [i for i in payload["ids"] if i not in known]},
                              request=httpx.Request("POST", "http://server" + path))
    monkeypatch.setattr(w, "post", post)
    return w


def test_cleanup_finished_end_to_end(worker):
    root = worker.work_root / "projects/default"
    plan = {   # n: (server facts or None, directory mtime, expected to go)
        1: (facts(), OLD, True),
        2: (facts("running"), OLD, False),
        3: (facts("queued"), OLD, False),
        4: (facts("leased"), OLD, False),
        5: (facts(hours=1), OLD, False),
        6: (facts(hours=5), OLD, False),
        7: (facts(hours=5, continued=True), OLD, True),
        8: (facts(outputs="pending"), OLD, False),
        9: (None, OLD, True),                                  # unknown, untouched for 30 days
        10: (None, time.time() - 2 * 86400, False),            # unknown, changed 2 days ago
        11: (facts(), OLD, False),                             # a task of this worker uses it (busy)
        12: (facts(), OLD, False),                             # a process has it as its cwd
    }
    dirs = {}
    for n, (answer, when, _) in plan.items():
        d = root / tid(n)
        (d / "repo").mkdir(parents=True)
        (d / "repo/big.bin").write_bytes(os.urandom(64 << 10))
        age_tree(d, when)
        dirs[n] = d
        worker.answers[tid(n)] = answer
    retry = root / (tid(1) + "-retry-2")
    (retry / "repo").mkdir(parents=True)
    age_tree(retry, OLD)
    worker.busy_dirs.add(tid(11))
    proc = subprocess.Popen(["sleep", "30"], cwd=dirs[12])
    try:
        removed = asyncio.run(worker.cleanup_tasks())
    finally:
        proc.kill()
        proc.wait()
    expect = {f"projects/default/{tid(n)}" for n, (_, _, go) in plan.items() if go}
    assert set(removed) == expect | {f"projects/default/{retry.name}"}
    for n, (_, _, go) in plan.items():
        assert dirs[n].exists() != go, n
    summary = worker.cleanup_policy.finished
    assert summary["removed"] == 4 and summary["freed_bytes"] >= 3 * (64 << 10)
    assert summary["kept"] == 9 and summary["kept_reasons"] == {
        "not_finished": 3, "retention": 1, "continuable": 1, "outputs_pending": 1, "unknown_recent": 1,
        "running": 2}
    assert worker.cleanup_policy.reasons["finished_task"] == 3 and worker.cleanup_policy.reasons["unknown_old"] == 1
    first, second = cleanup.finished_text(summary).splitlines()[:2]
    assert first == "保留期 3 天：到期删除 0 个"     # the retention period first
    assert second.startswith("已结束任务目录：删除 4 个，释放 ")
    assert "保留 9 个（运行/排队/租约中 3、运行中/被进程占用 2、" in cleanup.finished_text(summary)


def test_old_server_without_status_route(worker, monkeypatch):
    async def post(path, payload):
        return httpx.Response(404)
    monkeypatch.setattr(worker, "post", post)
    d = worker.work_root / "projects/default" / tid(1)
    d.mkdir()
    age_tree(d, OLD)
    assert asyncio.run(worker.cleanup_tasks()) == [] and d.exists()


# ------------------------------------------------------------------ /tmp: only the worker's own prefixes

def test_tmp_whitelist(tmp_path):
    base = tmp_path / "tmp"
    base.mkdir()
    old = time.time() - 2 * 86400
    names = {"ar-onboard-abc": True, "t123-scratch": True, f"t_{1:016x}-src": True, "t9-venv": True,
             "pytest-of-me": True, "pytest-of-other": False, "ar-onboard": True, "scratch": False,
             "x-t1-scratch": False, "t1-scratch-old": False, "build-src": False, "ar-onboard-fresh": False,
             "t7-scratch": False}  # t7-scratch: in use
    for name in names:
        (base / name / "sub").mkdir(parents=True)
        (base / name / "sub/f").write_text("x")
        age_tree(base / name, old)
    (base / "ar-onboard-fresh/sub/f").write_text("changed now")   # changed today, deep inside
    (base / "t8-src").write_text("a file, not a directory")
    os.utime(base / "t8-src", (old, old))
    (base / "t5-venv").symlink_to(base / "t123-scratch")
    names.update({"t8-src": False, "t5-venv": False})
    guard = homecache.Guard({str(base / "t7-scratch/sub/f")})
    found = homecache.worker_tmp(guard, time.monotonic() + 60, bases=[base], user="me")
    assert sorted(p.name for p in found) == sorted(n for n, go in names.items() if go)
    assert not homecache.worker_tmp(homecache.Guard(None), time.monotonic() + 60, bases=[base], user="me")
    assert homecache.worker_tmp_name("pytest-of-me", "me") and not homecache.worker_tmp_name("pytest-of-me", "you")


def test_tmp_cleaned_in_home_cache_step(tmp_path):
    base, home = tmp_path / "tmp", tmp_path / "home"
    (base / "t1-scratch").mkdir(parents=True)
    (base / "keep-me").mkdir()
    home.mkdir()
    for p in (base / "t1-scratch", base / "keep-me"):
        os.utime(p, (OLD, OLD))
    steps = homecache.clean(tmp_path / "work", home, run=lambda *a: (0, b""), snapshot=set(), mac=False,
                            logs=tmp_path / "nologs", tmp=[base])
    assert not (base / "t1-scratch").exists() and (base / "keep-me").exists()
    assert any(s["name"].startswith("/tmp worker 临时目录") and s["removed"] == 1 for s in steps)


def test_deep_output_receipts(worker, server, tmp_path, monkeypatch):
    """The real status route only authorizes the uploaded bytes for this machine's task."""
    import hashlib
    for n in (1, 2):
        folder = worker.work_root / tid(n) / "outputs"
        folder.mkdir(parents=True)
        (folder / "done").write_bytes(b"ok")
        (folder / "other").write_bytes(b"local")
        server.db.run("""INSERT INTO attachments(id, task_id, role, name, size, sha256, key, status,
                      created_at, expires_at) VALUES(?,?,'output','done',2,?,'key','ready',?,?)""",
                      str(n), tid(n), hashlib.sha256(b"ok").hexdigest(), server.now(), server.now(86400))
    monkeypatch.setattr(homecache, "tmp_bases", lambda: [])
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://test", headers={"Authorization": "Bearer tok-wa"}) as client:
            worker.post = lambda path, payload: client.post(path, json=payload)
            return await worker.extended_sweep(worker.cleanup_policy, tmp_path)
    result = asyncio.run(exercise())
    assert result[0]["removed"] == 1
    assert not (worker.work_root / tid(1) / "outputs/done").exists()
    assert (worker.work_root / tid(1) / "outputs/other").exists()
    assert (worker.work_root / tid(2) / "outputs/done").exists()
