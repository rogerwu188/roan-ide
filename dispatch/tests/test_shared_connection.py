"""What takes seconds on the live site must not hold the one connection everybody is answered from (2026-12-25: the
usage candidates of each worker after a restart, up to 11 s; the follow-up question of the cleaning; old output)."""
import asyncio
import threading
import time

import pytest

from test_event_prune import kinds, s, task  # noqa: F401


def test_usage_candidates_beside_everybody_else(s, monkeypatch):  # noqa: F811
    """While it is in the middle of a statement, others read and write."""
    inside, leave, out = threading.Event(), threading.Event(), []

    def pause():
        inside.set()
        return int(leave.wait(10))

    def slow(conn, worker, today, **kw):
        assert conn._here.reader is not None        # its own: this very statement holds the lock of the shared one
        conn._here.reader.create_function("pause", 0, pause)
        return [conn.execute("SELECT pause()").fetchone()[0], worker]
    monkeypatch.setattr(s.usage_backfill, "candidates", slow)
    t = threading.Thread(target=lambda: out.append(asyncio.run(s.usage_backfill_candidates(
        s.UsageBackfillIn(worker_id="w")))))
    t.start()
    try:
        assert inside.wait(10)
        began = time.monotonic()
        s.db.run("INSERT INTO meta(key,value) VALUES('somebody','writes')")
        assert s.db.one("SELECT value FROM meta WHERE key='somebody'")["value"] == "writes"
        assert time.monotonic() - began < 2
    finally:
        leave.set()
        t.join(10)
    assert out == [{"ok": True, "candidates": [1, "w"]}]


def test_a_read_that_has_to_write_after_all(s):  # noqa: F811
    assert s.read_aside(lambda: s.db.run("INSERT INTO meta(key,value) VALUES('a','b')").rowcount) == 1


def test_real_candidates_only_read(s):  # noqa: F811
    task(s, "t_old", s.now(-3600))
    with s.db.conn.reading():       # a statement that writes would raise
        for more in ({}, {"by_request": True}, {"thread_windows": True}):
            assert s.usage_backfill.candidates(s.db.conn, "w", s.now()[:10], now_ts=s.now(), **more) == []


def test_follow_ups_and_folders_are_found_by_index(s):  # noqa: F811
    """Each finished order a cleanup asks about walked through all orders: 0.6 s in which the site did nothing else."""
    for index, sql in (
            ("tasks_previous", "SELECT 1 FROM tasks WHERE continued_from=? AND status NOT IN ('succeeded','failed','cancelled')"),
            ("tasks_previous", "SELECT DISTINCT continued_from FROM tasks WHERE continued_from IN (?,?)"),
            ("tasks_workdir", f"SELECT 1 FROM tasks WHERE workdir IN (?,?,?,?) AND status NOT IN {s.TERMINAL}"),
            ("tasks_psession", "SELECT DISTINCT psession v FROM tasks WHERE psession IN (?,?) AND status NOT IN (?,?,?)")):
        plan = " ".join(r[3] for r in s.db.conn.execute("EXPLAIN QUERY PLAN " + sql, ("a",) * sql.count("?")))
        assert index in plan and "SCAN" not in plan, plan


@pytest.mark.parametrize("age, left", [(2, 30), (5, 0)])
def test_old_output_goes_in_pieces(s, monkeypatch, age, left):  # noqa: F811
    task(s, "t_old", s.now(-age * 86400))
    monkeypatch.setattr(s, "EVENT_PRUNE_ROWS", 7)
    real, gone = s.db.run, []

    def run(sql, *args):
        cur = real(sql, *args)
        if sql.startswith("DELETE FROM events"):
            gone.append(cur.rowcount)
        return cur
    monkeypatch.setattr(s.db, "run", run)
    assert s.prune_events() == 100 - left and max(gone) == 7 and len(gone) > 10
    assert kinds(s, "t_old").count("stdout") == left and kinds(s, "t_old")[0] == "leased"
    assert s.prune_events() == 0
