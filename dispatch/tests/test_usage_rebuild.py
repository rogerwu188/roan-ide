"""Interrupt and resume a synthetic archive across WAL connections."""
import sqlite3
from contextlib import closing
from decimal import Decimal

from server import token_usage, usage_rebuild


def connect(path):
    conn = sqlite3.connect(path, isolation_level=None, timeout=0.5)
    conn.row_factory = sqlite3.Row
    return conn


def seed(conn, count):
    conn.executemany("""INSERT INTO task_tokens(task_id,part,day,adapter,orders,tokens)
        VALUES(?,0,'2026-12-19','codex',1,1000000)""", [(str(i),) for i in range(count)])


def finish(conn):
    for _ in range(100):
        if not usage_rebuild.step(conn, size=3):
            return
    raise AssertionError("rebuild did not drain")


def test_resume_and_idempotence(tmp_path):
    db = tmp_path / "history.db"
    with closing(connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        token_usage.install(conn)
        seed(conn, 11)
        usage_rebuild.install(conn)
        assert usage_rebuild.progress(conn) == 0
        for _ in range(6):
            assert usage_rebuild.step(conn, size=3)
            assert not conn.in_transaction
        progress = usage_rebuild.progress(conn)
        assert 50 < progress < 100
    with closing(connect(db)) as conn, closing(connect(db)) as writer:
        usage_rebuild.install(conn)
        assert usage_rebuild.progress(conn) == progress
        # Another connection can settle while a projection is being computed.
        late = []
        def trace(sql):
            if "FROM official_context_prices" in sql and not late:
                late.append(sql)
                writer.execute("INSERT OR IGNORE INTO usage_usd(task_id,part,amount) VALUES('4',0,'7')")
        conn.set_trace_callback(trace)
        finish(conn)
        conn.set_trace_callback(None)
        assert usage_rebuild.progress(conn) == 100
        assert conn.execute("SELECT amount FROM usage_usd WHERE task_id='4'").fetchone()[0] == "7"
        assert conn.execute("SELECT supplement FROM usage_history WHERE task_id='4'").fetchone()[0] is None
        before = list(conn.iterdump())
        finish(writer)
        assert before == list(conn.iterdump())
        values = conn.execute("SELECT supplement FROM usage_history WHERE phase=2").fetchall()
        assert len(values) == 11 and sum(Decimal(v[0] or 0) for v in values) == 80
        writer.execute("INSERT INTO task_tokens(task_id,part,day,orders,tokens) VALUES('live',0,'2026-12-19',1,5)")
        finish(conn)
        assert Decimal(conn.execute("SELECT supplement FROM usage_history WHERE task_id='live'").fetchone()[0]) > 0


def test_real_lease_snapshot_and_task_executor(tmp_path):
    import json

    with closing(connect(tmp_path / "machine.db")) as conn:
        token_usage.install(conn)
        usage_rebuild.install(conn)
        conn.executescript("""
            CREATE TABLE tasks(id TEXT PRIMARY KEY,adapter,worker_id,run_models,leased_at);
            CREATE TABLE events(id INTEGER PRIMARY KEY,task_id,kind,payload);
            INSERT INTO tasks VALUES('original','codex','w',NULL,'2026-12-19');
            INSERT INTO tasks VALUES('missing','codex','w',NULL,'2026-12-19');
            INSERT INTO token_leases VALUES(42,'host','Microsoft Foundry');
            INSERT INTO events VALUES(42,'original','leased','{"worker_id":"w","adapter":"codex"}');
            INSERT INTO task_tokens(task_id,part,day,host,orders,tokens)
                VALUES('original',0,'2026-12-19',NULL,1,100),('missing',0,'2026-12-19','host',1,1000);
        """)
        records = [dict(lease="2026-12-19", adapter="codex", worker_id="w",
                        exec_report=dict(requested=dict(model="gpt-5.4"), executor_lease=42),
                        reported=[dict(executor_lease=42, source="turn.completed", model="gpt-5.2")])]
        conn.execute("UPDATE tasks SET run_models=? WHERE id='original'", (json.dumps(records),))
        finish(conn)
        result = conn.execute("SELECT * FROM usage_history WHERE task_id='missing'").fetchone()
        assert result["channel_account"] == "Microsoft Foundry" and result["inferred"] == "codex"
        assert json.loads(result["basis"])["model"] == "gpt-5.2"
        assert result["reported"] is None and Decimal(result["supplement"]) > 0


def test_late_sample_replaces_defaults_and_daily_mean(tmp_path, monkeypatch):
    import json
    from server import official_prices

    monkeypatch.setattr(official_prices, "_today", lambda: "2026-12-24")
    with closing(connect(tmp_path / "late.db")) as conn:
        token_usage.install(conn)
        seed(conn, 8)
        conn.execute("UPDATE task_tokens SET host='pc'")
        conn.execute("INSERT INTO task_tokens(task_id,part,day,tokens) VALUES('lost',0,'2026-12-19',1000000)")
        finish(conn)
        initial = conn.execute("SELECT * FROM usage_history WHERE task_id='0'").fetchone()
        assert json.loads(initial["basis"])["model"] == "gpt-6.3-astra"
        conn.execute("""INSERT INTO task_tokens(task_id,part,day,host,adapter,account,tokens)
            VALUES('new',0,'2026-12-19','pc','codex','subscription',1000000)""")
        conn.execute("INSERT INTO official_prices VALUES('codex','gpt-5.2','2026-12-19',?,'3','5','1',NULL,NULL)",
                     (official_prices._OPENAI,))
        conn.execute("""INSERT INTO usage_usd(task_id,part,amount,evidence)
            VALUES('new',0,'5','{"adapter":"codex","entries":[{"model":"gpt-5.2"}]}')""")
        finish(conn)
        rows = conn.execute("SELECT * FROM usage_history WHERE task_id NOT IN ('new','lost')").fetchall()
        assert len(rows) == 8
        assert all(r["supplement"] == "3" and r["channel_account"] == "subscription" for r in rows)
        daily = conn.execute("SELECT * FROM usage_history WHERE task_id='lost'").fetchone()
        assert daily["supplement"] == "5" and json.loads(daily["basis"])["daily"]


def test_pruned_events_use_only_final_lease_report(tmp_path):
    import json

    with closing(connect(tmp_path / "pruned.db")) as conn:
        token_usage.install(conn)
        conn.executescript("""
            CREATE TABLE tasks(id TEXT PRIMARY KEY,adapter,worker_id,run_models,leased_at,finished_at);
            INSERT INTO tasks VALUES('0','codex','w',NULL,'2026-12-19T01:00:00Z','2026-12-19T01:30:00Z');
        """)
        seed(conn, 2)
        conn.execute("UPDATE task_tokens SET host='pc'")
        records = [dict(lease=stamp, adapter="codex", worker_id="w",
                        reported=[dict(source="turn.completed", model=model, executor_lease=n)])
                   for n, stamp, model in [(1, "e1", "gpt-5.4"), (2, "2026-12-19T01:00:00Z", "gpt-5.2")]]
        conn.execute("UPDATE tasks SET run_models=?", (json.dumps(records),))
        finish(conn)
        assert conn.execute("SELECT reported FROM usage_history WHERE task_id='0'").fetchone()[0] == "gpt-5.2"
        basis = conn.execute("SELECT basis FROM usage_history WHERE task_id='1'").fetchone()[0]
        assert json.loads(basis)["model"] == "gpt-5.2"
