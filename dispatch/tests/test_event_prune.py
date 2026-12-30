"""2026-12-16: old agent output is trimmed to its last lines once token counts are recorded. Local database only."""
import pytest


@pytest.fixture
def s(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "local.db"))
    from server import app as s
    db = s.DB(str(tmp_path / "local.db"))
    monkeypatch.setattr(s, "db", db, raising=False)
    try:
        yield s
    finally:
        db.conn.close()


def task(s, tid, finished, adapter="codex", tokens=True):
    s.db.run("INSERT INTO tasks(id,title,prompt,status,kind,adapter,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
             tid, "t", "p", "succeeded", "run", adapter, finished, finished)
    s.db.run("INSERT INTO events(task_id,ts,kind,payload) VALUES(?,?,?,?)", tid, finished, "leased", "{}")
    for i in range(100):
        s.db.run("INSERT INTO events(task_id,ts,kind,payload) VALUES(?,?,?,?)", tid, finished, "stdout", f'"{i}"')
    s.db.run("INSERT INTO events(task_id,ts,kind,payload) VALUES(?,?,?,?)", tid, finished, "succeeded", "{}")
    if tokens:
        cols = [r[1] for r in s.db.conn.execute("PRAGMA table_info(task_tokens)")]
        vals = {c: None for c in cols} | {"task_id": tid}
        s.db.run(f"INSERT INTO task_tokens({','.join(vals)}) VALUES({','.join('?' * len(vals))})", *vals.values())


def kinds(s, tid):
    return [r["kind"] for r in s.db.all("SELECT kind FROM events WHERE task_id=? ORDER BY id", tid)]


def test_prune(s):
    old, new = s.now(-2 * 86400), s.now(-3600)
    task(s, "t_old", old)
    task(s, "t_new", new)
    task(s, "t_nocount", old, tokens=False)
    task(s, "t_running", None)
    assert s.prune_events() == 70
    k = kinds(s, "t_old")
    assert k[0] == "leased" and k[-1] == "succeeded" and k.count("stdout") == s.EVENT_KEEP_TAIL
    last = [r["payload"] for r in s.db.all("SELECT payload FROM events WHERE task_id='t_old' AND kind='stdout'")]
    assert last == [f'"{i}"' for i in range(70, 100)]          # the last lines are the ones kept
    for tid in ("t_new", "t_nocount", "t_running"):
        assert kinds(s, tid).count("stdout") == 100
    assert s.prune_events() == 0                                # nothing left to do: a no-op


def test_long_output_strings_are_cut_but_usage_is_kept(s):
    s.db.run("INSERT INTO tasks(id,title,prompt,status,kind,created_at) VALUES('t_big','t','p','running','run',?)", s.now())
    big = {"type": "result", "result": "x" * 1_200_000, "usage": {"input_tokens": 7, "output_tokens": 9},
           "message": {"content": [{"type": "tool_result", "content": "y" * 50_000}]}}
    s.db.event("t_big", "stdout", big)
    s.db.event("t_big", "succeeded", {"note": "z" * 20_000})     # lifecycle events are not touched
    import json
    rows = s.db.all("SELECT kind, payload FROM events WHERE task_id='t_big' ORDER BY id")
    out = json.loads(rows[0]["payload"])
    assert len(rows[0]["payload"]) < 20_000
    assert out["usage"] == {"input_tokens": 7, "output_tokens": 9} and out["type"] == "result"
    assert out["result"].startswith("x" * s.OUTPUT_STRING_MAX) and "chars cut" in out["result"]
    assert len(json.loads(rows[1]["payload"])["note"]) == 20_000
