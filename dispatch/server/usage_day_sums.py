"""Closed days of the budget, added up once.

The first usage page after a start had to read every lease of the month again, from a cold disk. A closed day
hardly ever changes, so its decimal subtotals are kept here in the form the budget reads them. Every write that
could change one of them clears that day in the same transaction; a cleared day is added up live until the
maintenance thread (or the next start) has stored it again. So a stored day is never an old one.

Not stored are the few leases whose settlement also depends on something without such a trigger: an order that
perhaps was never taken (tasks, events), and a receipt without its short summary. Only their keys are kept and
the budget reads them live. Discounts are applied by the reader.
"""
import json
import sqlite3
import time
from datetime import date, timedelta
from decimal import localcontext

# Raise this when the stored numbers would come out differently: the settlement SQL or the aggregates in
# token_usage, usage_costs and usage_finance (tests/test_usage_day_sums.py holds their fingerprint).
VERSION = 1
KEEP_DAYS = 31        # the longest daily series on the page
LOOSE_MAX = 200       # more unsettled leases than this: the day is not worth storing yet
START_BUDGET_S = 4    # a start waits no longer than this for days that are missing, once after an upgrade

_FIELDS = {
    "task_tokens": "task_id,part,day,host,adapter,input_tokens,output_tokens,cache_read,cache_write,tokens,orders",
    "usage_usd": "task_id,part,amount,estimated_amount,incomplete,price_info,pending,reason,evidence_key,reviewed,evidence",
    "usage_cost_summary": "task_id,part,fallback_amount",
    "usage_receipt_status": "task_id,part,finance",
    "usage_ledger": "task_id,part,version,posted,adapter",
    "usage_history": "task_id,part,phase,inferred,supplement,basis",
}


