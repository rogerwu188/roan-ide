"""CONV-ATTACH performance: input file counts of listed / queued tasks stay per-task index lookups.

The regression: one OR inside the n_attach subquery (own rows OR a converted task's carried rows) made SQLite pick
attachments_expiry(status=?) on a database without statistics and scan every ready attachment for every listed
task (2 ms -> 1.2 s for 100 tasks over 30 000 attachments). Now an ordinary task keeps the production per-task
count on attachments_task and a converted task adds one key-driven subquery. Checked on fresh databases (no
ANALYZE, no migration) by query plan and by SQLite VM steps, not by wall-clock time.
Synthetic data only: in-memory SQLite.
"""
import json

import pytest


@pytest.fixture
def s(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "absent"))
    from server import app
    monkeypatch.setattr(app, "db", app.DB(":memory:"))
    assert not app.db.one("SELECT 1 FROM sqlite_master WHERE name LIKE 'sqlite_stat%'")   # never analyzed
    try:
        yield app
    finally:
        app.db.conn.close()


def seed(s, files, converted=0):
    """The reviewer's shape: 100 finished run tasks '0'..'99', `files` ready inputs spread 3 per task over ids
    from '98' up (so '98' and '99' have 3 each), increasing expiry, 10 000 wb-sel rows; plus `converted` run
    tasks each carrying 2 of its ticket's 3 files (one ticket file not chosen)."""
    at = s.now()
    with s.db.conn.transaction():
        for i in range(100):
            s.db.run("INSERT INTO tasks(id,title,prompt,status,kind,created_at,created_by) VALUES(?,?,?,?,?,?,?)",
                     str(i), "t", "p", "succeeded", "run", at, "x")
        for i in range(files):
            s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,sha256,key,status,created_at,expires_at)
                        VALUES(?,?,'input','n',1,?,'k','ready',?,?)""",
                     f"a{i}", str(i // 3 + 98), "0" * 64, at, f"2027-01-01T00:00:{i:06d}")
        for i in range(10000):
            s.db.run("INSERT INTO meta(key,value) VALUES(?,?)", f"wb-sel:x{i}", json.dumps([f"a{i}"]))
        for k in range(converted):
            run, tk = f"r{k:04d}", f"k{k:04d}"
            s.db.run("""INSERT INTO tasks(id,title,prompt,status,kind,created_at,created_by,project,submitter)
                        VALUES(?,'t','p','queued','run',?,'x','p1','alice')""", run, s.now(1 + k))
            s.db.run("""INSERT INTO tasks(id,title,prompt,status,kind,target,created_at,created_by,project,submitter,
                        error_code,error_msg) VALUES(?,'t','p','cancelled','inbox','C21',?,'x','p1','alice',
                        'CONVERTED',?)""", tk, at, "made a run task: " + run)
            for j in range(3):
                s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,sha256,key,status,created_at,expires_at)
                            VALUES(?,?,'input','n',1,?,'k','ready',?,'2027-06-01T00:00:00Z')""",
                         f"c{k}-{j}", tk, "0" * 64, at)
            s.db.run("INSERT INTO meta(key,value) VALUES(?,?)", s.CONV_IN + run,
                     json.dumps({"from": tk, "ids": [f"c{k}-0", f"c{k}-1"]}))


def steps(s, fn):
    """SQLite virtual machine steps spent by fn (deterministic, unlike time)."""
    n = [0]
    raw = s.db.conn._c

    def tick():
        n[0] += 1
        return 0
    raw.set_progress_handler(tick, 100)
    try:
        out = fn()
    finally:
        raw.set_progress_handler(None, 0)
    return n[0] * 100, out


def plan(s, sql, *args):
    return [r["detail"] for r in s.db.all("EXPLAIN QUERY PLAN " + sql, *args)]


