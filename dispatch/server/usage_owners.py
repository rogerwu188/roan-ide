"""Which worker a metered part belongs to, and whether that worker still has something to look up for it.

usage_backfill.candidates used to walk every open part of the site for each worker that asked, and read the lease
events of each one to see whose it was (2026-12-25: up to 11 s per question, every 30 minutes, for every worker).
usage_part_worker keeps the answer, one small row per task_tokens row:
  worker_id  the holder of the lease this part was settled from; '' nobody can be asked; NULL not looked up yet
  open       1 while any kind of question (by request, by thread, a first or a repeated one) can still offer it
  later      set when the only thing left is a repeat that must not come before this time
  gap        why there is no amount (usage_usd.reason); NULL for a priced part
  todo       1 while price_refresh has never reviewed a part without a complete price
Triggers keep day / open / later right in the transaction that changes them, whoever writes. They only ever decide
which rows are looked at: candidates() checks each row against the full rules again before it offers anything.
Parts settled before this table existed are entered in the background (fill); until then the old search answers.
"""
import sqlite3

VERSION = 1     # raise it when a rule in _OPEN or the triggers change: the table is then made anew
FILL_BATCH = 16
FINAL = "('priced','unquoted','usage_mismatch','model_conflict','no_execution','kept')"

# The rules of usage_backfill.candidates with every option switched on and no regard to the clock.
_REPEAT = f"(COALESCE(b.attempts,0)<{{attempts}} AND COALESCE(b.state,'') NOT IN {FINAL})"
_NOW = """((((u.reason='no_context' AND b.state='unquoted') OR (u.reason='usage_mismatch' AND b.state='usage_mismatch'))
        AND tr.task_id IS NULL)
    OR (k.adapter='codex' AND u.amount IS NULL AND (k.tokens>0 OR u.reason='no_usage') AND tr.task_id IS NULL)
    OR rr.task_id IS NULL)"""
_WANTED = """k.adapter IN ('claude_code','codex') AND (
    (u.incomplete=1 AND u.reason IN ('no_usage','usage_mismatch','no_context','no_model'))
    OR (k.tokens>0 AND f.needs_requests=1 AND rr.task_id IS NULL))"""
_FIELDS = "day,open,later,gap,todo"
_STATE = f"""SELECT k.day,
        COALESCE({_WANTED} AND ({_REPEAT} OR {_NOW}),0),
        CASE WHEN {_NOW} THEN NULL ELSE b.last_at END,
        CASE WHEN u.amount IS NULL THEN u.reason END,
        COALESCE(u.reviewed,0)=0 AND (u.amount IS NULL OR u.incomplete=1)
    FROM task_tokens k LEFT JOIN usage_usd u ON u.task_id=k.task_id AND u.part=k.part
    LEFT JOIN usage_backfill b ON b.task_id=k.task_id AND b.part=k.part
    LEFT JOIN usage_receipt_status f ON f.task_id=k.task_id AND f.part=k.part
    LEFT JOIN usage_request_review rr ON rr.task_id=k.task_id AND rr.part=k.part
    LEFT JOIN usage_thread_review tr ON tr.task_id=k.task_id AND tr.part=k.part"""

_WATCHED = (("usage_usd", "INSERT"), ("usage_usd", "UPDATE OF incomplete,reason,amount,reviewed"), ("usage_usd", "DELETE"),
            ("task_tokens", "UPDATE OF day,tokens"),
            ("usage_receipt_status", "INSERT"), ("usage_receipt_status", "UPDATE"), ("usage_receipt_status", "DELETE"),
            ("usage_backfill", "INSERT"), ("usage_backfill", "UPDATE"), ("usage_backfill", "DELETE"),
            ("usage_request_review", "INSERT"), ("usage_request_review", "DELETE"),
            ("usage_thread_review", "INSERT"), ("usage_thread_review", "DELETE"))


def _refresh(row, attempts):
    return (f"UPDATE usage_part_worker SET ({_FIELDS})=({_STATE.format(attempts=attempts)} "
            f"WHERE k.task_id={row}.task_id AND k.part={row}.part) "
            f"WHERE task_id={row}.task_id AND part={row}.part")


