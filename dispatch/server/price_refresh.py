"""Daily UTC prices and coalesced same-day checks, outside the request loop."""
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone

from common import config
from server import background, token_usage, usage_costs, usage_maintenance, usage_owners

# First try at startup/midnight. Only unobserved sources are fetched on retries.
BACKOFF = (60, 300, 1800, 7200, 21600)


def catalog(conn, day):
    prices = usage_costs.official_prices
    if prices is None:
        return dict(as_of=None, sources=[], status="unavailable")
    if hasattr(prices, "catalog"):
        row = conn.execute("SELECT attempts FROM usage_refresh_attempts WHERE day=?", (day,)).fetchone()
        return prices.catalog(conn, day, exhausted=bool(row and row[0] > len(BACKOFF)))


def refresh_once(conn, day, stop=None):
    prices = usage_costs.official_prices
    if prices is None or config.standalone():
        return
    prices.init_prices(conn)
    # The legacy single-source provider has no cancellable batch.
    options = {"stop": stop} if stop is not None and hasattr(prices, "rechecks_due") else {}
    if hasattr(prices, "rechecks_due") and prices.rechecks_due(conn, day):
        prices.refresh_prices(conn, day, recheck_only=True, **options)
    if stop is not None and stop.is_set():
        return
    # The legacy day flag was written BEFORE the fetch. Trust snapshots instead.
    live = catalog(conn, day)
    if live and live["status"] == "ready":
        conn.execute("INSERT OR IGNORE INTO usage_refresh_days(day) VALUES(?)", (day,))
        conn.commit()
        return
    if not live and conn.execute("SELECT 1 FROM usage_refresh_days WHERE day=?", (day,)).fetchone():
        return
    now = int(time.time())
    if live:
        conn.execute("DELETE FROM usage_refresh_days WHERE day=?", (day,))
    # A persisted retry deadline also fences concurrent startups and survives a crash.
    claimed = conn.execute("""INSERT INTO usage_refresh_attempts VALUES(?,1,?)
        ON CONFLICT(day) DO UPDATE SET attempts=attempts+1,next_try=excluded.next_try
        WHERE attempts<=? AND next_try<=?""", (day, now + 300, len(BACKOFF), now)).rowcount
    conn.commit()
    if claimed:
        try:
            prices.refresh_prices(conn, day, **options)
            conn.commit()
            if not live or catalog(conn, day)["status"] == "ready":
                conn.execute("INSERT OR IGNORE INTO usage_refresh_days(day) VALUES(?)", (day,))
                conn.commit()
                return
        except Exception as exc:
            conn.rollback()
            print(f"price refresh failed: {type(exc).__name__}", flush=True)
    attempts, deadline = conn.execute("SELECT attempts,next_try FROM usage_refresh_attempts WHERE day=?",
                                      (day,)).fetchone()
    if attempts <= len(BACKOFF):
        if claimed:
            deadline = int(time.time()) + BACKOFF[attempts - 1]
            conn.execute("UPDATE usage_refresh_attempts SET next_try=? WHERE day=?", (deadline, day))
            conn.commit()
        return deadline


def _task(conn, task_id, columns, *, result=False):
    fields = ["run_models", "leased_at"]
    if result:
        fields.append("result")
    extra = ",".join(k if k in columns else f"NULL AS {k}" for k in fields)
    return conn.execute(f"""SELECT id,worker_id,adapter,finished_at,{extra} FROM tasks
        WHERE id=? AND kind='run' AND finished_at IS NOT NULL""", (task_id,)).fetchone()


_LEDGER = """k.*,u.task_id AS present,u.evidence,u.amount,u.incomplete,u.price_info,
             u.reason,u.pending,u.evidence_key,u.reviewed,u.estimated_amount"""


