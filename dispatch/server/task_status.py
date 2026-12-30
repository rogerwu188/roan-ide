"""an earlier change (2026-12-18, 示例工位 13 GB / 示例工位 ~100 GB of old task directories nobody deleted): the facts a worker's cleanup
needs about the task directories it finds on its own disk, looked up in a batch (POST /w/tasks/status).

Only tasks the requesting worker leased are answered. Anything else (an id the server never had, a cleared row,
another worker's or another site's task) is listed under "unknown".
The worker decides with fixed rules (worker/cleanup.py: finished_verdict); here only facts."""
import json
import re
from datetime import datetime, timezone
from typing import Callable, Optional

from server import continuation, worker_access

TERMINAL = ("succeeded", "failed", "cancelled")
MAX_IDS = 250
TASK_ID = re.compile(r"t_[0-9a-f]{16}")


def _age_s(stamp: Optional[str], now: datetime) -> Optional[int]:
    """Seconds since an ISO time as the server stores it (…Z), computed here so the worker's clock does not matter."""
    if not stamp:
        return None
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return max(0, int((now - at).total_seconds()))


def _marks(n: int) -> str:
    return ",".join("?" * n)


def leased_tasks(db, worker_id: str, ids) -> set[str]:
    """Only scheduler-issued leases. A retry elsewhere doesn't erase an earlier local checkout."""
    if not ids or not worker_id:
        return set()
    return {r["task_id"] for r in db.all(
        f"""SELECT DISTINCT e.task_id FROM events e JOIN token_leases l ON l.event_id=e.id
            WHERE e.kind='leased' AND e.task_id IN ({_marks(len(ids))})
            AND CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.worker_id') END=?""",
        *ids, worker_id)}


def legacy_tasks(db, host, ids):
    """Pre-M8 ownership. Only used for the difference in audit mode, never for a foreign machine."""
    if not ids:
        return {}
    return {r["id"]: r for r in db.all(f"""SELECT id,kind,project FROM tasks t WHERE kind='run'
        AND id IN ({_marks(len(ids))}) AND (worker_id IN
        (SELECT id FROM workers WHERE host=? UNION SELECT worker_id FROM worker_meta WHERE host=?)
        OR EXISTS (SELECT 1 FROM events e JOIN token_leases l ON l.event_id=e.id
                   WHERE e.task_id=t.id AND l.host=?))""", *ids, host, host, host)}


def local_checkpoint(t, worker_id):
    """Find the last verified publication by this former holder, never a different worker's."""
    if t["worker_id"] == worker_id or not t.get("stops"):
        return
    try:
        stops = json.loads(t["stops"])
    except (ValueError, TypeError):
        return
    if isinstance(stops, list):
        cp = continuation.checkpoint([x for x in stops if isinstance(x, dict) and x.get("worker_id") == worker_id])
        if cp and cp["published"] and cp["reason"] in continuation.LIMIT_REASONS:
            return cp


def local_receipt(t, worker_id, final):
    cp = local_checkpoint(t, worker_id)
    return cp["commit_sha"] if cp else final