def install(conn, attempts):
    """Small statements only: what is already there is entered by fill()."""
    conn.execute("""CREATE TABLE IF NOT EXISTS usage_part_worker(
        task_id TEXT, part INTEGER, worker_id TEXT, day TEXT, open INTEGER, later TEXT,
        gap TEXT, todo INTEGER,
        PRIMARY KEY(task_id,part)) WITHOUT ROWID""")
    # All that is read to pass over a row. NULL (not looked up yet) sorts first and is found the same way.
    conn.execute("""CREATE INDEX IF NOT EXISTS usage_part_open ON usage_part_worker(worker_id,day,task_id,part,later)
                    WHERE open=1""")
    conn.execute("""CREATE INDEX IF NOT EXISTS usage_part_gap ON usage_part_worker(gap,task_id,part)
                    WHERE gap IS NOT NULL""")
    conn.execute("CREATE INDEX IF NOT EXISTS usage_part_todo ON usage_part_worker(task_id,part) WHERE todo=1")
    conn.execute("""CREATE TABLE IF NOT EXISTS usage_owner_pass(
        id INTEGER PRIMARY KEY, version INTEGER, cursor INTEGER, ceiling INTEGER)""")
    names = [f"part_worker_{table}_{event.split()[0]}" for table, event in _WATCHED]
    names += ["part_worker_new", "part_worker_gone", "part_worker_adapter", "part_worker_lease"]
    seen = conn.execute("SELECT version FROM usage_owner_pass WHERE id=1").fetchone()
    stamp = VERSION * 1000 + attempts
    if seen and seen[0] != stamp:
        for name in names:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    for name, (table, event) in zip(names, _WATCHED):
        row = "OLD" if event == "DELETE" else "NEW"
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON {table} "
                     f"BEGIN {_refresh(row, attempts)}; END")
    conn.execute(f"""CREATE TRIGGER IF NOT EXISTS part_worker_new AFTER INSERT ON task_tokens
        WHEN NEW.task_id IS NOT NULL AND NEW.part IS NOT NULL BEGIN
            DELETE FROM usage_part_worker WHERE task_id=NEW.task_id AND part=NEW.part;
            INSERT INTO usage_part_worker(task_id,part) VALUES(NEW.task_id,NEW.part);
            {_refresh("NEW", attempts)}; END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS part_worker_gone AFTER DELETE ON task_tokens
        BEGIN DELETE FROM usage_part_worker WHERE task_id=OLD.task_id AND part=OLD.part; END""")
    # What the holder was worked out from has changed: look again.
    conn.execute(f"""CREATE TRIGGER IF NOT EXISTS part_worker_adapter AFTER UPDATE OF adapter ON task_tokens
        BEGIN {_refresh("NEW", attempts)};
              UPDATE usage_part_worker SET worker_id=NULL WHERE task_id=NEW.task_id AND part=NEW.part; END""")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        conn.execute("""CREATE TRIGGER IF NOT EXISTS part_worker_lease AFTER UPDATE OF payload ON events
            WHEN NEW.kind='leased' AND NEW.payload IS NOT OLD.payload
            BEGIN UPDATE usage_part_worker SET worker_id=NULL WHERE task_id=NEW.task_id; END""")
    if not seen or seen[0] != stamp:
        conn.execute("""INSERT OR REPLACE INTO usage_owner_pass
            SELECT 1,?,0,COALESCE(MAX(rowid),0) FROM task_tokens""", (stamp,))


def ready(conn):
    """Every part of the site is in the table (its holder may still be NULL)."""
    try:
        row = conn.execute("SELECT cursor>=ceiling FROM usage_owner_pass WHERE id=1").fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            return False    # a ledger on its own
        raise
    return bool(row and row[0])


