"""Small, restartable WAL batches for the reconciliation projection."""
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone
from decimal import localcontext

from server import (background, usage_day_sums, usage_estimates, usage_guard, usage_history, usage_lines, usage_maintenance,
                    usage_receipts)

_LOG = logging.getLogger(__name__)
BATCH = 16
# Bound application startup I/O as well as time spent holding the writer.


def install(conn):
    # Only small keys are copied on upgrade. Receipt processing runs after startup.
    conn.executescript(usage_history.SCHEMA + usage_guard.SCHEMA + """
        CREATE TABLE IF NOT EXISTS usage_jobs(name TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS usage_rebuild(
            id INTEGER PRIMARY KEY, ceiling INTEGER, cursor INTEGER, total INTEGER, gathered INTEGER, ready INTEGER);
        CREATE INDEX IF NOT EXISTS usage_history_dependent ON usage_history(day,task_id,part)
            WHERE supplement IS NOT NULL OR account IS NULL OR executed IS NULL;
        CREATE TABLE IF NOT EXISTS usage_revisit(
            day TEXT PRIMARY KEY, last_id TEXT DEFAULT '', last_part INTEGER DEFAULT -1, revision INTEGER DEFAULT 0
        ) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS usage_history_late AFTER UPDATE OF phase ON usage_history
        WHEN OLD.phase=0 AND NEW.phase=1 AND NEW.day IS NOT NULL
        BEGIN
            INSERT INTO usage_revisit(day) VALUES(NEW.day)
                ON CONFLICT(day) DO UPDATE SET last_id='',last_part=-1,revision=revision+1;
        END;
        CREATE TRIGGER IF NOT EXISTS usage_history_forget AFTER DELETE ON task_tokens
        BEGIN DELETE FROM usage_history WHERE task_id=OLD.task_id AND part=OLD.part; END;
    """)
    # Seed the pass before line installation, which may leave an implicit
    # DML transaction open on plain sqlite3 migration connections.
    usage_receipts.install(conn)
    usage_lines.install(conn)
    conn.executescript(usage_guard.LEDGER)
    # New receipts and session repairs invalidate the derived balance in the
    # same commit. No history search or pricing work in the settlement path.
    for table, event in (
        ("task_tokens", "INSERT"),
        ("task_tokens", "UPDATE OF day,host,adapter,account,tokens,input_tokens,output_tokens,cache_read,cache_write"),
        ("usage_usd", "INSERT"),
        ("usage_usd", "UPDATE OF evidence,amount,estimated_amount,incomplete,reason,price_info"),
        ("usage_usd", "DELETE"),
    ):
        ref = "OLD" if event == "DELETE" else "NEW"
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS usage_dirty_{table}_{event.split()[0]}
            AFTER {event} ON {table} WHEN EXISTS (SELECT 1 FROM usage_rebuild)
                AND EXISTS (SELECT 1 FROM task_tokens WHERE task_id={ref}.task_id AND part={ref}.part)
            BEGIN
                INSERT INTO usage_history(task_id,part) VALUES({ref}.task_id,{ref}.part)
                ON CONFLICT(task_id,part) DO UPDATE SET phase=0,revision=revision+1;
            END""")


def history_percent(conn):
    state = conn.execute("SELECT total,gathered,ready FROM usage_rebuild WHERE id=1").fetchone()
    if not state:
        return 0
    total, gathered, ready = state
    if total is None:
        return 0
    pending = conn.execute("SELECT COUNT(*) FROM usage_history WHERE phase<2").fetchone()[0]
    if ready and not pending:
        return 100
    return max(0, min(99, (2 * gathered - pending) * 50 // max(1, total)))


def progress(conn):
    history = history_percent(conn)
    if history == 0:
        return 0
    remaining = usage_lines.backlog(conn)
    jobs = conn.execute("SELECT COUNT(*) FROM usage_jobs").fetchone()[0]
    finishing = any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                    for table in ("usage_guard_due", "usage_revisit", "usage_runs_cursor"))
    receipts = usage_receipts.progress(conn)
    if history == receipts == 100 and not remaining and not jobs and not finishing:
        return 100
    count = conn.execute("SELECT count(*) FROM usage_ledger").fetchone()[0]
    # 40% history, 15% receipt recovery, 40% lines, 5% dependent rollups.
    return min(99, history * 40 // 100 + receipts * 15 // 100 + (count - remaining) * 40 // max(1, count)
               + max(0, 4 - jobs) + int(not finishing))


_LEDGER = """k.*,u.amount,u.estimated_amount,u.incomplete,u.reason,u.evidence,u.price_info"""


def _facts(history, row):
    try:
        return history.observe(row)
    except (TypeError, ValueError, RecursionError, KeyError):
        # A malformed report must not prevent an estimate from the ledger.
        return row["host"], row["day"], row["adapter"], None, usage_history.known_account(row["account"])


def _project(history, pricing, row):
    try:
        adapter, account, model, basis = history.infer(row)
        estimate = pricing.estimate(row, adapter, model, basis)
        return adapter, account, str(estimate) if estimate else None, json.dumps(basis) if basis else None
    except (TypeError, ValueError, RecursionError, KeyError, ArithmeticError):
        # Keep the reason and order visible. Never log task material.
        _LOG.warning("Malformed usage settlement during estimation")
        return None, None, None, None


_FIELDS = "inferred=?,channel_account=?,supplement=?,basis=?"
_READ = f"""SELECT h.phase,h.revision,h.host AS machine,h.executed,h.reported,
    h.account AS recorded_account,{_LEDGER} FROM usage_history h"""
_JOIN = """CROSS JOIN task_tokens k USING(task_id,part) LEFT JOIN usage_usd u USING(task_id,part)"""


def _revisit(conn, history, size):
    """A late settlement can change a same-day default, channel or mean.
    Keep the previous result visible until its replacement is ready."""
    todo = conn.execute("SELECT * FROM usage_revisit ORDER BY day LIMIT 1").fetchone()
    if not todo:
        return False
    rows = conn.execute(f"""{_READ} INDEXED BY usage_history_dependent {_JOIN}
        WHERE h.day=? AND (h.task_id,h.part)>(?,?) AND phase=2
        AND (supplement IS NOT NULL OR h.account IS NULL OR executed IS NULL)
        ORDER BY h.task_id,h.part LIMIT ?""", (*tuple(todo)[:3], size)).fetchall()
    pricing = usage_estimates.Pricing(conn)
    with localcontext() as ctx:
        ctx.prec = 48
        values = [(*_project(history, pricing, r), r["task_id"], r["part"], r["revision"]) for r in rows]
    match = "WHERE day=? AND last_id=? AND last_part=? AND revision=?"
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if len(rows) < size:
            claimed = conn.execute(f"DELETE FROM usage_revisit {match}", tuple(todo))
        else:
            claimed = conn.execute(f"UPDATE usage_revisit SET last_id=?,last_part=? {match}",
                                   (rows[-1]["task_id"], rows[-1]["part"], *todo))
        if claimed.rowcount:
            conn.executemany(f"""UPDATE usage_history SET {_FIELDS},phase=2
                WHERE task_id=? AND part=? AND revision=? AND phase=2""", values)
    return True


def step(conn, size=BATCH):
    """Compute off-lock. Atomically publish one batch and its cursor, or neither.
    Concurrent workers can read the same batch but only one can advance it."""
    state = conn.execute("SELECT * FROM usage_rebuild WHERE id=1").fetchone()
    if not state:
        # Capture the high water mark and activate the change triggers atomically.
        conn.execute("""INSERT OR IGNORE INTO usage_rebuild
            SELECT 1,COALESCE(MAX(rowid),0),0,NULL,0,0 FROM task_tokens""")
        state = conn.execute("SELECT * FROM usage_rebuild WHERE id=1").fetchone()
    if state["total"] is None:
        total = conn.execute("SELECT COUNT(*) FROM task_tokens WHERE rowid<=?", (state["ceiling"],)).fetchone()[0]
        conn.execute("UPDATE usage_rebuild SET total=? WHERE id=1 AND total IS NULL", (total,))
        return True
    if usage_receipts.step(conn, size):
        return True
    history = usage_history.History(conn)
    cursor, ceiling = state["cursor"], state["ceiling"]
    if cursor < ceiling:
        rows = conn.execute(f"""SELECT k.rowid AS rid,{_LEDGER} FROM task_tokens k
            LEFT JOIN usage_usd u USING(task_id,part)
            WHERE k.rowid>? AND k.rowid<=? ORDER BY k.rowid LIMIT ?""", (cursor, ceiling, size)).fetchall()
        values = [(r["task_id"], r["part"], *_facts(history, r)) for r in rows]
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("""UPDATE usage_rebuild SET cursor=?,gathered=gathered+?
                    WHERE id=1 AND cursor=?""", (rows[-1]["rid"] if rows else ceiling, len(rows), cursor)).rowcount:
                conn.executemany("""INSERT OR IGNORE INTO usage_history
                    (task_id,part,phase,host,day,executed,reported,account) VALUES(?,?,1,?,?,?,?,?)""", values)
        return True

    rows = conn.execute(f"""{_READ} INDEXED BY usage_history_work {_JOIN}
        WHERE h.phase<2 ORDER BY h.phase,h.task_id,h.part LIMIT ?""", (size,)).fetchall()
    if not rows:
        if (_revisit(conn, history, size) or usage_lines.batch(conn, conn, min(size, 8))
                or usage_lines.runs_batch(conn, conn, min(24, size * 2)) or usage_guard.refresh(conn)
                or usage_day_sums.refresh(conn, datetime.now(timezone.utc).date().isoformat())):
            return True
        if not state["ready"]:
            conn.execute("UPDATE usage_rebuild SET ready=1 WHERE id=1")
        return False
    phase = rows[0]["phase"]
    pricing = usage_estimates.Pricing(conn)
    with localcontext() as ctx:
        ctx.prec = 48
        values = []
        for row in rows:
            if row["phase"] != phase:
                break
            data = _facts(history, row) if phase == 0 else _project(history, pricing, row)
            values.append((*data, row["task_id"], row["part"], row["revision"]))
    fields = ("host=?,day=?,executed=?,reported=?,account=?" if phase == 0
              else _FIELDS)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(f"""UPDATE usage_history SET {fields},phase={phase + 1}
            WHERE task_id=? AND part=? AND revision=? AND phase={phase}""", values)
    return True


def start(path, stop):
    def run():
        background.lower_priority()
        while not stop.is_set():
            try:
                with usage_maintenance.connection(path) as conn:
                    while not stop.is_set():
                        began = time.monotonic()
                        busy = step(conn)
                        # Rest as long as the batch took. Requests share this interpreter and disk.
                        stop.wait(max(0.01, min(0.5, time.monotonic() - began)) if busy else 3)
            except sqlite3.Error as exc:
                _LOG.warning("Usage rebuild will retry (%s)", type(exc).__name__)
                stop.wait(3)

    if path and path != ":memory:":
        threading.Thread(target=run, name="usage-rebuild", daemon=True).start()
