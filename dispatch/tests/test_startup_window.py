"""No historical event scan or package compression between process start and listen."""
import asyncio
from contextlib import closing, nullcontext
import sqlite3
import threading
import json
from types import SimpleNamespace

import pytest


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(path))
    from server import app as s
    monkeypatch.setattr(s, "db", None)
    monkeypatch.setattr(s.mcp_server.session_manager, "run", nullcontext)
    monkeypatch.setattr(s.price_refresh, "start", lambda _: threading.Event())
    monkeypatch.setattr(s.usage_backfill, "start_members", lambda *_: None)
    db = s.DB(str(path))
    db.run("INSERT INTO workers(id,host,adapters) VALUES('w','host','[]')")
    with db.conn.transaction():
        for i in range(100):
            db.run("""INSERT INTO tasks(id,kind,worker_id,adapter,status,finished_at)
                      VALUES(?,'run','w','codex','succeeded',?)""", str(i), s.now())
            db.run("INSERT INTO events(task_id,kind,payload,ts) VALUES(?,'stdout',?,?)",
                   str(i), '{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":2}}', s.now())
    db.run("""INSERT INTO openai_requests(id,at,key_id,model,adapter,status,input_tokens,output_tokens)
              VALUES('retained',?,'old','gpt-5.2','codex',200,20,5)""", s.now())
    db.conn.close()
    yield s, path
    if s.db:
        s.db.conn.close()


def test_startup_does_not_wait_for_history(runtime, monkeypatch):
    s, path = runtime
    reached = threading.Event()
    resume = threading.Event()

    def slow_compression():
        reached.set()
        resume.wait(60)

    rebuilt = threading.Event()
    monkeypatch.setattr(s.usage_rebuild, "start", lambda *_: rebuilt.set())
    monkeypatch.setattr(s, "_package", None)
    monkeypatch.setattr(s, "worker_package", slow_compression)
    # Synchronize with the listener check instead of measuring DB creation on the host disk.
    checked = asyncio.Event()

    class Listener:
        ready = False
        should_exit = False

        @property
        def started(self):
            checked.set()
            return self.ready

    server = Listener()
    monkeypatch.setattr(s, "http_server", server)

    async def start():
        async with s.lifespan(s.app):
            try:
                await asyncio.wait_for(checked.wait(), 30)
                assert not reached.is_set() and not rebuilt.is_set()
                assert not s.db.one("SELECT 1 FROM task_tokens")
                assert not s.db.one("SELECT 1 FROM openai_usage_daily")
                server.ready = True
                assert await asyncio.to_thread(reached.wait, 30)
                assert rebuilt.is_set()
                assert await s.healthz() == {"ok": True}
                assert s.package_info() is None
            finally:
                resume.set()

            async def history_complete():
                while s.db.one("SELECT count(*) AS n FROM task_tokens")["n"] < 100:
                    await asyncio.sleep(0.02)
                while not s.db.one("SELECT 1 FROM openai_usage_daily"):
                    await asyncio.sleep(0.02)

            await asyncio.wait_for(history_complete(), timeout=60)
            assert s.db.one("SELECT sum(tokens) AS n FROM project_token_days")["n"] == 500

    asyncio.run(start())


