"""Admin reconciliation checks. Keep closed-day scans off the overview request."""
import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, localcontext
from itertools import groupby
from statistics import median

from server import site_reset, usage_estimates

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_guard_due(day TEXT PRIMARY KEY, revision INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_guard_days(
    day TEXT,project TEXT,orders INTEGER,missing INTEGER,tokens INTEGER,usd TEXT,
    PRIMARY KEY(day,project)) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS usage_guard_changed AFTER UPDATE OF phase ON usage_history
WHEN NEW.phase=2 AND NEW.day IS NOT NULL
BEGIN
    INSERT INTO usage_guard_due VALUES(NEW.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1;
END;
CREATE TRIGGER IF NOT EXISTS usage_guard_removed AFTER DELETE ON task_tokens WHEN OLD.day IS NOT NULL
BEGIN
    INSERT INTO usage_guard_due VALUES(OLD.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1;
END;
"""
# The ledger is created after the tables above.
LEDGER = """
CREATE TRIGGER IF NOT EXISTS usage_guard_posted AFTER UPDATE OF posted ON usage_ledger
WHEN NEW.posted IS NOT OLD.posted AND NEW.day IS NOT NULL AND EXISTS (SELECT 1 FROM usage_rebuild)
BEGIN
    INSERT INTO usage_guard_due VALUES(NEW.day,1) ON CONFLICT(day) DO UPDATE SET revision=revision+1;
END;
"""
# The caller's scope uses bare column names, so the ledger is not joined.
POSTED = "(SELECT l.posted FROM main.usage_ledger l WHERE l.task_id=k.task_id AND l.part=k.part)"


def posted(raw):
    """The amount in the ledger, or None while any of the row is still open."""
    value = json.loads(raw)[0] if raw else None
    return None if value is None else Decimal(value)


def _scan(conn, where, args, day):
    # One missed attempt can otherwise hide behind a successful paid retry.
    rows = conn.execute(f"""SELECT k.task_id,COALESCE(k.project,'default'),k.tokens,
            {POSTED},u.amount,u.estimated_amount,h.supplement
        FROM task_tokens k LEFT JOIN usage_usd u USING(task_id,part)
        LEFT JOIN usage_history h ON h.task_id=k.task_id AND h.part=k.part AND h.phase=2
        WHERE k.day=? AND k.tokens>0 AND {where} ORDER BY k.task_id""", (day, *args))
    totals = defaultdict(lambda: [0, 0, 0, Decimal(0)])
    for _, parts in groupby(rows, key=lambda r: r[0]):
        missing = False
        for _, project, tokens, entry, *values in parts:
            amount = sum(usage_estimates.positive(v) or 0 for v in values)
            if not amount:
                entry = posted(entry)
                missing |= entry is None
                amount = entry or 0
            total = totals[project]
            total[2] += tokens
            total[3] += amount
        total[0] += 1
        total[1] += int(missing)
    return totals


def refresh(conn):
    """Recompute one dirty UTC day outside the short transaction that replaces it."""
    todo = conn.execute("SELECT day,revision FROM usage_guard_due ORDER BY day DESC LIMIT 1").fetchone()
    if not todo:
        return False
    day = todo[0]
    with localcontext() as ctx:
        ctx.prec = 72
        totals = _scan(conn, "1", (), day)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("DELETE FROM usage_guard_due WHERE day=? AND revision=?", tuple(todo)).rowcount:
            conn.execute("DELETE FROM usage_guard_days WHERE day=?", (day,))
            conn.executemany("INSERT INTO usage_guard_days VALUES(?,?,?,?,?,?)", [
                (day, project, orders, missing, tokens, str(usd))
                for project, (orders, missing, tokens, usd) in totals.items()])
    return True


def _days(conn, where, args, today):
    # Today's settlements are live. Until the first worker starts (including a
    # standalone ledger), use the same computation for the historical dates.
    if conn.execute("SELECT 1 FROM usage_rebuild").fetchone():
        for row in conn.execute(f"""SELECT day,orders,missing,tokens,usd FROM usage_guard_days
                WHERE day<? AND {where}""", (today, *args)):
            yield row
        days = site_reset.guard_days(conn, today)
    else:
        days = [r[0] for r in conn.execute(f"""SELECT DISTINCT day FROM task_tokens
            WHERE day<=? AND {where}""", (today, *args))]
    for day in days:
        for values in _scan(conn, where, args, day).values():
            yield day, *values


def read(conn, where, args, today):
    with localcontext() as ctx:
        ctx.prec = 72
        days = defaultdict(lambda: [0, 0, 0, Decimal(0)])
        for day, orders, missing, tokens, usd in _days(conn, where, args, today):
            try:
                stamp = date.fromisoformat(day)
            except (ValueError, TypeError):
                continue
            totals = days[stamp]
            totals[0] += orders
            totals[1] += missing
            totals[2] += tokens
            totals[3] += Decimal(usd)
        warnings, rates = [], {}
        for stamp, (orders, missing, tokens, usd) in sorted(days.items()):
            day = stamp.isoformat()
            if missing * 100 > orders:
                warnings.append(dict(reason="missing_amount_over_1pct", day=day, completed=orders, missing=missing))
            rate = rates[stamp] = usd * 10**6 / tokens
            previous = [rates[d] for i in range(1, 8) if (d := stamp - timedelta(days=i)) in rates]
            if previous and (baseline := median(previous)) > rate * 5:
                warnings.append(dict(reason="low_cost_per_million", day=day,
                                     rate=str(rate), median=str(baseline)))
        return warnings[::-1]
