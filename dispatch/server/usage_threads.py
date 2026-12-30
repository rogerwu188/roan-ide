"""Codex thread identity and raw turn checkpoints. Never use a mutable
session_key -> latest native ID mapping as a historical binding.
"""
import hashlib
import json

from common import codex_reporting, session_usage

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_thread_review(
    task_id TEXT, part INTEGER, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_codex_threads(
    lease INTEGER PRIMARY KEY, task_id TEXT NOT NULL, worker TEXT NOT NULL,
    fingerprint TEXT NOT NULL, endpoint TEXT);
CREATE INDEX IF NOT EXISTS usage_thread_sequence ON usage_codex_threads(fingerprint,lease);
"""


def bind(conn, task_id, lease, worker, native):
    if not isinstance(native, str) or not session_usage._SESSION.fullmatch(native):
        return
    fingerprint = hashlib.sha256(native.encode()).hexdigest()
    conn.execute("""INSERT OR IGNORE INTO usage_codex_threads(lease,task_id,worker,fingerprint)
                    VALUES(?,?,?,?)""", (lease, task_id, worker, fingerprint))


def record(conn, task_id, meter):
    if getattr(meter, "thread_endpoint", None):
        conn.execute("""UPDATE usage_codex_threads SET endpoint=?
            WHERE lease=? AND worker=? AND task_id=? AND endpoint IS NULL""",
                     (json.dumps(meter.thread_endpoint), meter.lease, meter.worker, task_id))


def previous(conn, task, lease, worker):
    """Nearest earlier lease by scheduler sequence. Never skip a missing
    endpoint, an overlap, or a move to a different executor.
    """
    prior = conn.execute("""SELECT p.task_id,p.worker,p.endpoint,p.lease
        FROM usage_codex_threads c JOIN usage_codex_threads p ON p.fingerprint=c.fingerprint
        WHERE c.lease=? AND c.task_id=? AND c.worker=? AND p.lease<c.lease
        ORDER BY p.lease DESC LIMIT 1""", (lease, task["id"], worker)).fetchone()
    if not prior or prior[1] != worker or not prior[2]:
        return
    if not compatible(conn, task["id"], lease, prior[0], prior[3]):
        return
    from server import usage_backfill as b
    try:
        return b._normalized(json.loads(prior[2]))
    except (TypeError, ValueError, RecursionError):
        return


def compatible(conn, task, lease, prior, earlier):
    # Host snapshots, not the worker's current configuration.
    return bool(conn.execute("""SELECT 1 FROM events a JOIN events b
        JOIN token_leases x ON x.event_id=a.id JOIN token_leases y ON y.event_id=b.id
        JOIN tasks p ON p.id=a.task_id
        WHERE a.id=? AND a.kind='leased' AND a.task_id=? AND b.id=? AND b.kind='leased'
        AND b.task_id=? AND a.id<b.id AND a.ts<=b.ts AND p.finished_at<=b.ts
        AND x.host=y.host AND x.host!=''""", (earlier, prior, lease, task)).fetchone())


def difference(end, start):
    if not start or not end:
        return
    delta = [v - n for v, n in zip(end, start)]
    if min(delta) >= 0 and delta[4] > 0 and delta[2] + delta[3] <= delta[0]:
        return delta


def window_delta(turns, baseline):
    previous = baseline
    for turn in turns:
        if not difference(turn, previous):
            return
        previous = turn
    return difference(previous, baseline)


def neighbor(conn, task, lease, worker):
    """Offer a pair of lease IDs for a local ID comparison. The key only
    narrows the search. The server's mutable sessions row is not proof.
    """
    if not task["session_key"] or not task["leased_at"]:
        return
    row = conn.execute("""SELECT t.id,t.worker_id,t.adapter,t.finished_at FROM tasks t
        CROSS JOIN events e ON e.task_id=t.id AND e.kind='leased'
        WHERE t.session_key=? AND t.id!=? AND t.kind='run' AND e.id<?
        ORDER BY e.id DESC LIMIT 1""", (task["session_key"], task["id"], lease)).fetchone()
    if not row or row[1] != worker or row[2] != "codex":
        return
    from server import usage_backfill as b
    claims = b.leases(conn, row)
    if (len(claims) != 1 or claims[0][1:] != (worker, "codex") or not claims[0][0]
            or not compatible(conn, task["id"], lease, row[0], claims[0][0])):
        return
    return dict(task_id=row[0], executor_lease=claims[0][0])


def checkpoints(conn, row, lease):
    """Recover the original turn boundaries, never a previously subtracted
    delta. A ledger containing several turns is not a thread endpoint.
    """
    from server import usage_backfill as b, usage_costs as c, token_usage as t
    original = [row[k] for k in c.COUNTERS]
    evidence = t.parse(row["evidence"])
    audit = conn.execute("SELECT counters,evidence FROM usage_replay_history WHERE task_id=? AND part=?",
                         (row["task_id"], row["part"])).fetchone()
    if audit:
        original, evidence = json.loads(audit[0]), t.parse(audit[1])
    known = b._normalized(original)
    if not known:
        return
    turns = evidence.get("turns")
    if not turns and (evidence.get("source") not in ("session", "receipts")
                      and c._valid_entries(evidence, row["day"], "codex")
                      and not evidence["incomplete"]
                      and all("input_bound" in v for v in evidence["entries"])):
        turns = [b._sums([e], True) for e in evidence["entries"]]
    if not turns:
        turns, seen = [], {}
        for kind, raw, generation in conn.execute("""SELECT kind,payload,executor_lease FROM events
                WHERE task_id=? AND id>? AND (kind IN ('leased','requeued','lease_returned','succeeded',
                'failed','cancelled') OR (kind='stdout' AND payload LIKE '%turn.completed%')) ORDER BY id""",
                                                  (row["task_id"], lease)):
            if kind != "stdout":
                break
            obj = t.parse(raw)
            if obj.get("type") != "turn.completed":
                continue
            if generation != lease or not codex_reporting.metadata(obj):
                return
            values = t.counts(obj, "codex")
            if not values or obj["usage"].get("total_tokens", values[4]) != values[4]:
                return
            key = codex_reporting._key(obj, "turn_id")
            if key and key in seen:
                if seen[key] != values:
                    return
                continue
            seen[key] = values
            turns.append(values)
    normalized = [b._normalized(turn) for turn in turns]
    if normalized and all(normalized) and t.lease_sums("codex", normalized) == known:
        return normalized


def historical_baseline(conn, task, lease, worker, matched=None):
    from server import usage_backfill as b
    saved = previous(conn, task, lease, worker)
    if saved is not None:
        return saved
    # Use the saved native ID even if the scheduler changed the session key.
    # task_resume is often removed when a standalone task becomes a chain.
    # In that case only a verified pair of local bindings can substitute.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='task_resume'").fetchone():
        return
    current = conn.execute("SELECT native_session_id FROM task_resume WHERE task_id=?", (task["id"],)).fetchone()
    peer = None
    if current and isinstance(current[0], str) and session_usage._SESSION.fullmatch(current[0]):
        prior = conn.execute("""SELECT t.id,t.worker_id,t.adapter,t.finished_at
            FROM task_resume r CROSS JOIN tasks t ON t.id=r.task_id
            CROSS JOIN events e ON e.task_id=t.id AND e.kind='leased'
            WHERE r.native_session_id=? AND r.task_id!=? AND e.id<?
            ORDER BY e.id DESC LIMIT 1""", (current[0], task["id"], lease)).fetchone()
        if prior:
            claims = b.leases(conn, prior)
            if (len(claims) != 1 or claims[0][1:] != (worker, "codex") or not claims[0][0]
                    or not compatible(conn, task["id"], lease, prior[0], claims[0][0])):
                return
            peer = dict(task_id=prior[0], executor_lease=claims[0][0])
    if not peer and matched:
        peer = neighbor(conn, task, lease, worker)
        if not peer or peer["executor_lease"] != matched:
            return
        other = conn.execute("SELECT native_session_id FROM task_resume WHERE task_id=?",
                             (peer["task_id"],)).fetchone()
        if other and current and other[0] != current[0]:
            return
    if not peer:
        return
    prior, earlier = peer["task_id"], peer["executor_lease"]
    if conn.execute("""SELECT 1 FROM usage_codex_threads a JOIN usage_codex_threads b
            WHERE a.lease=? AND b.lease=? AND a.fingerprint!=b.fingerprint""", (lease, earlier)).fetchone():
        return
    row = b._ledger(conn, prior, 0)
    if row and row["orders"] and row["adapter"] == "codex":
        turns = checkpoints(conn, row, earlier)
        if turns:
            return turns[-1]