def test_historical_ledger_does_not_block_live_commit_or_count_twice(runtime, monkeypatch):
    s, path = runtime
    s.db = s.DB(str(path), defer_history=True)
    parse = s.token_usage.lease_parts
    calls = 0

    def concurrent_write(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            # The backfill already read this task. A live commit must be able
            # to proceed, and the now-stale read transaction must retry.
            s.db.run("INSERT INTO meta VALUES('probe','ok')")
        return parse(*args, **kwargs)

    monkeypatch.setattr(s.token_usage, "lease_parts", concurrent_write)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL")
        for _ in range(2):
            s.startup_history.ledger(conn, threading.Event(), s.now)
    assert calls == 101
    assert s.db.one("SELECT count(*) AS n FROM task_tokens")["n"] == 100
    assert s.db.one("SELECT sum(tokens) AS n FROM project_token_days")["n"] == 500


def test_partial_backfill_resumes_without_overwriting_new_reports(runtime):
    s, path = runtime
    h = s.startup_history
    db = s.db = s.DB(str(path), defer_history=True)
    with db.conn.transaction():
        db.run("DROP TABLE project_tokens")
        db.run("DELETE FROM meta WHERE key=?", h.QUOTA)
        db.run("""INSERT INTO events(task_id,kind,payload,ts) VALUES('0','stdout',?,?)""",
               '{"rate_limits":{"primary":{"used_percent":50}}}', s.now())
        db.run("UPDATE tasks SET status='running',finished_at=NULL WHERE id='99'")
        h.schedule(db, True)
        assert not db.one("SELECT 1 FROM adapter_usage WHERE used_tasks>0")
        db.run("UPDATE tasks SET status='succeeded',finished_at=? WHERE id='99'", s.now())
        db.run("INSERT INTO events(task_id,kind,payload,ts) VALUES('99','succeeded','{}',?)", s.now())
        db.run("INSERT INTO adapter_usage(host,adapter,used_tasks) VALUES('host','codex',1)")
        db.run("""INSERT INTO events(task_id,kind,payload,ts) VALUES('0','stdout',?,?)""",
               '{"type":"turn.completed","usage":{"input_tokens":17,"output_tokens":0}}', s.now())
        db.add_project_tokens("default", "host", "codex", 17)
        s.add_used("host", "codex", tokens=17)
        db.run("UPDATE adapter_usage SET auto_at='live',auto_pct=9")

    class Interrupt(threading.Event):
        def wait(self, timeout=None):
            self.set()

    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        h.totals(conn, Interrupt())
        # The first batch is committed together with its cursor. Match the
        # source rows through that cursor, independent of the page size.
        last = json.loads(db.one("SELECT value FROM meta WHERE key=?", h.TOTALS)["value"])[3]
        count = db.one("SELECT count(*) AS n FROM tasks WHERE rowid<=? AND kind='run'", last)["n"]
        assert 0 < count < 100
        assert db.one("SELECT tokens FROM project_tokens")["tokens"] == 17 + count * 5
        h.totals(conn, threading.Event())
        h.quota(conn, threading.Event(), s.quota_from_event)
        assert not db.one("SELECT 1 FROM meta WHERE key=?", h.TOTALS)
        assert db.one("SELECT value FROM meta WHERE key=?", h.QUOTA)["value"] == "0"
    assert db.one("SELECT tokens FROM project_tokens")["tokens"] == 517
    assert db.one("SELECT used_tasks,used_tokens,auto_at,auto_pct FROM adapter_usage") == dict(
        used_tasks=100, used_tokens=517, auto_at="live", auto_pct=9)


def test_gateway_receipt_and_completion_straddling_cutover(runtime):
    s, path = runtime
    db = s.db = s.DB(str(path), defer_history=True)
    h = s.startup_history
    with db.conn.transaction():
        db.run("DROP TABLE project_tokens")
        db.run("""INSERT INTO tasks(id,kind,worker_id,adapter,status)
                  VALUES('g','run','w','codex','running')""")
        lease = db.event("g", "leased", dict(worker_id="w", adapter="codex", gateway="test"))
        receipt = "INSERT INTO gateway_requests VALUES(?,'channel','test',?,'null')"
        db.run(receipt, lease, '[10,1,0,0,11]')
        h.schedule(db, True)
        assert not db.one("SELECT 1 FROM adapter_usage")
        db.run(receipt, lease, '[20,2,0,0,22]')
        db.add_project_tokens("default", "host", "codex", 22)
        s.add_used("host", "codex", tokens=22, tasks=1)
        db.run("UPDATE tasks SET status='succeeded',finished_at=? WHERE id='g'", s.now())
        db.event("g", "succeeded", {})
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        for _ in range(2):
            h.totals(conn, threading.Event())
    assert db.one("SELECT tokens FROM task_tokens WHERE task_id='g'")["tokens"] == 33
    assert db.one("SELECT tokens FROM project_tokens")["tokens"] == 533
    assert db.one("SELECT used_tasks,used_tokens FROM adapter_usage") == dict(used_tasks=101, used_tokens=533)


def test_legacy_deliveries_resume_and_live_inbox_wins(runtime):
    s, path = runtime
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("BEGIN")
        conn.execute("DELETE FROM meta WHERE key='personal-inbox-v1'")
        conn.execute("DROP INDEX merge_notice")
        conn.execute("DROP INDEX media_jobs_today")
        conn.execute("""INSERT INTO members(project,email,name,role,created_at,instance_id)
                        VALUES(?,'a@example.invalid','Alex','admin',?,'original')""", (s.project(), s.now(-60)))
        conn.executemany("""INSERT INTO tasks(id,kind,project,target,status,created_at)
                            VALUES(?,'inbox','default','Alex','queued',?)""",
                         [(f"msg{i}", s.now()) for i in range(65)])
        conn.commit()
    db = s.db = s.DB(str(path), defer_history=True)
    assert not db.one("SELECT 1 FROM inbox_delivery")
    assert not db.one("SELECT 1 FROM sqlite_master WHERE name IN ('merge_notice','media_jobs_today')")
    assert s.model_channels.channels("gpt") == []
    db.run("INSERT INTO inbox_delivery(ticket_id,member_id,system,arrived) VALUES('msg64','live',0,?)", s.now())

    class StopAfterPage(threading.Event):
        def wait(self, timeout=None):
            self.set()

    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        s.personal_inbox.backfill(conn, StopAfterPage())
    assert 1 < db.one("SELECT count(*) n FROM inbox_delivery")["n"] < 65
    db.conn.close()
    db = s.db = s.DB(str(path))
    assert db.one("SELECT count(*) n FROM inbox_delivery")["n"] == 65
    assert db.one("SELECT member_id FROM inbox_delivery WHERE ticket_id='msg64'")["member_id"] == "live"
    assert db.one("SELECT count(*) n FROM sqlite_master WHERE name IN ('merge_notice','media_jobs_today')")["n"] == 2


def test_usage_routes_during_ledger_rebuild(runtime, monkeypatch):
    from fastapi.testclient import TestClient
    s, path = runtime
    db = s.db = s.DB(str(path), defer_history=True)
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "test-local")
    monkeypatch.setattr(db.token_rates, "get", lambda *a: dict(rates=dict(gpt=100, claude=100, gemini=100)))
    client = TestClient(s.app, headers={"Authorization": "Bearer test-local"})
    url = "/v1/stats/usage/reconciliation"
    try:
        for expected in (0, 1, 100):
            view = client.get(url)
            assert view.status_code == 200
            assert view.json()["total"].get("orders", 0) == expected
            assert client.get(url + "/details").status_code == 200
            assert client.get("/v1/stats/usage").status_code == 200
            if expected == 0:
                with db.conn.transaction():
                    s.token_usage.record(db.conn, "0", s.now(-86400)[:10])
            else:
                with closing(sqlite3.connect(path, isolation_level=None)) as conn:
                    conn.row_factory = sqlite3.Row
                    s.startup_history.ledger(conn, threading.Event(), s.now)
        assert db.one("SELECT sum(tokens) n FROM project_token_days")["n"] == 500
    finally:
        client.close()


