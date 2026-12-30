"""One versioned pass over existing leases, on the reconciliation queue.

Preparation is read-only, including validation of the old frozen amount,
official quotes, projections and late posting deltas. Only the current ledger
generation can publish. The cursor and the corresponding writes commit together.
"""
import json
import time
from decimal import localcontext

from server import task_times, token_usage, usage_backfill as backfill, usage_costs as costs, usage_finance, usage_lines, usage_threads

VERSION = 2
SPAN = 1000


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS usage_receipt_pass(
        version INTEGER PRIMARY KEY, cursor INTEGER NOT NULL, ceiling INTEGER NOT NULL)""")
    conn.execute("""INSERT OR IGNORE INTO usage_receipt_pass
        SELECT ?,0,COALESCE(MAX(rowid),0) FROM task_tokens""", (VERSION,))


def progress(conn):
    row = conn.execute("SELECT cursor,ceiling FROM usage_receipt_pass WHERE version=?", (VERSION,)).fetchone()
    if not row or row[0] >= row[1]:
        return 100
    return row[0] * 100 // row[1]


def _thread(conn, task, row, lease, worker, old, report):
    if (row["amount"] is not None or row["reason"] in ("bad_time", "evidence_conflict", "no_execution")
            or any("quote" in e for e in old.get("entries", []))):
        return
    if report and (not backfill._valid(report) or report["adapter"] != "codex"
                   or report["executor_lease"] != lease or report["task_id"] != task["id"]):
        return
    days = report.get("days") or []
    if days and (report["status"] != "ok" or days[0].get("child") or any("requests" not in d for d in days)):
        return
    if days and "baseline" in days[0]:
        baseline = backfill._ledger_counts(days[0]["baseline"])
    else:
        baseline = usage_threads.historical_baseline(conn, task, lease, worker, report.get("previous_lease"))
    if not baseline or not any(baseline):
        return
    turns = usage_threads.checkpoints(conn, row, lease)
    if not turns:
        return
    if days:
        span = backfill.window(conn, task["id"], lease)
        if not span or any(not span[0][:10] <= d["day"] <= (span[1] or task["finished_at"])[:10] for d in days):
            return
        known = backfill._lease_models(task, worker, lease, "codex")
        known.update(e["model"] for e in old.get("entries", []))
        models = report["models"] or list(known)
        if (not models or None in known or (len(models) > 1 and not all(d.get("model") for d in days))
                or not backfill.thread_proof(days, turns, baseline)):
            return
        entries = backfill._entries(days, True, models)
        if not known <= {e["model"] for e in entries}:
            return
        filled = backfill._sums(entries, True)
        if max(filled) >= 2**60:
            return
        pending = None
    else:
        if report.get("status") not in (None, "no_session", "no_records"):
            return
        filled = usage_threads.window_delta(turns, baseline)
        if not filled or old.get("source") == "thread_delta":
            return
        entries, pending = [], "no_context"
    if row["cache_write"] is None and not filled[3]:
        filled[3] = None
    return entries, filled, pending


def _codex(conn, task, row, lease, worker, old, original, external=None):
    if row["amount"] is not None:
        return
    found = conn.execute("""SELECT report FROM usage_lease_reports
        WHERE executor_lease=? AND task_id=? AND worker_id=?""", (lease, task["id"], worker)).fetchone()
    report = token_usage.parse(found[0]) if found else {}
    if external:
        # A local comparison can also unlock a previously saved request list.
        if not external.get("days") and report.get("days") and external.get("previous_lease"):
            report = dict(report, previous_lease=external["previous_lease"])
        else:
            report = external
    candidate = _thread(conn, task, row, lease, worker, old, report)
    if (candidate or external or old.get("source") == "thread_delta"
            or (report.get("days") and any(report["days"][0].get("baseline", [])))):
        return candidate
    if row["reason"] == "no_model" and not old.get("entries"):
        meter = costs.Meter("codex", lease, row["day"], worker=worker)
        if not costs.retained_ledger(task, row, meter) and meter.entries:
            return meter.entries, original, None
        return
    if (row["reason"] != "usage_mismatch" or old.get("incomplete")
            or not costs._valid_entries(old, row["day"], "codex")):
        return
    if (not backfill._valid(report) or report["status"] != "ok" or report["adapter"] != "codex"
            or report["executor_lease"] != lease or report["task_id"] != task["id"]
            or len(report["models"]) != 1 or not report["days"]
            or any("requests" not in d or d.get("child") for d in report["days"])
            or backfill._lease_models(task, worker, lease, "codex") - set(report["models"])):
        return
    span = backfill.window(conn, task["id"], lease)
    if not span or any(not span[0][:10] <= d["day"] <= (span[1] or task["finished_at"])[:10]
                       for d in report["days"]):
        return
    entries = backfill._entries(report["days"], True, report["models"])
    if backfill.cumulative_prefixes(old["entries"], entries, original):
        filled = backfill._sums(entries, True)
        if original[3] is None and not filled[3]:
            filled[3] = None
        return entries, filled, None


def _stream(conn, task, meter):
    """Only structured stdout between this claim and its first boundary."""
    marks = ",".join("?" * len(backfill.BOUNDARY))
    last = None
    for event in conn.execute(f"""SELECT kind,ts,executor_lease,payload FROM events
            WHERE task_id=? AND id>? AND (kind IN ({marks}) OR
            (kind='stdout' AND (payload LIKE '%usage%' OR payload LIKE '%"model%')))
            ORDER BY id""", (task, meter.lease, *backfill.BOUNDARY)):
        if event["kind"] != "stdout":
            break
        obj = token_usage.parse(event["payload"])
        if event["executor_lease"] not in (None, meter.lease):
            continue
        meter.observe(event, obj)
        if obj.get("type") == "result":
            last = None
            summary = obj.get("modelUsage")
            if (isinstance(summary, dict) and len(summary) == 1
                    and not any(k in obj for k in ("role", "tool_call_id", "tool_result", "tool_output", "tool"))):
                model, data = next(iter(summary.items()))
                if isinstance(data, dict):
                    counters = [data.get(k) for k in costs._MODEL_FIELDS]
                    if all(map(costs._count, counters)):
                        last = backfill._base(model), counters
    return last


def _covered(entries):
    return [sum(e["tokens"][i] for e in entries) for i in range(5)]


def _claude(conn, task, row, lease, worker, old, original, collapsed):
    if row["reason"] in usage_finance.CONFLICT:
        return
    paid = old.get("entries", [])
    if paid:
        if (row["amount"] is None or costs.evidence_issue(row, old, task)
                or any("quote" not in e or usage_finance.classify(e, "claude_code", e["quote"])[0]
                       for e in paid)):
            return
    elif row["amount"] is not None:
        return
    history = costs.claude_history(task, worker, lease, last=bool(row["orders"]))
    meter = costs.Meter("claude_code", lease, row["day"], worker=worker, history=history)
    summary = _stream(conn, task["id"], meter)
    if all(v is None for v in original) and not collapsed and not paid:
        filled = meter.include_messages(original)
        if meter.message_tail:
            return meter.entries, filled, "messages"
        return
    if (not all(map(costs._count, original)) or sum(original[:4]) != original[4]
            or not original[4] or meter.reason == "bad_time"):
        return
    entries = meter.entries
    if not entries and not meter.incomplete and not paid and len(history) == 1 and not collapsed and not meter.messages:
        span = backfill.window(conn, task["id"], lease)
        if span and span[0][:10] == row["day"]:
            entries = [dict(model=next(iter(history)), day=row["day"], tokens=[*original[:3], 0, 0],
                            unresolved_writes=original[3])]
    if (paid and backfill._sums(paid, False) == original and not collapsed
            and not meter.incomplete and not meter.messages and entries
            and not any(any(e["tokens"]) for e in entries)):
        # A verified zero closing result adds no further charge.
        return paid, original, None
    if not entries:
        return
    # Disjoint closed calls can be booked individually. For an overlapping
    # stream, only subtract a frozen subtotal inside one day and one model.
    billed = backfill._sums(paid, False)
    remaining = [n - p for n, p in zip(original, billed)]
    seen = backfill._sums(entries, False)
    if min(remaining) < 0:
        return
    span = backfill.window(conn, task["id"], lease)
    # A pruned suffix is disjoint from the frozen prefix only if we
    # can reconcile the cumulative endpoint, the ledger and one model.
    # Never take a duration or an input count from modelUsage.
    same_day = span and span[0][:10] == row["day"]
    endpoint = (same_day and not collapsed and summary and summary[1] == original[:4]
                and {backfill._base(e["model"]) for e in paid + entries} == {summary[0]}
                and not meter.incomplete and all(e["day"] == row["day"] for e in paid + entries))
    if paid and not any(remaining) and (meter.incomplete or meter.messages):
        return
    if paid and seen == original:
        if len({(e["model"], e["day"]) for e in paid + entries}) != 1:
            return
        delta = [n - p for n, p in zip(_covered(entries), _covered(paid))]
        if min(delta) < 0:
            return
        entries = [dict(day=entries[0]["day"], model=entries[0]["model"], tokens=delta)] if any(delta) else []
    elif paid and seen != remaining and not endpoint:
        return
    elif any(n > r for n, r in zip(seen, remaining)):
        return
    if collapsed and seen != original:
        return
    projected = paid + entries
    total = backfill._sums(projected, False)
    if not total[4] or (paid and total != original and not entries):
        return
    if endpoint and total[:3] != original[:3]:
        # Subtract the covered amounts, component by component, from the
        # independent ledger. Context is bounded by the entire lease.
        residual = [n - v for n, v in zip(original, total)]
        if min(residual) < 0:
            return
        projected.append(dict(day=row["day"], model=entries[0]["model"],
                              tokens=[*residual[:3], 0, 0], unresolved_writes=residual[3]))
        total = backfill._sums(projected, False)
    if total == original:
        pending = "no_usage" if collapsed else None
    elif total[:3] == original[:3]:
        pending = "ttl"
    else:
        pending = "no_model" if row["reason"] == "no_model" else "no_usage"
    return projected, original, pending


def _bind(conn, task, row):
    claims = backfill.leases(conn, task)
    count = conn.execute("SELECT count(*) FROM task_tokens WHERE task_id=?", (task["id"],)).fetchone()[0]
    collapsed = count != len(claims)
    if collapsed:
        if (count != 1 or not claims or not row["orders"] or row["adapter"] != "claude_code"
                or claims[-1][1] != task["worker_id"] or not task["leased_at"]):
            return
        span = backfill.window(conn, task["id"], claims[-1][0])
        if not span or abs((task_times.timestamp(span[0]) -
                            task_times.timestamp(task["leased_at"])).total_seconds()) > 1:
            return
    elif not 0 <= row["part"] < len(claims):
        return
    lease, worker, adapter = claims[-1 if collapsed else row["part"]]
    if lease and adapter == row["adapter"]:
        return lease, worker, collapsed


def prepare(conn, row, *, external=None, posted_at=None):
    """Return a complete immutable publication plan or leave this lease alone."""
    task = backfill._task(conn, row["task_id"], with_result=False)
    if not task or task["finished_at"][:10] != row["day"]:
        return
    if (row["adapter"] == "codex" and row["reason"] == "no_model" and not task["run_models"]
            and not task["session_key"] and not external):
        return
    binding = _bind(conn, task, row)
    if not binding:
        return
    lease, worker, collapsed = binding
    old = token_usage.parse(row["evidence"])
    original = [row[k] for k in costs.COUNTERS]
    if row["adapter"] == "codex":
        candidate = _codex(conn, task, row, lease, worker, old, original, external)
    else:
        candidate = _claude(conn, task, row, lease, worker, old, original, collapsed)
    if not candidate:
        return
    entries, filled, pending = candidate
    # A partial write receipt cannot shrink the bound used for tier selection.
    for e in entries:
        # Live meters use tuples. The persisted, independently validated
        # receipt format is JSON arrays for both new and old turns.
        e["tokens"] = list(e["tokens"])
        if "quote" in e:
            continue
        required = tuple(k for k, n in zip(costs.FIELDS, e["tokens"]) if n)
        context = e.get("context_tokens", e.get("receipt_context"))
        bound = None if context is not None else sum(e["tokens"]) - e["tokens"][1]
        if bound is not None and row["adapter"] == "claude_code":
            bound = max(bound, filled[4] - filled[1])
        quote = costs._quote(conn, e["day"], row["adapter"], e["model"], context_tokens=context,
                             input_bound=bound, required=required)
        if not quote or any(k not in quote for k in required):
            return
        e["quote"] = quote
        if usage_finance.classify(e, row["adapter"], quote)[0]:
            return
    evidence = dict(adapter=row["adapter"], entries=entries, incomplete=bool(pending),
                    source="messages" if pending == "messages" else "receipts")
    if pending:
        evidence["reason"] = "no_model" if pending == "no_model" else "no_usage"
        evidence["uncovered"] = "no_usage" if pending == "messages" else pending
    if pending == "no_context":
        evidence.update(source="thread_delta", reason="no_context")
    elif not costs._valid_entries(evidence, row["day"], row["adapter"]):
        return
    tid, part = row["task_id"], row["part"]
    key = costs._evidence_key(tid, part, row["day"], filled, evidence) if entries else None
    source = dict(row, **dict(zip(costs.COUNTERS, filled)))
    source["generation"] += int(filled != original)
    plan = costs.save_evidence(conn, tid, part, evidence, key=key, previous=row, prepare=source, posted_at=posted_at)
    if plan:
        change = None
        if filled != original:
            change = (filled, filled[4] - (original[4] or 0), original[4] or 0,
                      json.dumps(original) if original[4] is not None else None)
        return row, change, plan


def publish(conn, plan):
    row, change, (values, compact, projection) = plan
    key = row["task_id"], row["part"]
    if not conn.execute("SELECT 1 FROM usage_ledger WHERE task_id=? AND part=? AND generation=?",
                        (*key, row["generation"])).fetchone():
        return False
    if change:
        filled, delta, prior, audit = change
        conn.execute("""UPDATE task_tokens SET input_tokens=?,output_tokens=?,cache_read=?,cache_write=?,tokens=?
                      WHERE task_id=? AND part=?""", (*filled, *key))
        if audit is not None:
            conn.execute("""INSERT OR IGNORE INTO usage_replay_history VALUES(?,?,?,?,datetime('now'))""",
                         (*key, audit, row["evidence"]))
        conn.execute("""UPDATE project_token_days SET tokens=tokens+?
                        WHERE project=? AND day=? AND tokens>=?""",
                     (delta, row["project"] or "default", row["day"], prior))
    conn.execute("""UPDATE usage_usd SET evidence=?,amount=?,incomplete=?,price_info=?,pending=?,
        reason=?,evidence_key=?,estimated_amount=?,reviewed=1 WHERE task_id=? AND part=?""", (*values, *key))
    usage_lines.publish(conn, *key, projection)
    if compact:
        conn.execute("INSERT OR REPLACE INTO usage_cost_summary VALUES(?,?,?,?)", (*key, *compact))
    else:
        conn.execute("DELETE FROM usage_cost_summary WHERE task_id=? AND part=?", key)
    return True


def step(conn, size):
    cursor, ceiling = conn.execute("SELECT cursor,ceiling FROM usage_receipt_pass WHERE version=?",
                                   (VERSION,)).fetchone()
    if cursor >= ceiling:
        return False
    # Without a bound one search for the next repair can walk the rest of the ledger.
    ceiling = min(ceiling, cursor + SPAN)
    reader = getattr(conn, "reader", conn)
    from server.price_refresh import _LEDGER
    plan = free_line = None
    end = cursor
    started = time.monotonic()
    with localcontext() as ctx:
        ctx.prec = 72
        for row in reader.execute(f"""SELECT k.rowid AS rid,{_LEDGER},l.generation
                FROM task_tokens k JOIN usage_ledger l USING(task_id,part)
                JOIN usage_usd u USING(task_id,part)
                WHERE k.rowid>? AND k.rowid<=? AND u.incomplete=1
                AND ((k.adapter='claude_code' AND u.estimated_amount IS NULL AND u.reason IN ('no_model','no_usage','other'))
                   OR (k.adapter='codex' AND u.amount IS NULL AND
                       ((k.tokens>0 AND u.reason IN ('usage_mismatch','no_model','no_context','no_usage','pending','no_rate'))
                        OR (COALESCE(k.tokens,0)=0 AND u.reason='no_usage' AND instr(l.lines,'"no_usage"')>0))))
                AND NOT EXISTS (SELECT 1 FROM gateway_parts g WHERE g.task_id=k.task_id AND g.part=k.part)
                ORDER BY k.rowid LIMIT ?""", (cursor, ceiling, size)):
            end = row["rid"]
            try:
                if row["adapter"] == "codex" and not row["tokens"]:
                    # Earlier line caches predate the preparation-failure
                    # check. Recheck only listed gaps, never infer free from
                    # absence of a closing turn or the cancellation alone.
                    source = usage_lines.read(reader, row["task_id"], row["part"])
                    if source and source["pricing"] == "free":
                        free_line = usage_lines._encode(source)
                else:
                    plan = prepare(reader, row)
            except (KeyError, ValueError, TypeError, ArithmeticError, RecursionError, IndexError):
                plan = None  # malformed receipt, no change to its existing reason or money
            # A single receipt may touch several indexes and projections.
            # Yield between every two repairs, even on a fast local disk.
            if plan or free_line or time.monotonic() - started >= .2:
                break
        if end == cursor:
            end = ceiling
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        won = conn.execute("UPDATE usage_receipt_pass SET cursor=? WHERE version=? AND cursor=?",
                           (end, VERSION, cursor)).rowcount
        if won and free_line and not conn.execute(usage_lines.PUBLISH, free_line).rowcount:
            conn.execute("UPDATE usage_receipt_pass SET cursor=? WHERE version=?", (end - 1, VERSION))
        if won and plan and not publish(conn, plan):
            # A live settlement changed this generation. Re-read it.
            conn.execute("UPDATE usage_receipt_pass SET cursor=? WHERE version=?", (end - 1, VERSION))
    return True
