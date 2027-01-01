"""usage_backfill_v1: fill old pricing gaps from the executor's own local session record.

Flow (worker side: common/session_usage.py, worker/usage_backfill.py):
  1. An idle worker asks POST /w/usage-backfill/candidates. The server lists, for that worker only, the leases
     with missing usage/model or unresolved request splits. Each candidate carries the task, part, executor lease, the
     native session id the server already handed that worker at lease time, and the lease's time window.
  2. The worker reads that one session file and reports model names and integer counters only.
  3. POST /w/usage-backfill/report: the server re-derives the lease of that part from its own events,
     requires the same task / part / executor lease / worker, and then writes:
       - preserves every frozen quote and complete settlement;
       - counters contradicting the recorded ledger: no amount, reason usage_mismatch;
       - a segment with unattributed requests, or a model contradicting the lease's own confirmations or
         rollout report: no amount, reason no_model;
       - otherwise a normal evidence projection (save_evidence: dated official quote, relay and "/" rules).
     A repeated report finds the amount already set, or writes the same values: the result does not change.
A lease in which no agent ever started, and a failed or cancelled run whose matched session holds no usage, are
marked no_execution: they are not counted as incomplete pricing. Only verified Codex counters without a recoverable context split can receive a separate estimate.
"""
import heapq
import json
import sqlite3
import threading
from contextlib import nullcontext
from datetime import date, timedelta
from typing import Optional

from common import codex_reporting, session_usage
from server import background, run_models, token_usage, usage_costs, usage_maintenance, usage_owners, usage_threads