def _reprice(conn, row, evidence, task, *, refreshed=None):
    """One validation gate for both recovery paths. Preserve confirmed money on conflict."""
    key = row["task_id"], row["part"]
    try:
        reason = usage_costs.evidence_issue(row, evidence, task)
        if not reason:
            usage_costs.save_evidence(conn, *key, evidence, refreshed=refreshed, key=row["evidence_key"],
                                      previous=row)
            return
    except (ValueError, TypeError, KeyError, ArithmeticError):
        reason = "other"
    if row["reviewed"] and not row["pending"] and row["incomplete"] and row["reason"] == reason:
        return
    from server import usage_lines
    usage_lines.reclassify(conn, *key, """UPDATE usage_usd SET pending=0,reviewed=1,
        incomplete=CASE WHEN amount IS NULL THEN 1 ELSE incomplete END,
        reason=CASE WHEN amount IS NULL OR incomplete=1 THEN ? ELSE reason END
        WHERE task_id=? AND part=? AND evidence IS ? AND amount IS ? AND evidence_key IS ?""",
        (reason, *key, row["evidence"], row["amount"], row["evidence_key"]), reason)


def retry_pending(conn, stop, day):
    from server import entry_usage
    entry_usage.reprice(conn, stop)
    # Retry compact quote evidence first. Only empty older projections
    # need reconstruction from their original lease.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    last = ("", -1)
    while not stop.is_set():
        # Seek only outstanding projections across all usage days. A closed
        # day may already be reviewed and have lost its old pending flag.
        batch = conn.execute(f"""SELECT {_LEDGER} FROM usage_usd u INDEXED BY usage_quote_retry
            JOIN task_tokens k USING(task_id,part)
            WHERE ({usage_costs.RETRYABLE}) AND k.adapter IN ('codex','claude_code','gemini')
              AND (u.task_id,u.part)>(?,?) ORDER BY u.task_id,u.part LIMIT 12""", last).fetchall()
        if not batch:
            return
        for row in batch:
            if stop.is_set():
                return
            last = row["task_id"], row["part"]
            if (row["reason"] in ("usage_mismatch", "no_model") and row["reviewed"]
                    and row["amount"] is None and row["evidence_key"] and not row["pending"]):
                # A session contradicting the ledger cannot be fixed by a price refresh.
                decision = conn.execute("SELECT state FROM usage_backfill WHERE task_id=? AND part=?", last).fetchone()
                if decision and decision[0] in ("checked_mismatch", "model_conflict"):
                    continue
            evidence = token_usage.parse(row["evidence"])
            if row["amount"] is None and not evidence.get("unsplit") and (not evidence.get("entries") or
                    (not row["reviewed"] and row["reason"] == "no_context" and row["adapter"] == "codex")):
                _review(conn, last[0], columns, only=last[1])
                continue
            task = _task(conn, last[0], columns) if row["evidence_key"] is None else None
            _reprice(conn, row, evidence, task, refreshed=day)


def estimate_unlinked(conn, stop, columns):
    """An old run without a session binding cannot be offered a usable file.
    Reversible estimates never occupy the frozen amount column."""
    if "session_key" not in columns:
        return
    last = ("", -1)
    while not stop.is_set():
        rows = conn.execute(f"""SELECT {_LEDGER} FROM usage_usd u INDEXED BY usage_quote_retry
            JOIN task_tokens k USING(task_id,part) JOIN tasks t ON t.id=k.task_id
            WHERE ({usage_costs.RETRYABLE}) AND u.reason='no_context' AND k.adapter='codex'
              AND u.estimated_amount IS NULL AND u.evidence_key IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM task_resume r WHERE r.task_id=k.task_id AND r.native_session_id IS NOT NULL)
              AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.session_key=t.session_key
                              AND s.native_session_id IS NOT NULL)
              AND (u.task_id,u.part)>(?,?) ORDER BY u.task_id,u.part LIMIT 12""", last).fetchall()
        if not rows:
            return
        for row in rows:
            if stop.is_set():
                return
            last = row["task_id"], row["part"]
            evidence = token_usage.parse(row["evidence"])
            if evidence.get("incomplete") is False:
                evidence["context_unavailable"] = True
                _reprice(conn, row, evidence, None)


