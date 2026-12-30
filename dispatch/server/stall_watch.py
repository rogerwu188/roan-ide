"""an earlier change (2026-12-19): a running task that looks stuck - deterministic detection and a notice to its dispatcher.

Warning only. Nothing here stops, pauses, requeues, redirects or times out a task, or touches a process.

Rule (fixed in code, every number below is a constant):

  achievement_at = max(actual start of this round, last new commit, last real delivered file, last append output)
      - actual start: the worker's `started` event for this lease (else leased_at)
      - commit: tasks.last_commit_at (a HEAD change the worker saw, or a confirmed push), per lease
      - file: tasks.last_artifact_at (an output stored) or the worker saying outputs/ got a new artifact (content
        never seen in this round; stamped with the server's clock when it arrives)
      - append: a private follow-up's speech or tool step, excluding accounting
      Heartbeats, lease renewals and ordinary main-turn output never move it.
  quiet = now - achievement_at > QUIET_S (strictly more than 30 minutes)
  suspected = status running AND quiet AND at least one of
      proc_stopped    the executor's main process was in state T in >= PROC_STOP_SAMPLES samples in a row
      self_query      >= SELF_QUERY_MIN queries of this very task (structured tool call / parsed command) in WINDOW_S
      not_your_task   >= NOT_YOUR_TASK_MIN task-API calls answered with the 403 NOT_YOUR_TASK structure in WINDOW_S
      repeat_commands one group of 1..8 shell commands repeated back to back >= REPEAT_ROUNDS times (A B C x5);
                      waiting commands (sleep, watch, ar.py wait) are polling and are not counted
  No evidence (an older worker that sends no signals, signals older than SIGNAL_TTL_S) -> nothing is reported, and
  the view says so ("none") instead of claiming the task is fine.

Once the executor of this round has ended (server/finishing.py: agent_done_at) nothing is reported either: the rule is
about the executor, and what the worker still pushes or uploads has its own progress.

Evidence: only the worker running this round (event kind `stall_signals`, worker/stall_signals.py), from the
executor's own structured tool calls and results, its main process and its outputs/. A request to the server
proves nothing about who sent it (a user, an admin, another session on the same machine), so requests are never
counted. The signals are taken out of the event batch before anything else looks at it: they are never stored as
events, never counted as tokens, quota, model, progress, renewal, running state or output tail. A report is used only
when it carries this round's proof (attempt + leased_at, as the lease gave them) on a live lease, and only its
whitelisted integers / booleans; any other field or type -> the report is dropped whole.

Rounds: everything is per lease (attempt + leased_at). A retry is a new round and starts clean; the view says
which round and whether it is a retry. The heartbeat time is shown next to it, marked as not counting.

Notice: the first time a round is found suspected, a `stall_suspected` receipt goes to whoever submitted the task
(read with list_events) and, when the task named a notify session, a ticket to that inbox. Once per episode. When a
new commit / file arrives, `stall_cleared` follows (only after a suspected notice). When only the evidence goes away
the view shows it cleared (evidence_gone) without a notice, and without a new achievement the same round is not
announced again (no flapping).
"""
import json
from datetime import datetime, timezone
from typing import Optional

from common.executors import STARTUP_SILENCE_S
from server import finishing

QUIET_S = 1800
WINDOW_S = 1800
SELF_QUERY_MIN = 5
NOT_YOUR_TASK_MIN = 3
REPEAT_ROUNDS = 5
PROC_STOP_SAMPLES = 2
SIGNAL_TTL_S = 300

EVENT = "stall_signals"
REASONS = ("proc_stopped", "self_query", "not_your_task", "repeat_commands")
REASON_TEXT = {
    "startup_timeout": "执行器启动后无输出，疑似本机外接盘无响应",
    "proc_stopped": "执行器主进程处于停止状态（T）",
    "self_query": "执行器重复查询当前任务",
    "not_your_task": "反复收到 403 NOT_YOUR_TASK",
    "repeat_commands": "同一组命令反复执行",
}
CLEARED_TEXT = {"append": "追加有新输出", "commit": "有新提交", "file": "有新交付文件", "evidence_gone": "停滞迹象已消失",
                "finished": "任务已结束"}
