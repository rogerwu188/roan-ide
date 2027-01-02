"""Compatibility decisions for enrolled workers. Only allowlisted identifiers reach the audit log."""
import contextvars
import json
import re
from dataclasses import dataclass, field

from server import retention
from common import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_access_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, first_at TEXT NOT NULL, last_at TEXT NOT NULL,
  rule TEXT NOT NULL, host TEXT NOT NULL, worker_ids TEXT NOT NULL,
  method TEXT NOT NULL, path TEXT NOT NULL, tool TEXT NOT NULL,
  project TEXT NOT NULL, target TEXT NOT NULL, task_id TEXT NOT NULL, object_id TEXT NOT NULL,
  inbox_host TEXT NOT NULL, status INTEGER NOT NULL, code TEXT NOT NULL, count INTEGER NOT NULL, hits TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS worker_access_recent ON worker_access_log(last_at);
CREATE INDEX IF NOT EXISTS worker_access_object ON worker_access_log(host,rule,path,task_id,first_at);
"""


def initialize(db, *, new_site):
    value = config.get("AGENT_RUNTIME_WORKER_ACCESS_MODE").strip().lower()
    if value not in ("audit", "enforce"):
        value = "enforce" if new_site else "audit"
    db.run("INSERT OR IGNORE INTO meta(key,value) VALUES('worker_access_mode',?)", value)


def mode(db):
    return db.one("SELECT value FROM meta WHERE key='worker_access_mode'")["value"]


def prune(db, now):
    retention.prune(db, "worker_access_log", "last_at<=?", now(-14 * 86400))


def identifier(value, pattern=r"[\w.:-]{1,160}"):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        return ""
    if re.search(r"(?i)(?:ark_|wkt_|enr_|ecc_|sk-|bearer|gh[pousr]_)", value):
        return ""
    return value


@dataclass
class Call:
    db: object
    now: object
    worker_id: str
    host: str
    method: str
    path: str
    tool: str
    project: str
    target: str
    task_id: str
    object_id: str
    seen: set = field(default_factory=set)
    denied: bool = False
    personal: bool = False


current = contextvars.ContextVar("worker_access", default=None)


def begin(db, now, user, method, path, *, tool="", params=None, project=None):
    """path is a server route template. Never store the raw URL, headers, tool arguments or request body."""
    p = params or {}
    ctx = Call(db, now, identifier(user.get("worker_id")), identifier(user.get("host")),
               method, path, tool, identifier(p.get("project") or project),
               identifier(p.get("target")), identifier(p.get("task_id"), r"t_[a-f0-9]{16}"),
               identifier(p.get("attachment_id") or p.get("aid") or p.get("worker_id") or p.get("host")))
    # Audit labels can be redacted. Enforce on the authenticated binding, even
    # when a host name cannot be written to the audit log.
    ctx.personal = bool(db.one("SELECT 1 FROM member_terminals WHERE host=?", user.get("host")))
    return current.set(ctx)


def auditing():
    ctx = current.get()
    return ctx is not None and not ctx.personal and mode(ctx.db) == "audit"


def observe(rule, status, code, *, task=None, project="", target="", task_id="", object_id="", tool=""):
    """Return True only when this new restriction should yield to pre-rollout checks."""
    ctx = current.get()
    if not auditing():
        return False
    # A denied route or task never reaches its response filters under enforcement.
    if ctx.denied and code in ("PROJECTS_FILTERED", "MACHINE_FILTERED"):
        return True
    if status >= 400:
        ctx.denied = True
    if task:
        task_id, project = task["id"], task.get("project") or "default"
        target = task.get("target") if task.get("kind") == "inbox" else ""
    if ctx.tool in ("ack_ticket", "done_ticket") or ctx.path in ("/v1/tasks/{task_id}/ack", "/v1/tasks/{task_id}/done"):
        rule = "M4"
    key = (ctx.host, rule, ctx.method, ctx.path, tool or ctx.tool, identifier(project) or ctx.project,
           identifier(target) or ctx.target, identifier(task_id, r"t_[a-f0-9]{16}") or ctx.task_id,
           identifier(object_id) or ctx.object_id)
    # A task can be looked up repeatedly during one receipt or one SSE stream.
    if key in ctx.seen:
        return True
    ctx.seen.add(key)
    db, now = ctx.db, ctx.now
    stamp = now()
    # Per-second counters keep both rolling totals exact at the edge of a one-hour row.
    second = stamp[:19]
    with db.conn.transaction():
        # A rebind or a handoff can turn a partial response into a denial within the same hour.
        row = db.one("""SELECT id,worker_ids,hits FROM worker_access_log
            WHERE host=? AND rule=? AND method=? AND path=? AND tool=? AND project=? AND target=?
              AND task_id=? AND object_id=? AND status=? AND code=? AND first_at>?
            ORDER BY first_at DESC LIMIT 1""", *key, status, code, now(-3600))
        if row:
            workers = sorted(set(json.loads(row["worker_ids"])) | {ctx.worker_id})
            hits = json.loads(row["hits"])
            hits[second] = hits.get(second, 0) + 1
            db.run("""UPDATE worker_access_log SET last_at=?,count=count+1,worker_ids=?,hits=? WHERE id=?""",
                   stamp, json.dumps(workers), json.dumps(hits), row["id"])
        else:
            # Capture the original recipient machine, even if an admin rebinds it later.
            binding = None
            if target and project:
                binding = db.one("""SELECT m.host FROM inbox_staff s
                    LEFT JOIN project_sessions p ON p.project=s.project AND p.name=s.target AND p.closed_at IS NULL
                    JOIN worker_meta m ON m.worker_id=COALESCE(s.bound_worker_id,p.worker_id)
                    WHERE s.project=? AND s.target=?""", project, target)
            db.run("""INSERT INTO worker_access_log(host,rule,method,path,tool,project,target,task_id,object_id,
                      first_at,last_at,worker_ids,inbox_host,status,code,count,hits)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                   *key, stamp, stamp, json.dumps([ctx.worker_id]), identifier((binding or {}).get("host")),
                   status, code, json.dumps({second: 1}))
    return True