def _retained(conn, task, row, meter, turns):
    """Only for a final lease with no surviving usage stream or recorded delivery gap."""
    if (row["adapter"] not in ("codex", "claude_code")
            or meter.entries or meter.requests or meter.incomplete or meter.headers or row["evidence_key"]
            or not row["orders"] or (meter.lease and meter.worker != task["worker_id"])):
        return False
    if conn.execute("""SELECT 1 FROM events WHERE task_id=? AND id>? AND
            (kind IN ('requeued','lease_returned') OR (kind='stdout' AND
             CASE WHEN json_valid(payload) THEN json_extract(payload,'$.type') END
               IN ('turn.completed','response.completed','result'))) LIMIT 1""",
            (task["id"], meter.lease or 0)).fetchone():
        return False
    result = token_usage.parse(task["result"])
    if isinstance(result.get("result"), dict) and "usage" not in result:
        result = result["result"]
    if turns or "usage" in result:
        if row["adapter"] != "codex" or result.get("type") != "turn.completed" or len(turns) != 1:
            return False
    else:
        result = None
    meter.reason = usage_costs.retained_ledger(task, row, meter, result)
    return True


def _historical_task(conn, task_id, columns, *, only=None, rerun=False):
    stored = conn.execute(f"""SELECT {_LEDGER} FROM task_tokens k
        LEFT JOIN usage_usd u USING(task_id,part) WHERE k.task_id=? ORDER BY part""", (task_id,)).fetchall()
    task = _task(conn, task_id, columns)
    meters, parts = [], None
    for row in stored:
        adapter, i = row["adapter"], row["part"]
        if (adapter not in usage_costs.BUCKETS or type(i) is not int
                or (only is not None and i != only) or (only is None and row["reviewed"])
                or (row["amount"] is not None and not row["incomplete"])):
            continue
        old = token_usage.parse(row["evidence"])
        if old.get("source") == "thread_delta":
            continue  # a new request receipt must prove the tier before pricing
        refine = (adapter == "codex" and row["reason"] == "no_context" and row["amount"] is None
                  and old.get("entries") and not old.get("incomplete")
                  and not usage_costs.evidence_issue(row, old, task))
        if rerun and row["reason"] == "no_usage" and (old.get("entries") or row["evidence_key"]):
            return  # A saved receipt that failed validation is not an empty legacy total.
        saved = old.get("entries") or old.get("unsplit") or row["amount"] is not None
        if saved and not refine and not (rerun and row["amount"] is None):
            # Do not replace a partial settlement with a pruned tail, or use
            # aggregate counters to bypass a contradictory saved projection.
            _reprice(conn, row, old, task)
            continue
        if parts is None:
            task = _task(conn, task_id, columns, result=True)
            parts = token_usage.lease_parts(conn, task, meters=meters) if task else []
        meter = usage_costs.Meter(adapter, None, row["day"])
        original = [row[k] for k in usage_costs.COUNTERS]
        if len(parts) == len(stored) and 0 <= i < len(parts):
            host, old_adapter, _, turns = parts[i]
            candidate = meters[i]
            actual = token_usage.lease_sums(adapter, turns)
            # An empty projection is not proof that the ledger lacks counters.
            # Prefer the verified event stream. Never promote a partial tail.
            same = host == row["host"] and adapter == old_adapter and row["day"] == task["finished_at"][:10]
            matched = all(old is None or old == new for old, new in zip(original, actual))
            if (adapter == old_adapter and (same or not candidate.lease) and (not turns or matched)
                    and _retained(conn, task, row, candidate, turns)):
                meter = candidate
            elif same and matched:
                meter = candidate
        if rerun and row["reason"] == "no_usage" and not (meter.entries or meter.unsplit):
            continue
        if refine and not meter.refines(old):
            _reprice(conn, row, old, task)
            continue
        if rerun and (parts is None or len(parts) != len(stored) or meter is not meters[i]):
            continue   # only the verified event stream may replace a reviewed gap
        meter.save(conn, task_id, i, original, previous=row)


