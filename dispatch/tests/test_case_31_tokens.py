"""an earlier change, synthetic CLI streams only. No credentials or listening socket."""
import asyncio
import json
import sqlite3

import pytest

from server import token_usage as usage

TODAY = "2026-12-14"
CLAUDE = {"type": "result", "usage": {"input_tokens": 10, "output_tokens": 2,
          "cache_creation_input_tokens": 4, "cache_read_input_tokens": 5}}
GPT = {"type": "turn.completed", "usage": {"input_tokens": 12, "cached_input_tokens": 8, "output_tokens": 3}}


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE tasks(id TEXT PRIMARY KEY,kind,project,finished_at,worker_id,adapter,result);
        CREATE TABLE events(id INTEGER PRIMARY KEY,task_id,kind,payload);
        CREATE TABLE workers(id,host);
        CREATE TABLE worker_meta(worker_id,host);
    """)
    usage.install(c)
    yield c
    c.close()


def task(c, key, project="a", day=TODAY, result=None):
    c.execute("INSERT INTO tasks VALUES(?,'run',?,?,'w','codex',?)", (key, project, day, json.dumps(result)))


def lease(c, key, host, adapter, account, *events):
    raw = json.dumps({"worker_id": "w", "adapter": adapter})
    event = c.execute("INSERT INTO events VALUES(NULL,?,'leased',?)", (key, raw))
    c.execute("INSERT INTO token_leases VALUES(?,?,?)", (event.lastrowid, host, account))
    for payload in events:
        c.execute("INSERT INTO events VALUES(NULL,?,'stdout',?)", (key, json.dumps(payload)))


def finish(c, key):
    usage.record(c, key, usage.start(TODAY, 90))


def test_projects_retries_and_cache(conn):
    task(conn, "1", result=GPT)
    lease(conn, "1", "mac", "claude_code", "subscription", CLAUDE, dict(CLAUDE, type="message"))
    lease(conn, "1", "pc", "codex", "TeamRelay", GPT, GPT)
    task(conn, "2", "b")
    lease(conn, "2", "other", "claude_code", "relay", CLAUDE)
    for key in ("1", "2"):
        finish(conn, key)
        finish(conn, key)
    report = usage.report(conn, "1", [], TODAY, 7)
    a, b = report["projects"]
    assert (a["claude"], a["gpt"], a["relay"], a["tasks"]) == (21, 30, 30, 1)
    assert (b["claude"], b["gpt"], b["relay"], b["tasks"]) == (21, 0, 21, 1)
    assert report["daily"][TODAY] == 72
    assert [tuple(r) for r in conn.execute("""SELECT host,account,input_tokens,output_tokens,cache_read,cache_write
        FROM task_tokens WHERE task_id='1' ORDER BY part""")] == [
        ("mac", "subscription", 10, 2, 5, 4), ("pc", "TeamRelay", 24, 6, 16, None)]
    scoped = usage.report(conn, "project=?", ["b"], TODAY, 1)
    assert scoped == {"projects": [b], "daily": {TODAY: 21}}


def test_history_and_ranges(conn):
    for age in (0, 6, 7, 29, 30, 89, 90):
        task(conn, str(age), day=usage.start(TODAY, age+1), result={"usage": GPT["usage"]})
        finish(conn, str(age))
    for days, n in [(1, 1), (7, 2), (30, 4), (0, 7)]:
        report = usage.report(conn, "1", [], TODAY, days)
        p, = report["projects"]
        assert (p["tasks"], p["gpt"]) == (n, 15*n)
        assert len(report["daily"]) == (days or 90)
        assert sum(report["daily"].values()) == min(6, n)*15
    assert conn.execute("SELECT count(*) FROM project_token_days").fetchone()[0] == 6


def test_historical_result_only(conn):
    task(conn, "1", result={"result": CLAUDE})
    conn.execute("UPDATE tasks SET adapter='claude_code'")
    task(conn, "2", result={"usage": {"total_tokens": 42}})
    finish(conn, "1")
    finish(conn, "2")
    p, = usage.report(conn, "1", [], TODAY, 1)["projects"]
    assert (p["claude"], p["gpt"], p["missing"]) == (21, 42, 0)
    assert all(d["account"] is None for d in p["details"])


def test_old_worker_and_explicit_zero(conn):
    for i, result in enumerate((None, {"final_text": "42"}, {"usage": {}}, {"usage": {"input_tokens": 0}})):
        task(conn, str(i), result=result)
        finish(conn, str(i))
    p, = usage.report(conn, "1", [], TODAY, 1)["projects"]
    assert (p["tasks"], p["missing"], p["gpt"]) == (4, 3, 0)


def test_owner_and_restart(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "std31-test-only")
    from server import app as server
    path = str(tmp_path / "usage.db")
    db = server.DB(path)
    for project in ("a", "b"):
        db.run("""INSERT INTO tasks(id,project,adapter,finished_at,status,result)
                  VALUES(?,?,'codex',?,'succeeded',?)""", project, project, server.now(), json.dumps(GPT))
    db.event("a", "succeeded", {})
    db.conn.close()
    db = server.DB(path)
    monkeypatch.setattr(server, "db", db, raising=False)
    token = server.CUR_USER.set({"role": server.OWNER, "projects": ["a"]})
    try:
        data = asyncio.run(server.stats_usage())
        assert [p["project"] for p in data["projects"]] == ["a"]
        assert sum(data["daily"].values()) == 15
        assert db.one("SELECT sum(tokens) n FROM task_tokens")["n"] == 30
        with pytest.raises(server.HTTPException) as exc:
            asyncio.run(server.stats_usage(project="b"))
        assert exc.value.status_code == 403
    finally:
        server.CUR_USER.reset(token)
        db.conn.close()