def no_scan(details):
    bad = [d for d in details if "attachments_expiry" in d or d.startswith("SCAN a ") or d == "SCAN a"
           or d.startswith("SCAN c") and "VIRTUAL" not in d or d.startswith("SCAN attachments")
           or d.startswith("SCAN cm") or d.startswith("SCAN src") or d.startswith("SCAN o") or d.startswith("SCAN i ")]
    assert not bad, details


def test_plans_on_a_fresh_database_use_the_task_index(s):
    seed(s, 300, converted=2)
    for sql in (s.N_ATTACH_SQL, s.HAS_ATTACH_SQL):
        details = plan(s, f"SELECT id, {sql} n FROM tasks LIMIT 100")
        no_scan(details)
        assert "SEARCH a USING INDEX attachments_task (task_id=? AND role=?)" in details
        assert any(d.startswith("SEARCH cm USING") and "(key=?)" in d for d in details)
    for tid in ("98", "r0000"):
        own, args = s.files_of(tid, "input")
        no_scan(plan(s, f"SELECT * FROM attachments WHERE {own} AND status!='deleted' AND {s.CHOSEN_SQL}", *args))
        own, args = s.files_of(tid)
        no_scan(plan(s, f"SELECT * FROM attachments WHERE {own} AND status!='deleted'", *args))


def test_slot_queue_uses_the_same_indexed_count():
    import inspect
    from server import slot_queue
    src = inspect.getsource(slot_queue)
    assert "{s.HAS_ATTACH_SQL} n_attach" in src and "OR" not in src.split("n_attach")[0].split("stops,")[-1]


@pytest.mark.parametrize("converted", [0, 50])
def test_list_cost_does_not_grow_with_unrelated_attachments(s, converted):
    from server import app
    small, big = [], []
    for files, out in ((300, small), (30000, big)):
        app.db = s.db = s.DB(":memory:")
        seed(s, files, converted)
        n, listed = steps(s, lambda: s.op_list_tasks(limit=100))
        out.append(n)
        rows = {t["id"]: t["n_attach"] for t in listed["tasks"]}
        # the 100 newest: the converted runs first (2 carried files each), then ordinary ones
        assert sum(v for k, v in rows.items() if k.startswith("r")) == 2 * min(converted, 100)
        if converted == 0:
            assert rows["98"] == rows["99"] == 3 and sum(rows.values()) == 6
        s.db.conn.close()
    app.db = s.db = s.DB(":memory:")
    # 100x more attachments elsewhere must not cost more per listed task (the regression was ~1000x)
    assert big[0] <= small[0] * 1.2 + 20000, (small, big)


def test_converted_count_only_proven_same_source_chosen_ready(s):
    seed(s, 30, converted=3)
    count = lambda tid: s.db.one(f"SELECT {s.N_ATTACH_SQL} n FROM tasks WHERE id=?", tid)["n"]
    has = lambda tid: s.db.one(f"SELECT {s.HAS_ATTACH_SQL} n FROM tasks WHERE id=?", tid)["n"]
    assert count("r0000") == 2 and has("r0000")
    s.db.run("UPDATE attachments SET status='deleted' WHERE id='c0-0'")
    assert count("r0000") == 1
    s.db.run("UPDATE tasks SET submitter='mallory' WHERE id='k0001'")          # link no longer proven
    assert count("r0001") == 0 and not has("r0001")
    own, args = s.files_of("r0001", "input")
    assert s.db.all(f"SELECT id FROM attachments WHERE {own}", *args) == []
    s.db.run("UPDATE meta SET value=? WHERE key=?", json.dumps({"from": "k0002", "ids": ["c0-1", "c2-0"]}),
             s.CONV_IN + "r0002")                                               # another ticket's file named
    assert count("r0002") == 1
    own, args = s.files_of("r0002", "input")
    assert [r["id"] for r in s.db.all(f"SELECT id FROM attachments WHERE {own}", *args)] == ["c2-0"]
    # an ordinary task's count is the production one: its own ready input rows
    assert count("98") == 3 and count("0") == 0