def _review(conn, task_id, columns, *, only=None, rerun=False):
    try:
        _historical_task(conn, task_id, columns, only=only, rerun=rerun)
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        # Bad legacy payloads cannot suppress another task or the next price check.
        # Never log content or mark a failed read as a successful review.
        return


def rollout_review(conn, stop, columns):
    """Once per Codex lease already reviewed as no_model before its rollout model could be used:
    meter it again from its own events (usage_costs.Meter rollout). Never touches a row with an amount."""
    if "run_models" not in columns:
        return
    conn.execute("CREATE TABLE IF NOT EXISTS usage_rollout_review(task_id TEXT, part INTEGER, "
                 "PRIMARY KEY(task_id,part)) WITHOUT ROWID")
    while not stop.is_set():
        source, reason, order = usage_owners.gaps(conn, "no_model")
        batch = conn.execute(f"""SELECT k.task_id,k.part FROM {source} JOIN tasks t ON t.id=k.task_id
            WHERE {reason} AND k.adapter='codex' AND u.amount IS NULL AND u.reviewed=1
              AND t.run_models LIKE '%rollout.turn_context%'
              AND NOT EXISTS (SELECT 1 FROM usage_rollout_review r WHERE r.task_id={order}.task_id AND r.part={order}.part)
            ORDER BY {order}.task_id,{order}.part LIMIT 50""").fetchall()
        if not batch:
            return
        for row in batch:
            if stop.is_set():
                return
            _review(conn, row[0], columns, only=row[1], rerun=True)
            conn.execute("INSERT OR IGNORE INTO usage_rollout_review VALUES(?,?)", (row[0], row[1]))


def _review_unsplit(conn, stop, columns):
    """Revisit pre-upgrade totals once. A rejected or incomplete lease must not block the next batch."""
    conn.execute("""CREATE TABLE IF NOT EXISTS usage_estimate_review(
        task_id TEXT,part INTEGER,PRIMARY KEY(task_id,part)) WITHOUT ROWID""")
    last = ("", -1)
    while not stop.is_set():
        source, reason, order = usage_owners.gaps(conn, "no_usage")
        rows = conn.execute(f"""SELECT u.task_id,u.part FROM {source}
            WHERE {reason} AND ({order}.task_id,{order}.part)>(?,?) AND u.reviewed=1 AND u.amount IS NULL
              AND u.estimated_amount IS NULL AND u.evidence_key IS NULL
              AND k.tokens>0 AND k.adapter IN ('codex','claude_code','gemini')
              AND (u.evidence IS NULL OR CASE WHEN json_valid(u.evidence)
                   THEN json_array_length(u.evidence,'$.entries')=0 END)
              AND NOT EXISTS (SELECT 1 FROM usage_estimate_review r WHERE r.task_id={order}.task_id AND r.part={order}.part)
            ORDER BY {order}.task_id,{order}.part LIMIT 12""", last).fetchall()
        if not rows:
            return
        for tid, part in rows:
            if stop.is_set():
                return
            last = tid, part
            _review(conn, tid, columns, only=part, rerun=True)
            conn.execute("INSERT OR IGNORE INTO usage_estimate_review VALUES(?,?)", last)


def _review_request_counts(conn, stop, columns):
    """Recover counts dropped by older turn-only projections once, off the report path."""
    conn.execute("""CREATE TABLE IF NOT EXISTS usage_count_review(
        task_id TEXT,part INTEGER,PRIMARY KEY(task_id,part)) WITHOUT ROWID""")
    for reason in ("no_context", "no_model"):
        _review_counts_of(conn, stop, columns, reason)