def summary(db, now):
    day, week = now(-86400), now(-7 * 86400)
    # Only rows crossing a window edge require inspecting the counter breakdown.
    def total(window):
        return f"""SUM(CASE WHEN first_at>=? THEN count WHEN last_at<? THEN 0
                 ELSE (SELECT COALESCE(SUM(value),0) FROM json_each(hits) WHERE key>=?) END) AS {window}"""
    rows = db.all(f"""SELECT host,rule,MAX(last_at) AS last_at,{total('count_24h')},{total('count_7d')}
        FROM worker_access_log WHERE last_at>=? GROUP BY host,rule ORDER BY count_24h DESC,last_at DESC""",
        day, day, day[:19], week, week, week[:19], week)
    return {"mode": mode(db), "summary": [r for r in rows if r["rule"] != "RUN"],
            "already_denied": [r for r in rows if r["rule"] == "RUN"]}


def details(db, now, host, rule, hours, before, limit):
    query = """SELECT id,first_at,last_at,host,worker_ids,rule,method,path,tool,project,target,task_id,
               object_id,inbox_host,status,code,count,hits FROM worker_access_log WHERE last_at>=?"""
    if rule is None:
        query += " AND rule!='RUN'"
    cutoff = now(-hours * 3600)
    values = [cutoff]
    for clause, value in (("host=?", host), ("rule=?", rule), ("id<?", before)):
        if value is not None:
            query += " AND " + clause
            values.append(value)
    rows = db.all(query + " ORDER BY id DESC LIMIT ?", *values, limit + 1)
    for row in rows:
        row["worker_ids"] = json.loads(row["worker_ids"])
        hits = row.pop("hits")
        if row["first_at"] < cutoff:
            row["count"] = sum(v for k, v in json.loads(hits).items() if k >= cutoff[:19])
    return {"items": rows[:limit], "next_before": rows[limit - 1]["id"] if len(rows) > limit else None}