def test_mcp_loads_once_on_demand_even_if_first_request_disconnects(monkeypatch):
    from contextlib import asynccontextmanager
    from server import mcp_app

    calls = []
    loading, release = threading.Event(), threading.Event()

    @asynccontextmanager
    async def manager():
        calls.append("open")
        try:
            yield
        finally:
            calls.append("close")

    async def respond(scope, receive, send):
        calls.append(scope)

    def build(*args):
        calls.append("build")
        loading.set()
        assert release.wait(5)
        return SimpleNamespace(session_manager=SimpleNamespace(run=manager)), respond

    monkeypatch.setattr(mcp_app, "build", build)
    endpoint = mcp_app.DeferredEndpoint(None, None)

    async def exercise():
        async with endpoint.lifespan():
            assert not calls
            first = asyncio.create_task(endpoint("first", None, None))
            try:
                assert await asyncio.to_thread(loading.wait, 3)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            finally:
                release.set()
            await asyncio.gather(endpoint("retry", None, None), endpoint("other", None, None))
        assert calls[:2] == ["build", "open"]
        assert sorted(calls[2:-1]) == ["other", "retry"]
        assert calls[-1] == "close"
        async with endpoint.lifespan():
            await endpoint("restart", None, None)
        assert calls[-4:] == ["build", "open", "restart", "close"]

    asyncio.run(exercise())


def test_deferred_staff_restore_keeps_live_registration_and_numbers(runtime):
    s, path = runtime
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.executemany("""INSERT INTO tasks(id,kind,project,target,status,created_at)
                           VALUES(?,'inbox','default',?,'queued',?)""",
                        [(f"ticket{i}", f"legacy{i:03}", s.now()) for i in range(130)])
    s.db = db = s.DB(str(path), defer_history=True)
    assert not db.one("SELECT 1 FROM inbox_staff")
    db.ensure_inbox("default", "legacy129")
    db.run("UPDATE inbox_staff SET display_name='live' WHERE target='legacy129'")
    number = db.one("SELECT no FROM staff_numbers WHERE code='legacy129'")
    assert number
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        stop = threading.Event()
        def interrupt(sql):
            if sql.startswith("INSERT OR IGNORE INTO inbox_staff"):
                stop.set()
        conn.set_trace_callback(interrupt)
        s.startup_history.restore_staff(conn, stop, {})
        assert db.one("SELECT count(*) n FROM inbox_staff")["n"] == 65
        conn.set_trace_callback(None)
        for _ in range(2):
            s.startup_history.restore_staff(conn, threading.Event(), {
                "legacy129": dict(name="old", role="test", where="here")})
    assert db.one("SELECT count(*) n FROM inbox_staff")["n"] == 130
    assert db.one("SELECT count(*) n FROM staff_numbers")["n"] == 130
    assert db.one("SELECT no FROM staff_numbers WHERE code='legacy129'") == number
    assert db.one("SELECT display_name FROM inbox_staff WHERE target='legacy129'")["display_name"] == "live"