def _review_counts_of(conn, stop, columns, reason):
    cursor = ("", -1)
    while not stop.is_set():
        source, gap, order = usage_owners.gaps(conn, reason)
        batch = conn.execute(f"""SELECT u.task_id,u.part FROM {source}
            WHERE {gap} AND ({order}.task_id,{order}.part)>(?,?) AND k.adapter='codex' AND k.input_tokens>0
              AND u.amount IS NULL AND u.incomplete=1
              AND NOT EXISTS (SELECT 1 FROM usage_count_review r WHERE r.task_id={order}.task_id AND r.part={order}.part)
              AND CASE WHEN json_valid(u.evidence) THEN json_type(u.evidence,'$.request_count') IS NULL ELSE 1 END
            ORDER BY {order}.task_id,{order}.part LIMIT 8""", cursor).fetchall()
        if not batch:
            return
        for tid, part in batch:
            if stop.is_set():
                return
            cursor = tid, part
            if conn.execute("""SELECT 1 FROM events WHERE task_id=? AND kind='stdout'
                    AND payload LIKE '%"request_count"%' LIMIT 1""", (tid,)).fetchone():
                _review(conn, tid, columns, only=part, rerun=True)
        # Store the small completed key set in one statement. An interrupted
        # pass will only reconsider keys whose review was not acknowledged.
        marks = ",".join(["(?,?)"] * len(batch))
        conn.execute(f"INSERT OR IGNORE INTO usage_count_review VALUES {marks}",
                     tuple(value for row in batch for value in row))
        if hasattr(stop, "wait"):
            stop.wait(0.08)


def _index_receipts(conn, stop, until):
    """One bounded pass for existing settlements. Never scan large receipts on worker polls."""
    from server import usage_finance
    cursor = ("", -1)
    while not stop.is_set():
        batch = conn.execute("""SELECT u.task_id,u.part,u.evidence,g.estimated FROM usage_usd u
            LEFT JOIN gateway_parts g USING(task_id,part)
            LEFT JOIN usage_receipt_status f USING(task_id,part)
            WHERE f.task_id IS NULL AND (u.task_id,u.part)>(?,?)
            ORDER BY u.task_id,u.part LIMIT 8""", cursor).fetchall()
        if not batch:
            return
        for task, part, raw, gateway in batch:
            if stop.is_set() or until is not None and time.monotonic() >= until:
                return True
            cursor = (task, part)
            evidence = token_usage.parse(raw)
            usage_finance.index(conn, task, part, raw, evidence, historical=True)
            if gateway:
                conn.execute("""UPDATE usage_usd SET pending=1 WHERE task_id=? AND part=? AND evidence IS ?""",
                             (task, part, raw))
        if hasattr(stop, "wait"):
            stop.wait(0.08)