FEATURE = "usage_backfill_v1"
WINDOW_DAYS = 3
MAX_CANDIDATES = 20
MAX_REPORTS = 50
MAX_ATTEMPTS = 3
RETRY_SECONDS = 6 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_request_review(
    task_id TEXT, part INTEGER, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_estimate_review(
    task_id TEXT, part INTEGER, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_idle_checked(
    task_id TEXT, part INTEGER, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_rollout_review(
    task_id TEXT, part INTEGER, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_replay_history(
    task_id TEXT, part INTEGER, counters TEXT, evidence TEXT, corrected_at TEXT,
    PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_lease_reports(
    executor_lease INTEGER PRIMARY KEY, task_id TEXT, worker_id TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS usage_backfill(
    task_id TEXT, part INTEGER, worker_id TEXT, executor_lease INTEGER, attempts INTEGER DEFAULT 0,
    last_at TEXT, state TEXT, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
"""
BOUNDARY = ("leased", "requeued", "lease_returned", "succeeded", "failed", "cancelled")
ACTIVITY = ("started", "stdout", "stderr")


def install(conn):
    """Called from token_usage.install (never inside a request transaction: executescript commits)."""
    conn.executescript(SCHEMA + usage_threads.SCHEMA)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='task_resume'").fetchone():
        conn.execute("CREATE INDEX IF NOT EXISTS usage_native_resume ON task_resume(native_session_id)")
    usage_owners.install(conn, MAX_ATTEMPTS)


def _count(n):
    return type(n) is int and 0 <= n < 2**60


def _day(value):
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


# -- lease association: always the server's own -----------------------------------------------------

def _task(conn, task_id, *, with_result=True):
    columns = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if not with_result:
        columns.discard("result")
    extra = ",".join(k if k in columns else f"NULL AS {k}"
                     for k in ("run_models", "leased_at", "result", "session_key", "status"))
    return conn.execute(f"""SELECT id,worker_id,adapter,finished_at,{extra} FROM tasks
        WHERE id=? AND kind='run' AND finished_at IS NOT NULL""", (task_id,)).fetchone()


def leases(conn, task):
    """[(lease event id, worker id, adapter)] per task_tokens part, exactly as settlement assigned them."""
    # Only lifecycle boundaries assign a part. Avoid loading private stdout
    # for every candidate, and fail closed on a damaged lease sequence.
    result = []
    for r in conn.execute("""SELECT id,kind,payload FROM events WHERE task_id=? AND kind IN
            ('leased','succeeded','failed','cancelled') ORDER BY +id""", (task["id"],)):
        if r["kind"] != "leased":
            break
        obj = token_usage.parse(r["payload"])
        if not all(isinstance(obj.get(k), str) and obj[k] for k in ("adapter", "worker_id")):
            return []
        if obj.get("gateway"):
            # A single lease can span multiple providers. Keep later parts aligned
            # and never request a CLI backfill for gateway-owned receipts.
            count = conn.execute("SELECT COUNT(*) FROM gateway_parts WHERE task_id=? AND lease=?",
                                 (task["id"], r["id"])).fetchone()[0]
            result.extend([(None, None, obj["adapter"])] * max(1, count))
        else:
            result.append((r["id"], obj["worker_id"], obj["adapter"]))
    return result


def window(conn, task_id, lease):
    start = conn.execute("SELECT ts FROM events WHERE id=? AND task_id=? AND kind='leased'",
                         (lease, task_id)).fetchone()
    if not start or not isinstance(start[0], str):
        return None
    marks = ",".join("?" * len(BOUNDARY))
    end = conn.execute(f"""SELECT ts FROM events WHERE task_id=? AND id>? AND kind IN ({marks})
        ORDER BY +id LIMIT 1""", (task_id, lease, *BOUNDARY)).fetchone()
    return start[0], end[0] if end and isinstance(end[0], str) else None


PREP_FAILURES = {"PREP_TIMEOUT", "REPO_CHECKOUT_FAILED", "REPO_AUTH", "REPO_FETCH_FAILED",
                 "BASE_REF_NOT_FOUND", "PREP_DISK_FULL", "WORKTREE_FAILED"}


def _activity(kind, payload):
    from server import task_times
    if kind == "stdout" and payload.get("type") == "assistant":
        message = payload.get("message")
        if isinstance(message, dict):
            if message.get("model") == "<synthetic>":
                return False
            if message.get("usage"):
                return True
    return task_times.agent_output(dict(kind=kind, payload=payload)) or kind in ("commit", "push")


def has_activity(conn, task_id, lease):
    for kind, raw in conn.execute("""SELECT kind,payload FROM events WHERE task_id=? AND id>?
                                    ORDER BY id""", (task_id, lease)):
        if kind in BOUNDARY:
            break
        if _activity(kind, token_usage.parse(raw)):
            return True
    return False


def _moved_before_launch(kind, payload, lease):
    # Only the scheduler can write a requeued boundary. A merge transfer consumes
    # this lease's launch permission, even if the worker already created its directory.
    return (kind == "requeued" and payload.get("reason") == "MERGE_PREP_SLOW"
            and payload.get("unstarted_lease") == lease)


def free_part(conn, row):
    """Classify an empty settlement at publication time, never in a report scan.
    Old, collapsed leases qualify only if *all* attempts were demonstrably free.
    """
    if (row["reason"] in ("usage_mismatch", "evidence_conflict") or
            any(row[k] not in (None, 0) for k in usage_costs.COUNTERS)):
        return False
    evidence = token_usage.parse(row["original"])
    zero = row["pricing"] == "zero"
    if row["amount"] is not None:
        if usage_costs.money(row["amount"]) != 0 or row["tokens"] != 0:
            return False
        zero = (usage_costs._valid_entries(evidence, row["day"], row["adapter"])
                and not evidence["incomplete"] and not any(any(e["tokens"]) for e in evidence["entries"]))
        if not zero:
            return False
    if not zero and (evidence.get("entries") or evidence.get("unsplit") or row["estimated_amount"] is not None):
        return False
    task = row["task_id"]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_empty_parts'").fetchone():
        frozen = conn.execute("SELECT free FROM deleted_empty_parts WHERE task_id=? AND part=?",
                              (task, row["part"])).fetchone()
        if frozen:
            return bool(frozen[0])
    columns = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    if not {"task_id", "id", "kind", "payload"} <= columns:
        return zero or row["pricing"] == "unexecuted"
    attempts = []
    current = None
    for eid, kind, raw in conn.execute("""SELECT id,kind,payload FROM events WHERE task_id=? ORDER BY id""", (task,)):
        if kind == "leased":
            current = dict(lease=eid, started=False, active=False, prep=False, end=None, stage=None)
            attempts.append(current)
        elif current is not None:
            obj = token_usage.parse(raw)
            if kind in BOUNDARY:
                current["end"] = kind
                if _moved_before_launch(kind, obj, current["lease"]):
                    current.update(prep=True, started=False)
                current["prep"] |= (obj.get("error_code") if kind == "failed" else obj.get("reason")) in PREP_FAILURES
                current = None
            elif kind == "prep":
                current["stage"] = obj.get("stage")
                current["prep"] |= obj.get("error") in PREP_FAILURES
            else:
                current["started"] |= kind in ACTIVITY or (kind == "prep_timing" and obj.get("launched") is True)
                current["active"] |= _activity(kind, obj)
    if len(attempts) <= 1:
        fields = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        if {"last_agent_output_at", "executor_launched_at", "status"} <= fields:
            activity = conn.execute("""SELECT last_agent_output_at,executor_launched_at,status
                FROM tasks WHERE id=?""", (task,)).fetchone()
            if activity and (activity[0] or (not attempts and activity[1])):
                return False
            if activity and evidence.get("no_execution") == "session_empty" and activity[2] not in (
                    "failed", "cancelled"):
                return False
            if activity and attempts and activity[1]:
                attempts[0]["started"] = True
    if not attempts:
        return zero or row["pricing"] == "unexecuted" and row["reason"] != "no_execution"
    index = row["part"]
    if len(attempts) > 1:
        # A live transaction inserts parts in order. Until the final part
        # arrives, a short prefix is not a historical collapsed settlement.
        count, finished = conn.execute("SELECT count(*),max(orders) FROM task_tokens WHERE task_id=?",
                                       (task,)).fetchone()
        if finished and count != len(attempts):
            return all(a["prep"] and not a["started"] and not a["active"] for a in attempts)
    if not 0 <= index < len(attempts):
        return False
    attempt = attempts[index]
    if attempt["active"]:
        return False
    if zero or (row["pricing"] == "unexecuted" and evidence.get("no_execution") == "session_empty"):
        return True
    if attempt["started"]:
        return False
    if attempt["prep"] or attempt["end"] == "cancelled":
        return True
    if (len(attempts) == 1 and attempt["stage"] == "连接仓库" and attempt["end"] == "failed"
            and {"error_code", "error_msg"} <= {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}):
        return bool(conn.execute("""SELECT 1 FROM tasks WHERE id=? AND error_code='WORKER_ERROR'
            AND error_msg LIKE 'NotADirectoryError(%'""", (task,)).fetchone())
    return False


def idle_lease(conn, task_id, lease) -> bool:
    """Cancellation before startup or a fenced, pre-launch merge transfer.
    Other requeues and expirations cannot rule out lost usage packets."""
    if type(lease) is not int:
        return False
    marks = ",".join("?" * len(BOUNDARY))
    end = conn.execute(f"""SELECT id,kind,payload FROM events WHERE task_id=? AND id>? AND kind IN ({marks})
        ORDER BY +id LIMIT 1""", (task_id, lease, *BOUNDARY)).fetchone()
    if end and _moved_before_launch(end[1], token_usage.parse(end[2]), lease):
        return not has_activity(conn, task_id, lease)
    if end is None or end[1] != "cancelled":
        return False
    return not conn.execute(f"""SELECT 1 FROM events WHERE task_id=? AND id>? AND id<?
        AND kind IN ({",".join("?" * len(ACTIVITY))}) LIMIT 1""", (task_id, lease, end[0], *ACTIVITY)).fetchone()


def _session(conn, task, worker, adapter, *, final):
    """The native session id this worker was given for the run; None when the server never had one."""
    try:
        row = conn.execute("SELECT native_session_id FROM task_resume WHERE task_id=?", (task["id"],)).fetchone()
        if final and row and row[0] and task["worker_id"] == worker and task["adapter"] == adapter:
            return row[0]
        if task["session_key"]:
            row = conn.execute("""SELECT native_session_id FROM sessions WHERE session_key=? AND worker_id=?
                AND adapter=?""", (task["session_key"], worker, adapter)).fetchone()
            return row[0] if row and row[0] else None
    except Exception:
        return None   # a standalone ledger without session tables
    return None


def mark_no_execution(conn, task_id, part, adapter, why):
    """Only over an unpriced row whose ledger holds no counter at all (or explicit zeroes)."""
    evidence = json.dumps(dict(adapter=adapter, entries=[], incomplete=False, no_execution=why))
    from server import usage_lines
    return usage_lines.reclassify(conn, task_id, part, """UPDATE usage_usd
        SET evidence=?,incomplete=0,reason='no_execution',pending=0,
        price_info=NULL,evidence_key=NULL,reviewed=1 WHERE task_id=? AND part=? AND amount IS NULL
        AND EXISTS (SELECT 1 FROM task_tokens k WHERE k.task_id=usage_usd.task_id AND k.part=usage_usd.part
            AND COALESCE(k.tokens,0)=0 AND COALESCE(k.input_tokens,0)=0 AND COALESCE(k.output_tokens,0)=0
            AND COALESCE(k.cache_read,0)=0 AND COALESCE(k.cache_write,0)=0)""",
        (evidence, task_id, part), "no_execution", idle_evidence=evidence)


# -- candidates --------------------------------------------------------------------------------------

_WHOSE = """EXISTS (SELECT 1 FROM events e WHERE e.task_id=k.task_id AND e.kind='leased'
              AND CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.worker_id') END=?)"""


def _search(source, whose, limit):
    return f"""SELECT k.task_id,k.part,k.adapter,k.day FROM {source}
        LEFT JOIN usage_backfill b USING(task_id,part)
        WHERE k.day<=? AND k.adapter IN ('claude_code','codex') AND (
          (u.incomplete=1 AND (u.reason IN ('no_usage','usage_mismatch','no_context') OR
             (u.reason='no_model' AND k.day>=?)))
          OR (? AND k.tokens>0 AND EXISTS (SELECT 1 FROM usage_receipt_status f
              WHERE f.task_id=k.task_id AND f.part=k.part AND f.needs_requests=1) AND NOT EXISTS
              (SELECT 1 FROM usage_request_review rr WHERE rr.task_id=k.task_id AND rr.part=k.part)))
          AND ((COALESCE(b.attempts,0)<? AND COALESCE(b.state,'') NOT IN
              ('priced','unquoted','usage_mismatch','model_conflict','no_execution','kept')
              AND (? IS NULL OR b.last_at IS NULL OR b.last_at<=?))
            OR (((u.reason='no_context' AND b.state='unquoted')
                OR (u.reason='usage_mismatch' AND b.state='usage_mismatch'))
                AND NOT EXISTS (SELECT 1 FROM usage_thread_review tr
                                WHERE tr.task_id=k.task_id AND tr.part=k.part))
            OR (? AND k.adapter='codex' AND u.amount IS NULL AND (k.tokens>0 OR u.reason='no_usage')
                AND NOT EXISTS
                (SELECT 1 FROM usage_thread_review tr WHERE tr.task_id=k.task_id AND tr.part=k.part))
            OR (? AND NOT EXISTS (SELECT 1 FROM usage_request_review rr
                                   WHERE rr.task_id=k.task_id AND rr.part=k.part)))
          AND {whose} LIMIT {limit}"""


# The whole site's open parts, newest first, with a look into the lease events of each. Only until usage_owners has
# entered the older parts.
_EVERY_PART = _search("usage_usd u JOIN task_tokens k USING(task_id,part)", _WHOSE + """
          AND (k.day,k.task_id,k.part)<(?,?,?)
        ORDER BY k.day DESC,k.task_id DESC,k.part DESC""", 100)
_OPEN_PARTS = """usage_part_worker p INDEXED BY usage_part_open
        CROSS JOIN task_tokens k USING(task_id,part) CROSS JOIN usage_usd u USING(task_id,part)"""
_NEXT_OPEN = """ AND (p.day,p.task_id,p.part)<(?,?,?) AND p.open=1
          ORDER BY p.day DESC,p.task_id DESC,p.part DESC"""
# later is in the index: a repeat that is not due yet costs no look at the ledger.
_OWN_PARTS = _search(_OPEN_PARTS, "p.worker_id=? AND (p.later IS NULL OR ? IS NULL OR p.later<=?)" + _NEXT_OPEN, 16)
_UNASSIGNED = _search(_OPEN_PARTS, "p.worker_id IS NULL AND " + _WHOSE + _NEXT_OPEN, 100)


def candidates(conn, worker_id, today, *, now_ts=None, limit=MAX_CANDIDATES, by_request=False, thread_windows=False,
               indexed=None):
    """indexed: None = as soon as the parts are entered (usage_owners); False = the search through every part."""
    since = (date.fromisoformat(today) - timedelta(days=WINDOW_DAYS - 1)).isoformat()
    if by_request:
        since = ""  # Include old model-less runs on workers with lease-local session bindings.
        limit = min(limit, 4)
    if indexed is None:
        indexed = usage_owners.ready(conn)

    # Filter before limiting. The former global LIMIT 500 permanently hid
    # older rows behind already attempted rows and other workers' leases.
    def pages(query, *whose):
        cursor = (today + "Z", "", 0)
        while True:
            batch = conn.execute(query, (today, since, by_request, MAX_ATTEMPTS, now_ts, now_ts,
                                         thread_windows, by_request, *whose, *cursor)).fetchall()
            if not batch:
                return
            yield from batch
            last = batch[-1]
            cursor = last["day"], last["task_id"], last["part"]

    def eligible():
        if not indexed:
            return pages(_EVERY_PART, worker_id)
        own = pages(_OWN_PARTS, worker_id, now_ts, now_ts)
        if not conn.execute("""SELECT 1 FROM usage_part_worker INDEXED BY usage_part_open
                               WHERE open=1 AND worker_id IS NULL LIMIT 1""").fetchone():
            return own
        return heapq.merge(own, pages(_UNASSIGNED, worker_id), reverse=True,
                           key=lambda r: (r["day"], r["task_id"], r["part"]))

    out, tasks = [], {}
    for row in eligible():
        if len(out) >= limit:
            break
        task = tasks.get(row["task_id"])
        if task is None:
            task = _task(conn, row["task_id"], with_result=False)
            tasks[row["task_id"]] = task = (task, leases(conn, task) if task else [])
        task, parts = task
        if not task or not 0 <= row["part"] < len(parts):
            continue
        lease, worker, adapter = parts[row["part"]]
        if worker != worker_id or adapter != row["adapter"] or type(lease) is not int:
            continue   # another machine's run is never offered, nor read
        span = window(conn, task["id"], lease)
        if not span:
            continue
        out.append(dict(task_id=task["id"], part=row["part"], executor_lease=lease, adapter=adapter,
                        session=_session(conn, task, worker, adapter, final=row["part"] == len(parts) - 1),
                        since=span[0],
                        until=span[1] or task["finished_at"]))
        if thread_windows and adapter == "codex" and len(parts) == 1:
            if peer := usage_threads.neighbor(conn, task, lease, worker):
                out[-1]["previous"] = peer
    return out


# -- reports -----------------------------------------------------------------------------------------

def _note(conn, report, worker_id, state, at, retry_at=None):
    conn.execute("""INSERT INTO usage_backfill(task_id,part,worker_id,executor_lease,attempts,last_at,state)
        VALUES(?,?,?,?,1,?,?) ON CONFLICT(task_id,part) DO UPDATE SET attempts=attempts+1,
        last_at=excluded.last_at,state=excluded.state,worker_id=excluded.worker_id,
        executor_lease=excluded.executor_lease""",
        (report["task_id"], report["part"], worker_id, report["executor_lease"], retry_at or at, state))
    return state


def _mismatch(conn, row, report, worker_id, at):
    if row["estimated_amount"] is None:
        _reason(conn, row, "usage_mismatch")
    # Reopen legacy mismatches once under the new request-aware scanner.
    _note(conn, report, worker_id, "checked_mismatch", at, _later(at))
    return "usage_mismatch"


def _wire_counts(values):
    return (isinstance(values, list) and len(values) == 5 and all(map(_count, values))
            and sum(values[2:]) <= values[0])


def _check_threads(days):
    """Each new checkpoint starts a distinct thread, even for equal models/days."""
    current = end = child = None
    for index, day in enumerate(days):
        if "baseline" in day or "end_total" in day:
            if index and (not day.get("child") or (end is not None and current is not None and current != end)):
                return False
            if day.get("child") and not {"baseline", "end_total"} <= day.keys():
                return False
            current, end = day.get("baseline"), day.get("end_total")
            child = bool(day.get("child"))
        if child is not None and ("requests" not in day or bool(day.get("child")) != child):
            return False
        if current is not None:
            for call in day["requests"]:
                current = [n + v for n, v in zip(current, call)]
    return end is None or current is None or current == end


def _valid(report):
    if (not isinstance(report, dict) or report.keys() - {"task_id", "part", "executor_lease", "adapter",
                                                         "status", "models", "days", "previous_lease"}
            or not isinstance(report.get("task_id"), str) or type(report.get("part")) is not int
            or type(report.get("executor_lease")) is not int or report.get("adapter") not in ("codex", "claude_code")
            or report.get("status") not in ("ok", "no_session", "mismatch", "no_records", "bad_usage",
                                            "ambiguous_model")):
        return False
    models = report.get("models", [])
    days = report.get("days", [])
    if (not isinstance(models, list) or len(models) > run_models.MAX_MODELS
            or not all(isinstance(m, str) and run_models.MODEL_RE.fullmatch(m) for m in models)
            or not isinstance(days, list) or len(days) > session_usage.MAX_REQUESTS):
        return False
    codex = report["adapter"] == "codex"
    if "previous_lease" in report and (not codex or type(report["previous_lease"]) is not int
                                       or not 0 < report["previous_lease"] < report["executor_lease"]):
        return False
    keys = ({"day", "input_tokens", "cached_input_tokens", "output_tokens"} if codex else
            {"day", "model", "input_tokens", "output_tokens", "cache_read", "cache_write_5m", "cache_write_1h"})
    count = 0
    for d in days:
        if not isinstance(d, dict) or not _day(d.get("day")):
            return False
        if "requests" in d:
            fields = (("input_tokens", "output_tokens", "cached_input_tokens") if codex else
                      ("input_tokens", "output_tokens", "cache_read", "cache_write_5m", "cache_write_1h"))
            bounds = {"baseline", "end_total"} if codex else set()
            if (any(not _wire_counts(d[k]) for k in bounds if k in d)
                    or not keys <= d.keys() <= keys | {"requests", "model", "child"} | bounds
                    or not isinstance(d["requests"], list) or not d["requests"]
                    or ("model" in d and d["model"] not in models)
                    or ("child" in d and (d["child"] is not True or "model" not in d))):
                return False
            count += len(d["requests"])
            if count > session_usage.MAX_REQUESTS:
                return False
            for r in d["requests"]:
                if (not isinstance(r, list) or len(r) != 5 or not all(map(_count, r))
                        or (codex and r[2] + r[3] + r[4] > r[0])):
                    return False
            if [sum(col) for col in zip(*d["requests"])][:len(fields)] != [d[k] for k in fields]:
                return False
        elif d.keys() != keys:
            return False
        if not all(_count(d[k]) for k in keys - {"day", "model"}):
            return False
        if codex and d["cached_input_tokens"] > d["input_tokens"]:
            return False
        if not codex and d["model"] not in models:
            return False
    if codex and not _check_threads(days):
        return False
    if report["status"] == "ok" and not {"days", "models"} <= report.keys():
        return False
    return True


def remember(conn, task_id, lease, worker, data, adapter="codex"):
    """Bind the private completion to this generation, before a possible quota requeue."""
    if not isinstance(data, dict) or data.keys() - {"status", "models", "days"}:
        return
    report = dict(data, task_id=task_id, part=0, executor_lease=lease, adapter=adapter)
    if (adapter == "codex" and isinstance(data.get("days"), list)
            and any(isinstance(d, dict) and "baseline" in d for d in data["days"]) and not _valid(report)):
        # A contradictory numeric window must not silently fall back to
        # charging the full thread. Retain only the error, not invalid data.
        report = dict(task_id=task_id, part=0, executor_lease=lease, adapter=adapter, status="bad_usage")
    if (_valid(report) and all("/" not in m for m in report.get("models", ()))
            and (report["status"] != "ok" or all("requests" in d for d in report["days"]))):
        conn.execute("INSERT OR IGNORE INTO usage_lease_reports VALUES(?,?,?,?)",
                     (lease, task_id, worker, json.dumps(report, separators=(",", ":"))))


def _entries(days, codex, models):
    """Normalize either wire version. Only individual receipts prove context."""
    entries = []
    for d in days:
        if codex:
            requests = d.get("requests", [[d["input_tokens"], d["output_tokens"], d["cached_input_tokens"], 0, 0]])
            for counts in requests:
                entries.append(usage_costs._codex_entry(d["day"], d.get("model") or models[0],
                                                         counts, single="requests" in d))
        else:
            for counts in d.get("requests", [[d["input_tokens"], d["output_tokens"], d["cache_read"],
                                              d["cache_write_5m"], d["cache_write_1h"]]]):
                entry = dict(day=d["day"], model=d["model"], tokens=counts)
                if "requests" in d:
                    entry["context_tokens"] = sum(counts) - counts[1]
                entries.append(entry)
    return entries


def _sums(entries, codex):
    raw, out, read, five, hour, half, long = (
        sum(e["tokens"][i] for e in entries if len(e["tokens"]) > i) for i in range(7))
    write = five + hour + half + long
    return [raw + (read + write if codex else 0), out, read, write, raw + out + read + write]


def message_totals(entries):
    """Message ledger counts include writes whose TTL is still unproven."""
    totals = _sums(entries, False)
    outstanding = sum(e.get("unresolved_writes", 0) for e in entries)
    totals[3] += outstanding
    totals[4] += outstanding
    return totals


def _codex_prefix(entries, original):
    """A turn-only subtotal must end on a whole request, with every known counter intact."""
    total = 0
    for i, entry in enumerate(entries):
        total += sum(entry["tokens"])
        if total >= original[4]:
            return total == original[4] and all(v is None or v == n for v, n in zip(
                original, _sums(entries[:i + 1], True)))
    return False


def _base(name):
    return name.removesuffix("[1m]").removesuffix("[1M]") if isinstance(name, str) else None


def cumulative_prefixes(old, requests, original):
    """Prove that every old Codex turn was a running total of this exact
    ordered request stream. Neither equal anonymous calls nor just matching
    the final total proves a replay. Callers bind the worker and lease.
    """
    if len(old) < 2 or not requests or any("quote" in e for e in old):
        return False
    if any("context_tokens" not in e for e in requests):
        return False
    if len({(e["model"], e["day"]) for e in (*old, *requests)}) != 1:
        return False
    if any("context_tokens" in e or len(e["tokens"]) not in (5, 7) for e in old):
        return False
    known = list(original)
    if known[3] is None:
        known[3] = 0
    if _sums(old, True) != known:
        return False
    prefix, cursor = [0] * 5, 0
    for turn in old:
        target = _sums([turn], True)
        if target[-1] <= prefix[-1]:
            return False
        while cursor < len(requests) and prefix[-1] < target[-1]:
            delta = _sums([requests[cursor]], True)
            if not delta[-1]:
                return False
            prefix = [v + n for v, n in zip(prefix, delta)]
            cursor += 1
        if prefix != target:
            return False
    return cursor == len(requests)


def _ledger_counts(wire):
    raw, out, read, half, long = wire
    return [raw, out, read, half + long, raw + out]


def _normalized(turn):
    if not isinstance(turn, (list, tuple)) or len(turn) != 5:
        return
    values = list(turn)
    if values[3] is None:
        values[3] = 0
    if (not all(map(_count, values)) or values[0] + values[1] != values[4]
            or values[2] + values[3] > values[0]):
        return
    return values


def thread_proof(days, turns, baseline):
    """Prove every turn against a strict prefix, including appended turns.
    Parent-only rollups exclude child requests. Each child's own endpoints
    have already been checked by _valid before its calls can be added.
    """
    if baseline is None or not turns:
        return False
    calls = (r for d in days if not d.get("child") for r in d["requests"])
    # Some CLIs include children in the final summary. Subtract only
    # independently reconciled child calls, and only when both possible
    # endpoints are known. Never allocate children across unknown turns.
    root = _ledger_counts(days[0]["end_total"]) if "end_total" in days[0] else None
    prefix = baseline
    for index, turn in enumerate(turns):
        target = _normalized(turn)
        if root and target and index == len(turns)-1 and target != root:
            inclusive = list(root)
            for day in days:
                if day.get("child"):
                    for call in day["requests"]:
                        inclusive = [a + b for a, b in zip(inclusive, _ledger_counts(call))]
            if inclusive != target:
                return False
            target = root
        if not target or prefix[-1] >= target[-1]:
            return False
        while prefix[-1] < target[-1]:
            call = next(calls, None)
            if call is None or not (call[0] or call[1]):
                return False
            prefix = [a + b for a, b in zip(prefix, _ledger_counts(call))]
        if prefix != target:
            return False
    return next(calls, None) is None and (root is None or root == prefix)


def _audit(meter, task, part, original, turns):
    raw = dict(adapter="codex", entries=meter.entries, incomplete=meter.incomplete, turns=turns)
    meter.replay_history = (task["id"], part, json.dumps(original), json.dumps(raw), task["finished_at"])


def _unpriced(meter, reason):
    meter.entries.clear()
    meter.requests.clear()
    meter.headers.clear()
    meter.unsplit.clear()
    meter.incomplete, meter.reason = True, reason


def settle_session(conn, task, part, meter, original, turns=()):
    """Before the first booking only. A CLI may include its children or report just the parent."""
    if meter.adapter not in ("codex", "claude_code") or not meter.lease:
        return original
    codex = meter.adapter == "codex"
    trusted = codex and not getattr(meter, "invalid_rollup", False) and not getattr(meter, "result_only", False)
    if trusted and turns:
        meter.thread_endpoint = _normalized(turns[-1])
    receipt = conn.execute("""SELECT report FROM usage_lease_reports
        WHERE executor_lease=? AND task_id=? AND worker_id=?""", (meter.lease, task["id"], meter.worker)).fetchone()
    report = token_usage.parse(receipt[0]) if receipt else {}
    valid = (_valid(report) and report["adapter"] == meter.adapter and report["status"] == "ok"
             and report["days"] and all("requests" in d for d in report["days"]))
    baseline = None
    first = report["days"][0] if valid else {}
    if codex and not first.get("child") and any(first.get("baseline", [])) and (not turns or not trusted):
        _unpriced(meter, "usage_mismatch" if turns else "no_usage")
        return original
    if trusted and turns:
        if not first.get("child") and "baseline" in first:
            baseline = _ledger_counts(first["baseline"])
        else:
            baseline = usage_threads.previous(conn, task, meter.lease, meter.worker)
    if not valid:
        if codex and report.get("status") == "bad_usage":
            _unpriced(meter, "usage_mismatch")
            return original
        if baseline and any(baseline) and (not receipt or report.get("status") in ("no_session", "no_records")):
            delta = usage_threads.window_delta([_normalized(t) for t in turns], baseline)
            if delta:
                _audit(meter, task, part, original, turns)
                _unpriced(meter, "no_context")
                if original[3] is None and not delta[3]:
                    delta[3] = None
                return delta
        return original
    span = window(conn, task["id"], meter.lease)
    if not span or any(not span[0][:10] <= d["day"] <= (span[1] or task["finished_at"])[:10]
                       for d in report["days"]):
        return original
    known = _lease_models(task, meter.worker, meter.lease, meter.adapter)
    known.update(e["model"] for e in meter.entries)
    models = report["models"] or list(known)
    if not models or None in known or (len(models) > 1 and not all(d.get("model") for d in report["days"])):
        return original
    entries = _entries(report["days"], codex, models)
    if not set(map(_base, known)) <= {_base(e["model"]) for e in entries}:
        return original
    expected = _sums(entries, codex)
    if max(expected) >= 2**60:
        return original

    def agrees(values):
        return all(v is None or v == n for v, n in zip(original, values))

    # Inclusive summaries are replaced, never added. Only an exact match to
    # the primary counters permits adding separately linked child calls.
    if baseline and thread_proof(report["days"], turns, baseline):
        if "end_total" in first:
            meter.thread_endpoint = _ledger_counts(first["end_total"])
        if any(baseline) or len(turns) > 1:
            _audit(meter, task, part, original, turns)
    elif (baseline and (any(baseline) or len(turns) > 1)) or (
            codex and not baseline and turns and not agrees(expected) and "end_total" in first
            and not first.get("child") and _ledger_counts(first["end_total"]) != _sums(
                _entries([d for d in report["days"] if not d.get("child")], True, models), True)):
        _unpriced(meter, "usage_mismatch")
        return original
    elif (codex and not meter.incomplete and not any(d.get("child") for d in report["days"])
            and cumulative_prefixes(meter.entries, entries, original)):
        # Startup recovery calls this function on the read-only queue
        # connection. Record the audit copy only if publication wins.
        _audit(meter, task, part, original, turns)
    elif not agrees(expected):
        primary = [d for d in report["days"] if not d.get("child")]
        if not primary:
            return original
        if not agrees(_sums(_entries(primary, codex, models), codex)):
            # An interrupted final turn can be present only in the session.
            # Accept the tail solely when the earlier whole calls prove the
            # entire observed prefix. Never extend a historical settlement.
            if not codex or not original[4] or original[4] >= expected[4]:
                return original
            if not _codex_prefix(entries, original):
                return original
    if codex and original[3] is None and not expected[3]:
        expected[3] = None
    meter.entries, meter.incomplete, meter.reason = entries, False, None
    meter.requests.clear()
    meter.headers.clear()
    meter.session = True
    return expected


def _ledger(conn, task_id, part):
    from server import price_refresh
    return conn.execute(f"""SELECT {price_refresh._LEDGER} FROM task_tokens k
        LEFT JOIN usage_usd u USING(task_id,part) WHERE k.task_id=? AND k.part=?""", (task_id, part)).fetchone()


def _lease_models(task, worker, lease, adapter):
    """Models this lease itself confirmed (Codex completions and rollout report; Claude stream)."""
    if adapter == "codex":
        names = {f[3] for f in usage_costs.confirmations(task) if f[0] == worker and f[1] == lease}
        names |= usage_costs.rollout_models(task, worker, lease)
        return names
    names = set()
    for record in run_models.load({"run_models": task["run_models"]}) or []:
        if (record.get("adapter") == "claude_code" and record.get("worker_id") == worker
                and record.get("lease") in (f"e{lease}", task["leased_at"])):
            for field in ("models", "usage"):
                if isinstance(record.get(field), list):
                    names.update(m for m in record[field] if isinstance(m, str))
    return names


def ingest(conn, worker_id, reports, at, *, by_request=False, thread_windows=False):
    if not isinstance(reports, list) or len(reports) > MAX_REPORTS:
        return []
    results = []
    for r in reports:
        if not _valid(r):
            results.append("invalid")
            continue
        results.append(_one(conn, worker_id, r, at))
        if thread_windows and r["adapter"] == "codex" and results[-1] != "forbidden":
            conn.execute("INSERT OR IGNORE INTO usage_thread_review VALUES(?,?)", (r["task_id"], r["part"]))
        if by_request and results[-1] != "forbidden":
            conn.execute("INSERT OR IGNORE INTO usage_request_review VALUES(?,?)", (r["task_id"], r["part"]))
    return results


def _replay_totals(conn, report):
    """Proof for correcting a legacy overcount. Require identical identified
    completions, including model and counters, inside this exact lease."""
    adapter = report["adapter"]
    lease = report["executor_lease"]
    seen, all_turns, unique = {}, [], []
    for row in conn.execute("""SELECT kind,payload,executor_lease FROM events
            WHERE task_id=? AND id>? AND kind IN
            ('leased','requeued','lease_returned','failed','cancelled','succeeded','stdout')
            ORDER BY id""", (report["task_id"], lease)):
        if row["kind"] != "stdout":
            break
        obj = token_usage.parse(row["payload"])
        values = token_usage.counts(obj, adapter)
        if not values:
            continue
        if row["executor_lease"] != lease or "role" in obj or "tool_call_id" in obj:
            return
        key = codex_reporting._key(obj, "turn_id") if adapter == "codex" else obj.get("uuid")
        all_turns.append(values)
        if isinstance(key, str) and 0 < len(key) <= 128:
            if key in seen:
                if seen[key] != obj:
                    return
                continue
            seen[key] = obj
        unique.append(values)
    if len(unique) < len(all_turns):
        return token_usage.lease_sums(adapter, all_turns), token_usage.lease_sums(adapter, unique)


def _one(conn, worker_id, report, at):
    task = _task(conn, report["task_id"])
    if not task:
        return "forbidden"
    parts = leases(conn, task)
    part = report["part"]
    if (not 0 <= part < len(parts) or parts[part] != (report["executor_lease"], worker_id, report["adapter"])):
        return "forbidden"   # wrong worker, wrong lease, or a part this lease does not own
    if report["adapter"] == "codex" and (report.get("previous_lease") or report.get("days")):
        from server import usage_receipts, price_refresh
        row = conn.execute(f"""SELECT {price_refresh._LEDGER},l.generation FROM task_tokens k
            JOIN usage_ledger l USING(task_id,part) JOIN usage_usd u USING(task_id,part)
            WHERE k.task_id=? AND k.part=? AND u.amount IS NULL AND k.tokens>0""",
                           (task["id"], part)).fetchone()
        first = (report.get("days") or [{}])[0]
        if not row and any(first.get("baseline", [])):
            # Without a closing turn a resumed thread normally has no proof
            # of its delta. A lost worker can still supply both endpoints
            # and every intervening call (checked by _check_threads).
            prior = _ledger(conn, task["id"], part)
            if not (prior and prior["incomplete"] and "end_total" in first and not first.get("child")
                    and token_usage.parse(prior["evidence"]).get("interrupted_tokens") == 0):
                return "kept"
        if row and row["incomplete"]:
            try:
                plan = usage_receipts.prepare(conn, row, external=report, posted_at=at)
            except (KeyError, ValueError, TypeError, ArithmeticError, RecursionError, IndexError):
                return "kept"  # a corrupt historical row cannot abort the rest of the batch
            if plan:
                with conn.transaction() if hasattr(conn, "transaction") else nullcontext():
                    if not usage_receipts.publish(conn, plan):
                        return "kept"
                    state = "priced" if plan[2][0][1] is not None else "needs_requests"
                    return _note(conn, report, worker_id, state, at, _later(at))
            if report.get("days") and any(report["days"][0].get("baseline", [])):
                _note(conn, report, worker_id, "checked_mismatch", at, _later(at))
                return "usage_mismatch"
    replay = None
    if report["status"] == "ok":
        row = _ledger(conn, task["id"], part)
        if (row and row["amount"] is None and row["tokens"]
                and row["reason"] in ("usage_mismatch", "no_context", "no_usage")):
            # Only a lower total could prove a legacy replay. Avoid reading
            # stdout for the ordinary same-token context/TTL repair.
            codex = report["adapter"] == "codex"
            total = sum(d["input_tokens"] + d["output_tokens"] + (0 if codex else
                        d["cache_read"] + d["cache_write_5m"] + d["cache_write_1h"]) for d in report["days"])
            if total < row["tokens"]:
                replay = _replay_totals(conn, report)
    # Replay and lease validation above are read-only. Serialize just one
    # settlement at a time, re-reading the row after acquiring the writer.
    with conn.transaction() if hasattr(conn, "transaction") else nullcontext():
        state = _apply(conn, worker_id, report, at, task, replay=replay)
        if state == "kept":
            current = _ledger(conn, task["id"], part)
            if current and current["incomplete"]:
                _note(conn, report, worker_id, "kept", at)
        return state


def _apply(conn, worker_id, report, at, task, *, replay=None):
    part = report["part"]
    row = _ledger(conn, task["id"], part)
    if row is None or row["adapter"] != report["adapter"]:
        return "forbidden"
    codex = report["adapter"] == "codex"
    context = row["reason"] == "no_context"
    if row["present"] is None or row["reason"] in ("bad_time", "evidence_conflict", "no_execution"):
        return "kept"
    old = token_usage.parse(row["evidence"])
    refine = (report["status"] == "ok" and report.get("days") and
              all("requests" in d for d in report["days"]) and usage_costs.needs_requests(old))
    if not row["incomplete"] and not refine:
        return "kept"
    if not context and not refine and row["reason"] not in ("no_model", "no_usage", "pending", "no_rate", "usage_mismatch"):
        return "kept"
    partial = row["amount"] is not None
    if partial and not all("requests" in d for d in report.get("days", [])):
        return "kept"
    if partial or context or (codex and row["reason"] in ("pending", "no_rate") and old.get("entries")):
        try:
            if (not partial and old.get("incomplete")) or usage_costs.evidence_issue(row, old, task):
                return "kept"
        except (ValueError, TypeError, ArithmeticError, KeyError):
            return "kept"
    status = report["status"]
    original = [row[k] for k in usage_costs.COUNTERS]
    delivered = old.get("interrupted_tokens")
    if delivered is not None and (not _count(delivered) or row["evidence_key"] != usage_costs._evidence_key(
            task["id"], part, row["day"], original, old)):
        return "kept"
    lease = report["executor_lease"]
    empty = status == "no_records" or (status == "ok" and not any(
        d["input_tokens"] or d["output_tokens"] or (not codex and
        (d["cache_read"] or d["cache_write_5m"] or d["cache_write_1h"])) for d in report["days"]))
    if (not partial and codex and (empty or status == "no_session")
            and row["reason"] in ("no_context", "pending", "no_rate")):
        if not old.get("incomplete") and not usage_costs.evidence_issue(row, old, task):
            old["context_unavailable"] = True
            usage_costs.save_evidence(conn, task["id"], part, old, key=row["evidence_key"], previous=row, posted_at=at)
            if _ledger(conn, task["id"], part)["estimated_amount"] is not None:
                return _note(conn, report, worker_id, "estimated", at, _later(at))
    if empty:
        # Only a run that ended without success, with nothing metered in this lease, is proven free.
        if (row["orders"] and task["status"] in ("failed", "cancelled")
                and all(n in (None, 0) for n in original)
                and not conn.execute("""SELECT 1 FROM events WHERE task_id=? AND id>?
                    AND kind IN ('leased','lease_returned','requeued') LIMIT 1""", (task["id"], lease)).fetchone()
                and not conn.execute("""SELECT 1 FROM events WHERE task_id=? AND id>? AND kind='stdout'
                    AND payload LIKE '%usage%' LIMIT 1""", (task["id"], lease)).fetchone()
                and not has_activity(conn, task["id"], lease)
                and mark_no_execution(conn, task["id"], part, report["adapter"], "session_empty")):
            return _note(conn, report, worker_id, "no_execution", at)
        return _note(conn, report, worker_id, "no_records", at, _later(at))
    if status != "ok":
        return _note(conn, report, worker_id, status, at, _later(at))
    span = window(conn, task["id"], lease)
    if not span:
        return "forbidden"
    lease_day, end = span[0][:10], span[1] or task["finished_at"]
    if any(not lease_day <= d["day"] <= min(row["day"], end[:10]) for d in report["days"]):
        return _note(conn, report, worker_id, "bad_time", at, _later(at))
    models = report["models"]
    known = _lease_models(task, worker_id, lease, report["adapter"])
    split = all("requests" in d for d in report["days"])
    if (context or delivered is not None) and not split:
        return _note(conn, report, worker_id, "needs_requests", at, _later(at))
    if codex:
        prior = {e["model"] for e in old.get("entries", []) if isinstance(e, dict) and "model" in e}
        if not models and len(known) == 1 and None not in known:
            models = list(known)
        if not models or (len(models) > 1 and (not split or any(not d.get("model") for d in report["days"]))):
            return _note(conn, report, worker_id, "ambiguous_model", at, _later(at))
        attributed = {d.get("model", models[0]) for d in report["days"]}
        conflict = (known | prior) - attributed
    else:
        conflict = set(map(_base, known)) - {_base(d["model"]) for d in report["days"]}
    if conflict:
        if row["estimated_amount"] is None:
            _reason(conn, row, "no_model")
        return _note(conn, report, worker_id, "model_conflict", at)
    entries = _entries(report["days"], codex, models)
    expected = _sums(entries, codex)
    cumulative = (codex and split and not partial and len(models) == 1
                  and not any(d.get("child") for d in report["days"])
                  and usage_costs._valid_entries(old, row["day"], "codex") and not old["incomplete"]
                  and cumulative_prefixes(old["entries"], entries, original))
    # A final turn reached the server before the worker disappeared. Prove
    # that every recorded call is in the session, retaining its frozen quote.
    prefix = bool(delivered) and delivered == original[4]
    if prefix and codex:
        if old.get("entries"):
            matched = (_sums(old["entries"], True) == [v or 0 for v in original]
                       and _refine(old["entries"], entries, writes_unknown=original[3] is None, allow_tail=True))
        else:
            matched = (not partial and len(models) == 1 and None not in original[:3]
                       and not any(d.get("child") for d in report["days"]) and _codex_prefix(entries, original))
        if not matched:
            return _mismatch(conn, row, report, worker_id, at)
    elif codex and split and old.get("entries") and not old.get("incomplete") and len(models) == 1:
        if not cumulative and not _refine(old["entries"], entries, writes_unknown=original[3] is None):
            return _mismatch(conn, row, report, worker_id, at)
    elif not codex and (prefix or old.get("source") == "messages") and split and not old.get("open"):
        if not _preserve_messages(old["entries"], entries):
            return "kept"
    elif partial and not _preserve(old["entries"], entries):
        if codex or not _preserve_nonwrites(old["entries"], entries):
            return "kept"
    if row["reason"] == "usage_mismatch" and codex and not split:
        return _mismatch(conn, row, report, worker_id, at)
    corrected = cumulative
    # _preserve consumes one matching request for each frozen receipt. A
    # later complete session can cover further calls but never add the
    # earlier subtotal twice, nor lower any of its ledger counters.
    extends = ((prefix or old.get("source") == "messages") and split
               and all(v <= n if v is not None else codex for v, n in zip(original, expected))
               and (old.get("open") or (prefix if codex else message_totals(old["entries"]) == original)))
    if not (cumulative or extends) and any(known is not None and known != n for known, n in zip(original, expected)):
        if (not replay or row["amount"] is not None or replay[0] != original
                or (codex and not split) or any(v != n and not (codex and i == 3 and v is None and not n)
                    for i, (v, n) in enumerate(zip(replay[1], expected)))):
            return _mismatch(conn, row, report, worker_id, at)
        corrected = True
    filled = expected.copy()
    if any(n >= 2**60 for n in filled):
        return "invalid"
    if codex and original[3] is None and not expected[3]:
        filled[3] = None   # Codex ledgers keep an absent write subset absent
    if filled != original:
        changed = conn.execute("""UPDATE task_tokens SET input_tokens=?,output_tokens=?,cache_read=?,
            cache_write=?,tokens=? WHERE task_id=? AND part=? AND input_tokens IS ? AND output_tokens IS ?
            AND cache_read IS ? AND cache_write IS ? AND tokens IS ?""",
            (*filled, task["id"], part, *original)).rowcount
        if not changed:
            return "kept"
        if corrected:
            conn.execute("INSERT OR IGNORE INTO usage_replay_history VALUES(?,?,?,?,?)",
                         (task["id"], part, json.dumps(original), row["evidence"], at))
            delta = original[4] - filled[4]
            conn.execute("""UPDATE project_token_days SET tokens=tokens-?
                WHERE project=? AND day=? AND tokens>=?""",
                (delta, row["project"] or "default", row["day"], original[4]))
        elif (original[4] is None or extends) and filled[4]:
            conn.execute("""INSERT INTO project_token_days VALUES(?,?,?)
                ON CONFLICT(project,day) DO UPDATE SET tokens=tokens+excluded.tokens""",
                (row["project"] or "default", row["day"], filled[4] - (original[4] or 0)))
    evidence = dict(adapter=report["adapter"], entries=entries, incomplete=False, source="session")
    key = usage_costs._evidence_key(task["id"], part, row["day"], filled, evidence)
    usage_costs.save_evidence(conn, task["id"], part, evidence, key=key, previous=row, posted_at=at)
    done = conn.execute("SELECT amount,evidence_key FROM usage_usd WHERE task_id=? AND part=?",
                        (task["id"], part)).fetchone()
    if delivered is not None and done and done[1] == key and filled[4] > delivered and row["host"]:
        # The live counters advance on result/turn.completed, unlike the
        # daily ledger which also counts open messages. Replace the marker
        # and post only the missing difference in this same transaction.
        delta = filled[4] - delivered
        conn.execute("""INSERT INTO project_tokens(project,host,adapter,tokens) VALUES(?,?,?,?)
            ON CONFLICT(project,host,adapter) DO UPDATE SET tokens=tokens+excluded.tokens""",
            (row["project"] or "default", row["host"], row["adapter"], delta))
        conn.execute("""INSERT INTO adapter_usage(host,adapter,used_tokens) VALUES(?,?,?)
            ON CONFLICT(host,adapter) DO UPDATE SET used_tokens=used_tokens+excluded.used_tokens""",
            (row["host"], row["adapter"], delta))
    return _note(conn, report, worker_id, "priced" if done and done[0] is not None else "unquoted", at)


def _preserve_messages(old, entries):
    """Consume each previously observed call once, including unpriced calls."""
    available = list(entries)
    settled = []
    for prior in old:
        writes = prior.get("unresolved_writes", 0)
        if not writes and "context_tokens" not in prior:
            # An earlier closed result can span several requests. Consume
            # the same-day/model prefix only if all five fields agree.
            prefix = []
            remaining = list(prior["tokens"][:5])
            for call in available:
                if not any(remaining):
                    break
                if call["day"] == prior["day"] and call["model"] == prior["model"]:
                    remaining = [n - v for n, v in zip(remaining, call["tokens"])]
                    prefix.append(call)
                    if min(remaining) < 0:
                        return False
            if any(remaining):
                return False
            for call in prefix:
                available.remove(call)
            if "quote" in prior:
                settled.append(prior)
            else:
                settled.extend(prefix)
            continue
        match = next((e for e in available if e["day"] == prior["day"] and e["model"] == prior["model"]
                      and (e["tokens"] == prior["tokens"] if not writes else
                           e["tokens"][:3] == prior["tokens"][:3] and sum(e["tokens"][3:]) == writes)), None)
        if not match:
            return False
        available.remove(match)
        if "quote" not in prior:
            settled.append(match)
        elif writes:
            settled.extend((prior, dict(model=match["model"], day=match["day"],
                                        receipt_context=match["context_tokens"],
                                        tokens=[0, 0, 0, *match["tokens"][3:]])))
        else:
            settled.append(prior)
    entries[:] = settled + available
    return True


def _preserve_nonwrites(old, entries):
    """A complete request file may provide only the missing write split.

    Keep frozen non-write receipts as-is. Subtract paid writes within each
    day/model only when none were already booked (no ambiguous allocation).
    """
    from collections import Counter

    def totals(rows):
        values = Counter()
        for entry in rows:
            for i, n in enumerate(entry["tokens"][:3]):
                values[entry["day"], entry["model"], i] += n
        return values

    if (not old or any("quote" not in e or any(e["tokens"][3:]) for e in old)
            or totals(old) != totals(entries)):
        return False
    writes = [dict(model=e["model"], day=e["day"], tokens=[0, 0, 0, *e["tokens"][3:]],
                   receipt_context=e["context_tokens"])
              for e in entries if any(e["tokens"][3:]) and "context_tokens" in e]
    if not writes or _sums(old + writes, False) != _sums(entries, False):
        return False
    entries[:] = old + writes
    return True


def _preserve(old, entries):
    available = list(entries)
    for prior in old:
        if "quote" not in prior:
            continue
        matching = [e for e in available if e["day"] == prior["day"] and e["model"] == prior["model"]]
        if "context_tokens" in prior:
            matching = [e for e in matching if e["tokens"] == prior["tokens"]][:1]
        if not matching:
            return False
        totals = [sum(col) for col in zip(*(e["tokens"] for e in matching))]
        if totals + [0] * (7 - len(totals)) != prior["tokens"] + [0] * (7 - len(prior["tokens"])):
            return False
        for entry in matching:
            entry["quote"] = prior["quote"]
            available.remove(entry)
    return True


def _refine(old, entries, *, writes_unknown, allow_tail=False):
    """Match each recorded turn in order, not just its grand total.
    A frozen short turn can be split only at exactly the same rates."""
    pos = 0
    for prior in old:
        before = pos
        left = list(prior["tokens"]) + [0] * (7 - len(prior["tokens"]))
        while pos < len(entries) and (pos == before or any(left)):
            entry = entries[pos]
            if entry["model"] != prior["model"]:
                return False
            counts = entry["tokens"]
            if writes_unknown and "quote" not in prior and not any(prior["tokens"][5:]):
                # Old CLI rollups can omit both write fields. Reconcile their
                # inclusive input first, then retain the session's TTL split.
                counts = [counts[0] + sum(counts[5:]), *counts[1:5], 0, 0]
            left = [a - b for a, b in zip(left, counts)]
            if min(left) < 0:
                return False
            if "quote" in prior:
                if prior["day"] != entry["day"]:
                    return False
                entry["quote"] = prior["quote"]
            pos += 1
        if any(left) or pos == before or ("context_tokens" in prior and pos - before != 1):
            return False
    return allow_tail or pos == len(entries)


def _reason(conn, row, reason):
    conn.execute("""UPDATE usage_usd SET reason=?,reviewed=1,pending=0,estimated_amount=NULL WHERE task_id=? AND part=?
        AND amount IS NULL AND evidence IS ? AND reason IS ?""",
        (reason, row["task_id"], row["part"], row["evidence"], row["reason"]))


def _later(at):
    from datetime import datetime, timezone
    try:
        stamp = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return at
    return (stamp + timedelta(seconds=RETRY_SECONDS)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sweep_idle(conn, stop):
    """Background, once per row: an unpriced lease of a finished run in which no agent ever started."""
    conn.execute("CREATE TABLE IF NOT EXISTS usage_idle_checked(task_id TEXT, part INTEGER, "
                 "PRIMARY KEY(task_id,part)) WITHOUT ROWID")
    while not stop.is_set():
        source, reason, order = usage_owners.gaps(conn, "no_usage")
        batch = conn.execute(f"""SELECT k.task_id,k.part,k.adapter FROM {source}
            WHERE {reason} AND u.amount IS NULL AND u.incomplete=1 AND k.tokens IS NULL
              AND k.input_tokens IS NULL AND k.output_tokens IS NULL AND k.cache_read IS NULL
              AND k.cache_write IS NULL
              AND NOT EXISTS (SELECT 1 FROM usage_idle_checked c WHERE c.task_id={order}.task_id AND c.part={order}.part)
            ORDER BY {order}.task_id,{order}.part LIMIT 50""").fetchall()
        if not batch:
            return
        tasks = {}
        for row in batch:
            if stop.is_set():
                return
            task_id, part = row[0], row[1]
            conn.execute("INSERT OR IGNORE INTO usage_idle_checked VALUES(?,?)", (task_id, part))
            if task_id not in tasks:
                task = _task(conn, task_id)
                tasks[task_id] = leases(conn, task) if task else []
            parts = tasks[task_id]
            if 0 <= part < len(parts) and idle_lease(conn, task_id, parts[part][0]):
                mark_no_execution(conn, task_id, part, row[2], "not_started")


# -- task_tokens.member_id for rows settled before the column existed -----------------------------------

MEMBER_BATCH = 16
MEMBER_FILL_KEY = "usage:task_tokens_member_id_v1"


def fill_members(conn, stop):
    """Copy tasks.submitter_member_id, including removed members. Missing task or identity becomes ''.
    The tasks are read before the write lock is taken, and each batch is its own short transaction.
    Only NULL rows are touched, so it can stop anywhere and run again."""
    # Without a completion marker even the no-op check scans the entire ledger on every startup.
    if conn.execute("SELECT 1 FROM meta WHERE key=?", (MEMBER_FILL_KEY,)).fetchone():
        return
    last = 0
    columns, join = "t.submitter_member_id,t.submitter_email", ""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_usage'").fetchone():
        columns = "coalesce(t.submitter_member_id,d.submitter_member_id),coalesce(t.submitter_email,d.submitter_email)"
        join = "LEFT JOIN deleted_usage d ON d.id=k.task_id"
    while not stop.is_set():
        batch = conn.execute(f"""SELECT k.rowid,{columns},k.task_id,k.part
            FROM task_tokens k LEFT JOIN tasks t ON t.id=k.task_id {join}
            WHERE k.rowid>? AND k.member_id IS NULL ORDER BY k.rowid LIMIT ?""", (last, MEMBER_BATCH)).fetchall()
        if not batch:
            conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,CURRENT_TIMESTAMP)", (MEMBER_FILL_KEY,))
            return
        updates = [(member or "", rowid, task, part) for rowid, member, _, task, part in batch]
        removed = {(member, email, member) for _, member, email, _, _ in batch if member and email}
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Keep the fast rowid lookup but never attribute a reused rowid to the old order.
            conn.executemany("""UPDATE task_tokens SET member_id=?
                WHERE rowid=? AND task_id IS ? AND part IS ? AND member_id IS NULL""", updates)
            # Members removed before removed_members existed: their address is still on their tasks.
            conn.executemany("""INSERT OR IGNORE INTO removed_members(member_id,email) SELECT ?,?
                WHERE NOT EXISTS (SELECT 1 FROM members WHERE instance_id=?)""", removed)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        last = batch[-1][0]
        stop.wait(0.04)   # let the server's own writes in


def start_members(path, stop):
    """Once per start, off the event loop: whose each part is (usage_owners), then the member of each. Answers and
    reports are right before it finishes (candidates, token_usage._member_sql)."""
    def run():
        background.lower_priority()
        while not stop.is_set():
            try:
                with usage_maintenance.connection(path) as conn:
                    usage_owners.fill(conn, stop, MAX_ATTEMPTS)
                    fill_members(conn, stop)
                    usage_maintenance.finished(conn, "members", stop)
                    return
            except sqlite3.Error as exc:
                print(f"usage member backfill failed: {type(exc).__name__}", flush=True)
                stop.wait(60)

    if path and path != ":memory:":
        threading.Thread(target=run, name="usage-members", daemon=True).start()