RULE_TEXT = (f"无进展超过 {QUIET_S // 60} 分钟，且主进程连续 {PROC_STOP_SAMPLES} 次处于 T 状态、"
             f"{WINDOW_S // 60} 分钟内查询当前任务至少 {SELF_QUERY_MIN} 次、收到 403 NOT_YOUR_TASK 至少 "
             f"{NOT_YOUR_TASK_MIN} 次或命令连续重复至少 {REPEAT_ROUNDS} 轮时告警。")

SCHEMA = """
CREATE TABLE IF NOT EXISTS stall_watch(
 task_id TEXT PRIMARY KEY, attempt INT, leased_at TEXT, started_at TEXT,
 signals TEXT, signals_at TEXT, file_at TEXT,
 state TEXT NOT NULL DEFAULT 'none', reasons TEXT, flagged_at TEXT, flag_base TEXT,
 cleared_at TEXT, cleared_by TEXT, notified_at TEXT, notified_n INT NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS stall_watch_state ON stall_watch(state);
"""

# The only fields a worker report may hold, with their types.
SIGNAL_INTS = ("v", "proc_stopped_samples", "self_queries", "not_your_task", "repeat_rounds", "repeat_cycle",
               "commands", "window_s")
SIGNAL_BOOLS = ("proc_stopped", "proc_seen", "outputs_changed")
# Fields of tasks the rule reads (the sweep selects only these).
TASK_FIELDS = "id, kind, status, attempt, leased_at, worker_id, lease_expires_at, last_commit_at, last_artifact_at, " \
              "last_heartbeat_at"