def backfill(conn, stop, *, until=None, day=None):
    prices = usage_costs.official_prices
    if prices is not None:
        if day is None and hasattr(prices, "_today"):
            day = prices._today()
        retry_pending(conn, stop, day)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    rollout_review(conn, stop, columns)
    if {"id", "kind", "finished_at"} <= columns:
        if "run_models" in columns:
            _review_unsplit(conn, stop, columns)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
                _review_request_counts(conn, stop, columns)
        try:
            from server import usage_backfill
            usage_backfill.sweep_idle(conn, stop)
            estimate_unlinked(conn, stop, columns)
        except sqlite3.OperationalError as exc:
            if not str(exc).startswith(("no such table:", "no such column:")):
                raise   # never swallow a lock error as a missing lifecycle table
    last = ""
    while not stop.is_set():
        # The small index names the few that are left; the receipts of all the others stay unread.
        source, todo, order = (
            ("usage_part_worker p INDEXED BY usage_part_todo CROSS JOIN task_tokens k USING(task_id,part)",
             "p.todo=1", "p") if usage_owners.ready(conn) else ("task_tokens k", "1", "k"))
        batch = conn.execute(f"""SELECT DISTINCT {order}.task_id FROM {source}
            LEFT JOIN usage_usd u ON u.task_id=k.task_id AND u.part=k.part
            WHERE {todo} AND {order}.task_id>? AND k.adapter IN ('codex','claude_code','gemini') AND k.part IS NOT NULL
              AND COALESCE(u.reviewed,0)=0 AND (u.amount IS NULL OR u.incomplete=1)
            ORDER BY {order}.task_id LIMIT 50""", (last,)).fetchall()
        if not batch:
            # Preserve the existing review cursor and make progress on missing leases
            # before spending the remaining time slice on historical display summaries.
            if {"id", "kind", "finished_at"} <= columns:
                # The service builds receipt status with the ledger in one CAS.
                # Standalone maintenance clients still own their whole pass.
                if not isinstance(conn, usage_maintenance.Connections):
                    return _index_receipts(conn, stop, until)
            return
        for row in batch:
            if stop.is_set():
                return
            last = row["task_id"]
            _review(conn, last, columns)
            if until is not None and time.monotonic() >= until:
                return True


def _run(path, stop):
    background.lower_priority()
    reviewed_day = None
    while not stop.is_set():
        today = datetime.now(timezone.utc).date()
        try:
            with usage_maintenance.connection(path) as conn:
                prices = None if config.standalone() else usage_costs.official_prices
                retry = refresh_once(conn, today.isoformat(), stop)
                if stop.is_set():
                    return
                # Search for absent legacy projections on startup and daily.
                # Same-day feed retries need only the indexed outstanding rows.
                if reviewed_day != today:
                    # Receipt indexing has its own durable queue. Re-entering the
                    # expensive pending pass at each time slice can starve the tail.
                    backfill(conn, stop, day=today.isoformat())
                    reviewed_day = today
                    usage_maintenance.finished(conn, "prices", stop)
                elif prices is not None:
                    retry_pending(conn, stop, today.isoformat())
        except Exception as exc:
            print(f"price maintenance failed: {type(exc).__name__}", flush=True)
            stop.wait(60)
            continue
        tomorrow = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        delay = (tomorrow - datetime.now(timezone.utc)).total_seconds()
        if retry:
            delay = min(delay, max(1, retry - time.time()))
        if not hasattr(prices, "recheck_requested"):
            stop.wait(max(0, delay))
            continue
        # An insert may be signalled just before its transaction commits.
        # Recheck after a short grace period, also polling for other processes
        # and persisted retry deadlines without scanning the usage ledger.
        until = time.monotonic() + delay
        poll_at = time.monotonic() + 5
        while not stop.is_set() and (remaining := until - time.monotonic()) > 0:
            if prices.recheck_requested.wait(min(remaining, 1)):
                prices.recheck_requested.clear()
                if stop.wait(0.1):
                    return
            elif time.monotonic() < poll_at:
                continue
            try:
                with closing(sqlite3.connect(path, isolation_level=None)) as poll:
                    if prices.rechecks_due(poll, today.isoformat()):
                        break
            except sqlite3.Error:
                break
            poll_at = time.monotonic() + 5


class Refresh(threading.Event):
    """Stop signal for maintenance, owning the one thread that can be inside OpenSSL."""
    thread = None

    def set(self):
        super().set()
        wake = getattr(usage_costs.official_prices, "recheck_requested", None)
        if wake is not None:
            wake.set()


def start(path):
    stop = Refresh()
    if path and path != ":memory:":  # a private in-memory DB is not shared across connections
        stop.thread = threading.Thread(target=_run, args=(path, stop), name="official-prices", daemon=True)
        stop.thread.start()
    return stop


def finish(stop):
    if isinstance(stop, Refresh) and stop.thread is not None:
        stop.thread.join()