def install(conn):
    """body: NULL = to be added up, '' = cannot be stored as long as nothing changes."""
    conn.execute("""CREATE TABLE IF NOT EXISTS usage_day_sums(
        day TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0, version TEXT, body TEXT) WITHOUT ROWID""")
    for table, fields in _FIELDS.items():
        names = fields.split(",")
        for event in ("INSERT", "UPDATE OF " + fields, "DELETE"):
            kind = event.split()[0]
            refs = dict(INSERT=["NEW"], DELETE=["OLD"], UPDATE=["OLD", "NEW"])[kind]
            if table == "task_tokens":
                days = ",".join(f"{r}.day" for r in refs)
            else:
                days = ",".join(f"(SELECT day FROM task_tokens WHERE task_id={r}.task_id AND part={r}.part)" for r in refs)
            when = "WHEN " + " OR ".join(f"NEW.{n} IS NOT OLD.{n}" for n in names) if kind == "UPDATE" else ""
            if kind == "INSERT" and table in ("usage_receipt_status", "usage_cost_summary"):
                # Written again with every repair (INSERT OR REPLACE), mostly unchanged.
                when = (f"WHEN NEW.{names[-1]} IS NOT (SELECT {names[-1]} FROM {table} "
                        "WHERE task_id=NEW.task_id AND part=NEW.part)")
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS day_sums_{table}_{kind}
                {"BEFORE" if kind == "INSERT" else "AFTER"} {event} ON {table} {when}
                BEGIN UPDATE usage_day_sums SET revision=revision+1,body=NULL WHERE day IN ({days}); END""")


def _version():
    from server import usage_lines
    return f"{VERSION}.{usage_lines.VERSION}"


# Everything the settlement of these rows reads beyond the tables above hangs on one of the two conditions.
_LOOSE = """(finance IS NULL OR (amount IS NULL AND tokens IS NULL AND part=0 AND orders=1 AND NULLIF(host,'') IS NULL
    AND input_tokens IS NULL AND output_tokens IS NULL AND cache_read IS NULL AND cache_write IS NULL))"""


KEYS = "((task_id,part) IN (SELECT value->>0,value->>1 FROM json_each(?)))"


def _loose(conn, day):
    from server import usage_lines
    return [list(r) for r in conn.execute(f"""SELECT task_id,part FROM (
        SELECT k.*,u.amount,COALESCE(g.posted,f.finance) AS finance FROM task_tokens k
        LEFT JOIN usage_usd u USING(task_id,part) LEFT JOIN usage_receipt_status f USING(task_id,part)
        LEFT JOIN usage_ledger g ON g.task_id=k.task_id AND g.part=k.part AND g.version={usage_lines.VERSION}
        WHERE k.day=?) WHERE {_LOOSE} LIMIT {LOOSE_MAX + 1}""", (day,))]


def _compute(conn, day, today):
    from server import token_usage
    loose = _loose(conn, day)
    if len(loose) > LOOSE_MAX:
        return ""
    with localcontext() as ctx:
        ctx.prec = 72
        rows = token_usage.budget_rows(conn, "NOT " + KEYS,
                                       [json.dumps(loose)], day, day, today)
        body = [[r["adapter"], r["cost"], json.loads(r["finance"])[:2], token_usage.budget_estimates(r["estimates"])]
                for r in rows]
    return json.dumps(dict(rows=body, loose=loose), default=str, separators=(",", ":"))


def _pending(conn, today, since):
    """The latest closed day with orders that is not stored yet."""
    day = date.fromisoformat(today)
    while (day := day - timedelta(days=1)).isoformat() >= since:
        name = day.isoformat()
        if (not conn.execute("SELECT 1 FROM usage_day_sums WHERE day=? AND version=? AND body IS NOT NULL",
                             (name, _version())).fetchone()
                and conn.execute("SELECT 1 FROM task_tokens WHERE day=? LIMIT 1", (name,)).fetchone()):
            return name


def _oldest(today):
    return (date.fromisoformat(today) - timedelta(days=KEEP_DAYS)).isoformat()


def refresh(conn, today, since=None):
    """Store one missing day. The scan holds no lock; a write in the meantime wins. False when nothing is left."""
    from server import usage_costs
    day = _pending(conn, today, since or _oldest(today))
    if day is None:
        return False
    # From here on the triggers count the changes to this day.
    if not conn.execute("SELECT 1 FROM usage_day_sums WHERE day=?", (day,)).fetchone():
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO usage_day_sums(day) VALUES(?)", (day,))
            conn.execute("DELETE FROM usage_day_sums WHERE day<?", (_oldest(today),))
    revision = conn.execute("SELECT revision FROM usage_day_sums WHERE day=?", (day,)).fetchone()
    if revision is None:
        return True
    reader = getattr(conn, "reader", conn)      # its own connection: a long read never holds the writer
    usage_costs.register(reader)
    body = _compute(reader, day, today)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE usage_day_sums SET version=?,body=? WHERE day=? AND revision=?",
                     (_version(), body, day, revision[0]))
    return True


def prepare(path, today):
    """Before the service listens: the days of this month that are missing. Nothing to do on a usual start."""
    if not path or path == ":memory:":
        return 0
    from server import usage_maintenance
    began, n = time.monotonic(), 0
    try:
        with usage_maintenance.connection(path) as conn:
            while time.monotonic() - began < START_BUDGET_S and refresh(conn, today, today[:8] + "01"):
                n += 1
    except sqlite3.Error as exc:       # the page adds the days up itself
        print(f"usage days: {type(exc).__name__}", flush=True)
    print(f"startup_timing usage_days={time.monotonic()-began:.3f} stored={n}", flush=True)
    return n


def read(conn, where, since, today):
    """{day: stored} for the closed days from `since` on; the caller adds up every other day itself."""
    # One person's or project's view, a reset display window and a standalone ledger are always added up live.
    if where != "1" or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_day_sums'").fetchone() \
            or conn.execute("SELECT 1 FROM temp.sqlite_master WHERE name='task_tokens'").fetchone():
        return {}
    return {r[0]: json.loads(r[1]) for r in conn.execute("""SELECT day,body FROM usage_day_sums
        WHERE day>=? AND day<? AND version=? AND body>''""", (since, today, _version()))}