def epoch(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None


def clean_signals(payload) -> Optional[dict]:
    """A report of only whitelisted integers / booleans (bounded), else None (the whole report is dropped)."""
    if not isinstance(payload, dict) or not payload or len(payload) > len(SIGNAL_INTS) + len(SIGNAL_BOOLS):
        return None
    out = {}
    for k, v in payload.items():
        if k in SIGNAL_INTS and isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1_000_000:
            out[k] = v
        elif k in SIGNAL_BOOLS and isinstance(v, bool):
            out[k] = v
        else:
            return None
    return out if "v" in out else None


def split(events: list) -> tuple:
    """(everything else, the stall reports): the reports never reach the generic event handling."""
    rest, reports = [], []
    for e in events:
        (reports if isinstance(e, dict) and e.get("kind") == EVENT else rest).append(e)
    return rest, reports


def _same_round(row, t) -> bool:
    return bool(row) and row["attempt"] == int(t.get("attempt") or 0) and \
        (row["leased_at"] or "") == (t.get("leased_at") or "")


def _row(db, t: dict) -> dict:
    """This round's row; a new lease (retry or another worker) starts a clean one."""
    row = db.one("SELECT * FROM stall_watch WHERE task_id=?", t["id"])
    if _same_round(row, t):
        return row
    db.run("""INSERT INTO stall_watch(task_id, attempt, leased_at) VALUES(?,?,?)
              ON CONFLICT(task_id) DO UPDATE SET attempt=excluded.attempt, leased_at=excluded.leased_at,
              started_at=NULL, startup_at=NULL, startup_output=NULL, launch_at=NULL,
              signals=NULL, signals_at=NULL, file_at=NULL, append_at=NULL, state='none', reasons=NULL,
              flagged_at=NULL, flag_base=NULL, cleared_at=NULL, cleared_by=NULL, notified_at=NULL, notified_n=0""",
           t["id"], int(t.get("attempt") or 0), t.get("leased_at") or "")
    return db.one("SELECT * FROM stall_watch WHERE task_id=?", t["id"])


def take_signals(db, t: dict, owner, reports: list, ts: str) -> int:
    """Store the last valid report of this round. owner: the request's WorkerIn (worker_id, attempt, leased_at).
    Needs the round proof (both given and equal to the task's), a running task and a lease that has not run out.
    Returns how many reports were used (0 or more)."""
    if not reports or t.get("kind", "run") != "run" or t.get("status") != "running":
        return 0
    if owner.attempt is None or owner.leased_at is None or owner.attempt != t.get("attempt") or \
            owner.leased_at != t.get("leased_at") or owner.worker_id != t.get("worker_id"):
        return 0
    if not t.get("lease_expires_at") or t["lease_expires_at"] <= ts:
        return 0
    good = [s for s in (clean_signals(e.get("payload")) for e in reports) if s is not None]
    if not good:
        return 0
    _row(db, t)
    changed = any(s.get("outputs_changed") for s in good)
    db.run("UPDATE stall_watch SET signals=?, signals_at=?, file_at=CASE WHEN ? THEN ? ELSE file_at END "
           "WHERE task_id=?", json.dumps(good[-1]), ts, 1 if changed else 0, ts, t["id"])
    return len(good)


def on_append(db, t, ts):
    _row(db, t)
    db.run("UPDATE stall_watch SET append_at=? WHERE task_id=?", ts, t["id"])


def on_started(db, t: dict, events: list, ts: str) -> None:
    """The actual start of this round: the first `started` event of the lease."""
    if any(isinstance(e, dict) and e.get("kind") in ("stdout", "stderr") for e in events):
        db.run("UPDATE stall_watch SET startup_output=1 WHERE task_id=? AND attempt=? AND leased_at=? "
               "AND startup_output IS NULL", t["id"], t["attempt"], t["leased_at"])
    if not any(isinstance(e, dict) and e.get("kind") == "started" for e in events):
        return
    row = _row(db, t)
    if not row["started_at"]:
        db.run("UPDATE stall_watch SET started_at=? WHERE task_id=?", ts, t["id"])


def evaluate(t: dict, row: Optional[dict], ts: str) -> dict:
    """Pure rule. t: TASK_FIELDS of the task (and agent_done_at when its executor has ended); row: its stall_watch row
    or None; ts: now."""
    now_e = epoch(ts) or 0.0
    row = dict(row) if _same_round(row, t) else {}
    candidates = [("start", row.get("started_at") or t.get("leased_at")), ("commit", t.get("last_commit_at")),
                  ("file", t.get("last_artifact_at")), ("file", row.get("file_at")),
                  ("append", row.get("append_at"))]
    base_from, base_at, base_e = None, None, None
    for name, value in candidates:
        e = epoch(value)
        if e is not None and (base_e is None or e > base_e):
            base_from, base_at, base_e = name, value, e
    quiet_s = int(now_e - base_e) if base_e is not None else None
    sig, fresh = {}, False
    if row.get("signals"):
        try:
            sig = clean_signals(json.loads(row["signals"])) or {}
        except ValueError:
            sig = {}
        at = epoch(row.get("signals_at"))
        fresh = bool(sig) and at is not None and 0 <= now_e - at <= SIGNAL_TTL_S
    if not fresh:
        sig = {}
    n = {"proc_stopped_samples": sig.get("proc_stopped_samples", 0) if sig.get("proc_stopped") else 0,
         "self_queries": sig.get("self_queries", 0), "not_your_task": sig.get("not_your_task", 0),
         "repeat_rounds": sig.get("repeat_rounds", 0), "repeat_cycle": sig.get("repeat_cycle", 0)}
    reasons = []
    if n["proc_stopped_samples"] >= PROC_STOP_SAMPLES:
        reasons.append("proc_stopped")
    if n["self_queries"] >= SELF_QUERY_MIN:
        reasons.append("self_query")
    if n["not_your_task"] >= NOT_YOUR_TASK_MIN:
        reasons.append("not_your_task")
    if n["repeat_rounds"] >= REPEAT_ROUNDS:
        reasons.append("repeat_commands")
    running = t.get("kind", "run") == "run" and t.get("status") == "running"
    ended = bool(t.get("agent_done_at"))
    startup = running and not ended and row.get("startup_at") and not row.get("startup_output")
    if startup:
        base_at, base_from = row["startup_at"], "start"
        quiet_s = int(now_e - epoch(base_at))
        reasons = ["startup_timeout"]
        fresh = True
    quiet = not ended and quiet_s is not None and (quiet_s >= STARTUP_SILENCE_S if startup else quiet_s > QUIET_S)
    return {"suspected": bool(running and quiet and reasons), "reasons": reasons if running and quiet else [],
            "quiet": quiet, "quiet_s": quiet_s, "achievement_at": base_at, "achievement_from": base_from,
            "counts": n, "evidence": "worker" if fresh else "none", "signals_at": row.get("signals_at"),
            "running": running}


def limit_warning(t: dict, ts: str) -> str:
    """Annotate details and notices without changing the stall rule or its deduplication."""
    start, now = epoch(t.get("leased_at")), epoch(ts)
    if t.get("status") not in ("leased", "running") or start is None or now is None:
        return ""
    warnings = []
    last = max(start, epoch(t.get("last_output_at")) or start)
    for field, since, label in (("timeout_s", start, "已运行"), ("idle_timeout_s", last, "无进展")):
        seconds = t.get(field) or 0
        if field == "idle_timeout_s" and t.get("agent_done_at"):
            continue   # the executor has ended: its silence says nothing
        if seconds > 0 and now - since > seconds:
            duration = f"{seconds // 60} 分钟" if seconds % 60 == 0 else f"{seconds} 秒"
            warnings.append(f"{label}超过设定的 {duration}")
    return "，".join(warnings)


def view(db, t: dict, ts: str) -> Optional[dict]:
    """`stall` in get_task_status / GET /v1/tasks/{id}: run tasks once leased. Safe metadata only."""
    if t.get("kind", "run") != "run" or not t.get("leased_at"):
        return None
    row = db.one("SELECT * FROM stall_watch WHERE task_id=?", t["id"])
    ev = evaluate(t, row, ts)
    stored = dict(row) if _same_round(row, t) else {}
    state = stored.get("state") or "none"
    if ev["suspected"]:
        state = "suspected"
    elif state == "suspected":
        state = "cleared" if ev["running"] else "ended"
    if state == "none" and ev["running"] and ev["evidence"] == "none":
        state = "no_evidence"   # an older worker, or nothing reported lately: not judged, not "fine"
    reasons = ev["reasons"] or (json.loads(stored["reasons"]) if stored.get("reasons") and state != "none" else [])
    startup = "startup_timeout" in reasons
    attempt = int(t.get("attempt") or 0)
    return {"suspected": ev["suspected"], "state": state, "reasons": reasons,
            "limit_warning": limit_warning(t, ts),
            "reason_text": "；".join(REASON_TEXT[r] for r in reasons if r in REASON_TEXT),
            "since": stored.get("flagged_at"), "cleared_at": stored.get("cleared_at"),
            "cleared_by": stored.get("cleared_by"), "cleared_text": CLEARED_TEXT.get(stored.get("cleared_by") or ""),
            "notified_at": stored.get("notified_at"),
            "quiet_s": ev["quiet_s"], "quiet_threshold_s": STARTUP_SILENCE_S if startup else QUIET_S, "achievement_at": ev["achievement_at"],
            "achievement_from": ev["achievement_from"], "counts": ev["counts"], "evidence": ev["evidence"],
            "round": attempt + 1, "retry": attempt > 0,
            "heartbeat_at": t.get("last_heartbeat_at"), "heartbeat_counts": False,
            "warn_only": True, "rule": ("执行器环境检查超时，启动后至少 3 分钟无输出"
                                          if startup else RULE_TEXT)}


def annotate(db, tasks: list) -> None:
    """Task lists: the stored state (what the last sweep found), one indexed query for the whole page.
    After finishing.annotate."""
    flagged = {r["task_id"]: r for r in db.all(
        "SELECT task_id, attempt, leased_at, reasons FROM stall_watch WHERE state='suspected'")} if tasks else {}
    for t in tasks:
        r = flagged.get(t["id"])
        hit = t.get("status") == "running" and not t.get("agent_done_at") and _same_round(r, t)
        t["stall_suspected"] = hit
        t["stall_reasons"] = json.loads(r["reasons"] or "[]") if hit else []


def _notice(t: dict, ev: dict, kind: str, cleared_by: Optional[str] = None) -> dict:
    attempt = int(t.get("attempt") or 0)
    data = {"round": attempt + 1, "retry": attempt > 0, "worker_id": t.get("worker_id"),
            "quiet_s": ev["quiet_s"], "achievement_at": ev["achievement_at"],
            "achievement_from": ev["achievement_from"], "counts": ev["counts"], "warn_only": True}
    if kind == "stall_suspected" and "startup_timeout" in ev["reasons"]:
        data.update(reasons=ev["reasons"], message=REASON_TEXT["startup_timeout"] + "（仅告警）")
    elif kind == "stall_suspected":
        data.update(reasons=ev["reasons"], message="疑似停滞：" +
                    "；".join(REASON_TEXT[r] for r in ev["reasons"]) + f"。已连续 {ev['quiet_s'] // 60} 分钟无新提交或交付文件。")
    else:
        data.update(cleared_by=cleared_by, message="停滞告警已解除：" + CLEARED_TEXT.get(cleared_by or "", ""))
    return data


def sweep(db, ts: str, write) -> list:
    """Reaper step (every few seconds): only running run tasks (status index) and rows marked suspected (state
    index), only the fields the rule needs; a write transaction only on a transition. write(t, ts, kind, data)
    sends a receipt to that task's own submitter. Returns [(task_id, kind)] for what was sent."""
    sent = []
    running = db.all(f"SELECT {TASK_FIELDS} FROM tasks WHERE status='running' AND kind='run'")
    finishing.annotate(db, running)
    ids = [t["id"] for t in running]
    rows = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in db.all(f"SELECT * FROM stall_watch WHERE task_id IN ({','.join('?' * len(part))})", *part):
            rows[r["task_id"]] = r
    flagged = {r["task_id"] for r in db.all("SELECT task_id FROM stall_watch WHERE state='suspected'")}
    by_id = {t["id"]: t for t in running}
    over = [tid for tid in flagged if tid not in by_id or not _same_round(rows.get(tid), by_id[tid])]
    for tid in over:   # finished, requeued or a new lease: that episode is over, no notice
        db.run("UPDATE stall_watch SET state='ended', cleared_at=?, cleared_by='finished' "
               "WHERE task_id=? AND state='suspected'", ts, tid)
    for t in running:
        row = rows.get(t["id"])
        ev = evaluate(t, row, ts)
        was = row["state"] if _same_round(row, t) else "none"
        if ev["suspected"] and was == "suspected":
            if json.loads(row["reasons"] or "[]") != ev["reasons"]:
                db.run("UPDATE stall_watch SET reasons=? WHERE task_id=?", json.dumps(ev["reasons"]), t["id"])
            continue
        if not ev["suspected"] and was != "suspected":
            continue
        with db.conn.transaction():
            full = db.one("SELECT * FROM tasks WHERE id=? AND status='running' AND kind='run'", t["id"])
            if not full or full["attempt"] != t["attempt"] or full["leased_at"] != t["leased_at"]:
                continue   # moved on meanwhile: the next sweep sees the new round
            full.update(finishing.of(db, full))
            row = _row(db, full)
            ev = evaluate(full, row, ts)
            if ev["suspected"] and row["state"] != "suspected":
                again = row["flag_base"] == ev["achievement_at"]   # nothing new since this round's last notice
                db.run("""UPDATE stall_watch SET state='suspected', reasons=?, flagged_at=?, flag_base=?,
                          cleared_at=NULL, cleared_by=NULL WHERE task_id=?""",
                       json.dumps(ev["reasons"]), ts, ev["achievement_at"], full["id"])
                if not again:
                    notice = _notice(full, ev, "stall_suspected")
                    if warning := limit_warning(full, ts):
                        notice["message"] += "，" + warning
                    write(full, ts, "stall_suspected", notice)
                    db.run("UPDATE stall_watch SET notified_at=?, notified_n=notified_n+1 WHERE task_id=?",
                           ts, full["id"])
                    sent.append((full["id"], "stall_suspected"))
            elif not ev["suspected"] and row["state"] == "suspected":
                by = ev["achievement_from"] if ev["achievement_at"] != row["flag_base"] and \
                    ev["achievement_from"] in ("commit", "file", "append") else "evidence_gone"
                db.run("UPDATE stall_watch SET state='cleared', cleared_at=?, cleared_by=? WHERE task_id=?",
                       ts, by, full["id"])
                if row["notified_at"] and by != "evidence_gone":   # recovered by real work: say so once
                    write(full, ts, "stall_cleared", _notice(full, ev, "stall_cleared", by))
                    sent.append((full["id"], "stall_cleared"))
    return sent
