"""Strict thresholds over scoped UTC days and distinct orders, including older gaps."""
import sqlite3
from contextlib import closing

from server import token_usage, usage_guard, usage_rebuild

TODAY = "2026-12-24"


def add(conn, day, task, price, *, part=0, project="p", tokens=1_000_000):
    conn.execute("""INSERT INTO task_tokens(task_id,part,day,project,tokens,orders,adapter)
        VALUES(?,?,?,?,?,?,'codex')""", (task, part, day, project, tokens, int(not part)))
    conn.execute("""INSERT INTO usage_usd(task_id,part,amount) VALUES(?,?,?)""", (task, part, price))


def warnings(conn):
    return usage_guard.read(conn, "COALESCE(project,'default') IN (?)", ["p"], TODAY)


def test_distinct_orders_1pct_and_repair(tmp_path):
    with closing(sqlite3.connect(tmp_path / "guard.db", isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        token_usage.install(conn)
        for i in range(99):
            add(conn, "2026-12-19", str(i), "10")
        add(conn, "2026-12-19", "zero", "0")
        add(conn, "2026-12-19", "hidden", None, project="elsewhere")
        add(conn, "2026-12-19", "empty", None, tokens=0)
        add(conn, "2026-12-19", "zero", None, part=1)
        assert not warnings(conn)
        add(conn, "2026-12-19", "bad", "NaN")
        assert not warnings(conn)  # posted by the ledger
        conn.execute("UPDATE usage_ledger SET posted=NULL,version=0 WHERE task_id IN ('zero','bad')")
        assert warnings(conn) == [dict(reason="missing_amount_over_1pct", day="2026-12-19", completed=101, missing=2)]
        while usage_rebuild.step(conn):
            pass
        assert not warnings(conn)
        assert conn.execute("SELECT missing FROM usage_guard_days WHERE project='p'").fetchone()[0] == 0


def test_previous_seven_calendar_days_and_strict_median(tmp_path):
    with closing(sqlite3.connect(tmp_path / "rates.db", isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        token_usage.install(conn)
        for d, value in enumerate([10, 10, 10, 10, 10, 20, 20, 2], 14):
            add(conn, f"2026-12-{d}", str(d), str(value))
        add(conn, "2026-12-21", "other", "2000", project="hidden")
        assert warnings(conn) == []  # exactly 20% is not a warning
        conn.execute("UPDATE usage_usd SET amount='1.99' WHERE task_id='21'")
        expected = [dict(reason="low_cost_per_million", day="2026-12-21", rate="1.99", median="10")]
        assert warnings(conn) == expected
        while usage_rebuild.step(conn):
            pass
        assert warnings(conn) == expected
        conn.execute("UPDATE usage_usd SET amount='10' WHERE task_id='21'")
        while usage_rebuild.step(conn):
            pass
        assert not warnings(conn)