def gaps(conn, reason):
    """(FROM, condition, order) for the parts without an amount for one reason, in order of task and part. The ledger
    keeps reason behind the whole receipt, so a search there reads every receipt of the site. Ask whether a part was
    reviewed already by `order`: then that is settled in the index, before its receipt is read."""
    if ready(conn):
        return ("""usage_part_worker p INDEXED BY usage_part_gap CROSS JOIN usage_usd u USING(task_id,part)
                CROSS JOIN task_tokens k USING(task_id,part)""", f"p.gap='{reason}' AND u.reason='{reason}'", "p")
    return "usage_usd u JOIN task_tokens k USING(task_id,part)", f"u.reason='{reason}'", "u"


def _holders(conn, task_id, rows):
    """[(worker or '', task, part)] for [(part, adapter)], by the very function the offer is checked with."""
    from server import usage_backfill
    parts = usage_backfill.leases(conn, dict(id=task_id))
    out = []
    for part, adapter in rows:
        lease, worker, used = parts[part] if type(part) is int and 0 <= part < len(parts) else (None, None, None)
        out.append((worker if type(lease) is int and used == adapter else "", task_id, part))
    return out


def assign(conn, task_id):
    """At settlement, in its transaction, once all parts of the order are written."""
    rows = [tuple(r) for r in conn.execute("SELECT part,adapter FROM task_tokens WHERE task_id=?", (task_id,)).fetchall()]
    for values in _holders(conn, task_id, rows):
        conn.execute("UPDATE usage_part_worker SET worker_id=? WHERE task_id=? AND part=?", values)


def _publish(conn, holders, attempts, cursor=None, end=None):
    """The events were read before the write lock is taken. A holder that is known already stays."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if cursor is None or conn.execute("UPDATE usage_owner_pass SET cursor=? WHERE id=1 AND cursor=?",
                                          (end, cursor)).rowcount:
            for worker, task, part in holders:
                if cursor is not None:
                    conn.execute("INSERT OR IGNORE INTO usage_part_worker(task_id,part) VALUES(?,?)", (task, part))
                    conn.execute(f"""UPDATE usage_part_worker SET ({_FIELDS})=({_STATE.format(attempts=attempts)}
                        WHERE k.task_id=?1 AND k.part=?2) WHERE task_id=?1 AND part=?2""", (task, part))
                conn.execute("""UPDATE usage_part_worker SET worker_id=?
                                WHERE task_id=? AND part=? AND worker_id IS NULL""", (worker, task, part))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _grouped(conn, rows, attempts):
    tasks = {}
    for task, part, adapter in rows:
        if task is not None and part is not None:
            tasks.setdefault(task, []).append((part, adapter))
            # Read again under the write lock; by then it is in memory.
            conn.execute(f"{_STATE.format(attempts=attempts)} WHERE k.task_id=? AND k.part=?", (task, part)).fetchone()
    return [holder for task, parts in tasks.items() for holder in _holders(conn, task, parts)]


def fill(conn, stop, attempts):
    """Background: parts settled before the table existed, then parts whose holder has to be looked up (again), such
    as those an older version of the server settled in between. Stops anywhere and goes on from there."""
    while not stop.is_set():
        state = conn.execute("SELECT cursor,ceiling FROM usage_owner_pass WHERE id=1").fetchone()
        if not state or state[0] >= state[1]:
            break
        rows = conn.execute("""SELECT rowid,task_id,part,adapter FROM task_tokens WHERE rowid>? AND rowid<=?
                               ORDER BY rowid LIMIT ?""", (state[0], state[1], FILL_BATCH)).fetchall()
        end = rows[-1][0] if len(rows) == FILL_BATCH else state[1]
        _publish(conn, _grouped(conn, [tuple(r)[1:] for r in rows], attempts), attempts, state[0], end)
        stop.wait(0.02)
    while not stop.is_set():
        rows = conn.execute("""SELECT p.task_id,p.part,k.adapter FROM usage_part_worker p INDEXED BY usage_part_open
            CROSS JOIN task_tokens k USING(task_id,part)
            WHERE p.open=1 AND p.worker_id IS NULL LIMIT ?""", (FILL_BATCH,)).fetchall()
        if not rows:
            return
        _publish(conn, _grouped(conn, [tuple(r) for r in rows], attempts), attempts)
        stop.wait(0.02)