def lookup(db, worker_id: str, ids, session_keeps: Callable[[dict], bool] = None,
           receipt: Callable[[object], Optional[str]] = None, now: datetime = None, *, legacy_host=None,
           keeps_of: Callable[[list], Callable[[dict], bool]] = None) -> dict:
    """ids: bare task ids (t_<16 hex>). -> {"tasks": {id: facts}, "unknown": [id, ...]}.
    facts: status, finished_at, finished_age_s (None while not finished), outputs ("uploaded" | "pending" |
    "none"), continued (a later task continues from it), session_latest (its directory is where an open session
    goes on), session_busy (an order not finished yet goes on from it), receipt (the worker's own checkout/push
    receipt sha, for the directory named exactly like the task),
    keeps_of: session_keeps for all of these orders at once.
    repo (the task's repository as the server knows it, where a rescue push of a borrowed checkout goes)."""
    now = now or datetime.now(timezone.utc)
    wanted = sorted({i for i in ids if isinstance(i, str) and TASK_ID.fullmatch(i)})[:MAX_IDS]
    out, unknown = {}, []
    if not wanted:
        return {"tasks": out, "unknown": unknown}
    leased = leased_tasks(db, worker_id, wanted)
    if legacy_host:
        for tid, task in legacy_tasks(db, legacy_host, set(wanted) - leased).items():
            if worker_access.observe("M8", 200, "unknown", task=task):
                leased.add(tid)
    unknown = [tid for tid in wanted if tid not in leased]
    wanted = sorted(leased)
    if not wanted:
        return {"tasks": out, "unknown": unknown}
    rows = {r["id"]: r for r in db.all(
        f"""SELECT id, kind, status, worker_id, project, finished_at, session_key, psession, result, repo, stops FROM tasks
            WHERE id IN ({_marks(len(wanted))})""", *wanted)}
    continued = {r["continued_from"] for r in db.all(
        f"SELECT DISTINCT continued_from FROM tasks WHERE continued_from IN ({_marks(len(wanted))})", *wanted)}
    # an order not finished yet that goes on from this task: its session, the project session named after
    # it, or continue_from. The directory must still be there when that order starts.
    keys = sorted({r["session_key"] for r in rows.values() if r["session_key"]})
    live = f"status NOT IN ({_marks(len(TERMINAL))})"
    waiting = set()
    for column, values in (("continued_from", wanted), ("psession", wanted), ("session_key", keys)):
        if values:
            waiting |= {(column, r["v"]) for r in db.all(
                f"SELECT DISTINCT {column} v FROM tasks WHERE {column} IN ({_marks(len(values))}) AND {live}",
                *values, *TERMINAL)}
    outputs = {}
    for r in db.all(f"""SELECT task_id, status, COUNT(*) n FROM attachments
                        WHERE role='output' AND task_id IN ({_marks(len(wanted))}) GROUP BY task_id, status""",
                    *wanted):
        outputs.setdefault(r["task_id"], set()).add(r["status"])
    if keeps_of is not None:
        try:
            session_keeps = keeps_of([t for t in rows.values() if t["kind"] == "run" and t["status"] in TERMINAL])
        except Exception:
            def session_keeps(t):
                return True      # cannot tell: the directories stay
    for tid in wanted:
        t = rows.get(tid)
        if not t or t["kind"] != "run":
            unknown.append(tid)
            continue
        states = outputs.get(tid, set())
        # "deleted": uploaded and later expired or removed by its owner; it was uploaded all the same
        out_state = "pending" if "uploading" in states else ("uploaded" if states & {"ready", "deleted"} else "none")
        result = continuation.result(t)
        if result.get("outputs_delivery") in ("missing", "pending") or result.get("outputs_incomplete"):
            out_state = "pending"
        terminal = t["status"] in TERMINAL
        facts = {"status": t["status"], "finished_at": t["finished_at"] if terminal else None,
                 "finished_age_s": _age_s(t["finished_at"], now) if terminal else None,
                 "outputs": out_state, "continued": tid in continued, "session_latest": False}
        if isinstance(result.get("folder_hashes"), dict) and out_state == "uploaded":
            facts["folder_hashes"] = result["folder_hashes"]
        facts["session_busy"] = bool({("continued_from", tid), ("psession", tid),
                                      ("session_key", t["session_key"])} & waiting)
        if terminal and session_keeps is not None:
            try:
                facts["session_latest"] = bool(session_keeps(t))
            except Exception:
                facts["session_latest"] = True   # cannot tell: the directory stays
        facts["receipt"] = None
        if terminal and receipt is not None:
            try:
                facts["receipt"] = local_receipt(t, worker_id, receipt(t["result"])) or None
            except Exception:
                facts["receipt"] = None
        facts["repo"] = (t["repo"] or "").strip() or None
        out[tid] = facts
    return {"tasks": out, "unknown": unknown}
