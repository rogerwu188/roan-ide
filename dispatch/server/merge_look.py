"""Is a delivery in the main branch already? Asked of a terminal where the server cannot read the repository itself.

The server's patrol (merge_reconcile.py) compares every open request with the newest main. Private repositories are
often readable only with a terminal's own login, and then the patrol found nothing, for ever. Such a comparison is
handed to one online terminal, which runs the very same check read only (worker/main_look.py). Terminals collect it
with the long poll they already keep open (/w/repo-checks), so an answer arrives in seconds.

An answer changes only the rows it was asked about, and only while they are unchanged. The scheduler decides, the
terminal reports commit ids. `now` is the check when somebody opens the approval or agrees: it never waits longer
than told, and an answer that comes later still counts.
"""
import json
import threading
import time
import uuid

from fastapi import Depends
from pydantic import BaseModel, Field

from server import merge_execution as jobs, merge_reconcile as patrol, project_repositories

FEATURE = "merge_look_v1"
MAX_ROWS = 64
PENDING_S = 300        # an open question is not asked again before this
KEEP_S = 86400
BLIND_S = 1800         # the server could not read this repository: do not wait for it again before this
OPEN_S = 20            # the dialog
AGREE_S = 8            # 「同意」
FRESH_S = 60           # compared a moment ago: agreeing does not look again
SCHEMA = """
CREATE TABLE IF NOT EXISTS merge_looks(
 ticket TEXT PRIMARY KEY, worker_id TEXT NOT NULL, project TEXT NOT NULL, repo TEXT NOT NULL, main TEXT,
 rows TEXT NOT NULL, preview INTEGER NOT NULL DEFAULT 0, sweep INTEGER NOT NULL DEFAULT 0, tip TEXT, created_at TEXT NOT NULL, sent_at TEXT,
 answered_at TEXT, status TEXT, answer TEXT);
CREATE INDEX IF NOT EXISTS merge_looks_open ON merge_looks(worker_id) WHERE sent_at IS NULL;
CREATE INDEX IF NOT EXISTS merge_looks_age ON merge_looks(created_at);
"""
FIELDS = ("line_id", "task_id", "project", "repo", "commit_sha", "base_commit", "branch", "state", "updated_at")

s = None
server_side = True     # tests have no network
_blind: dict = {}      # repo -> until when (monotonic) the server need not be waited for


# ---- asking a terminal ---------------------------------------------------------------------------------------

def terminal(repo):
    """The online terminal to ask: one that is known to read the repository, and not the one that failed last."""
    key = s.repo_access.key_of(repo)
    said = {r["worker_id"]: r["status"] for r in s.db.all("SELECT worker_id,status FROM repo_checks WHERE repo_key=?", key)}
    last = {r["worker_id"]: r for r in s.db.all(
        "SELECT worker_id,MAX(created_at) at,status FROM merge_looks WHERE repo=? GROUP BY worker_id", repo)}
    able = [w for w in s.online_executors() if s.has_feature(w, FEATURE) and said.get(w["id"]) != "denied"
            and not s.repo_denied({"repo": repo}, w)]
    good = [w for w in able if w["id"] not in last or last[w["id"]]["status"] in ("ok", "same")]
    return min(good, key=lambda w: (w["id"] not in last, said.get(w["id"]) != "ok"), default=None) or min(
        able, key=lambda w: last[w["id"]]["at"], default=None)


def ask(project, repo, main, rows, *, tip=None, preview=False, sweep=False):
    """Queue one comparison. -> its ticket, or None where nobody can be asked. sweep: these are all rows of the patrol."""
    rows = [{**{k: m[k] for k in FIELDS}, "ancestor_only": bool(m.get("ancestor_only"))} for m in rows[:MAX_ROWS]]
    if not rows:
        return None
    snapshot = json.dumps(rows, ensure_ascii=False)
    with s.db.conn.transaction():
        s.db.run("DELETE FROM merge_looks WHERE created_at<?", s.now(-KEEP_S))
        same = s.db.one("""SELECT ticket FROM merge_looks WHERE project=? AND repo=? AND main IS ? AND rows=? AND preview>=?
                           AND answered_at IS NULL AND created_at>?""", project, repo, main, snapshot, preview, s.now(-PENDING_S))
        if same:
            return same["ticket"]
        w = terminal(repo)
        if not w:
            return None
        ticket = uuid.uuid4().hex
        s.db.run("""INSERT INTO merge_looks(ticket,worker_id,project,repo,main,rows,preview,sweep,tip,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""", ticket, w["id"], project, repo, main, snapshot, preview, sweep, tip, s.now())
        s.db.conn.after_commit(s.repo_access.wake.notify)
    return ticket


def take(wid):
    """The comparisons waiting for this terminal, for its open poll."""
    if not s.db.one("SELECT 1 FROM merge_looks WHERE worker_id=? AND sent_at IS NULL", wid):
        return []
    out = []
    for r in s.db.all("""UPDATE merge_looks SET sent_at=? WHERE worker_id=? AND sent_at IS NULL AND created_at>?
                         RETURNING *""", s.now(), wid, s.now(-PENDING_S)):
        rows = [{k: m.get(k) for k in ("line_id", "commit_sha", "base_commit", "branch", "state", "ancestor_only")}
                for m in json.loads(r["rows"])]
        out.append({"ticket": r["ticket"], "repo": r["repo"], "main": r["main"], "rows": rows, "tip": r["tip"],
                    "preview": bool(r["preview"])})
    return out


def answer(wid, body):
    """What the terminal found. Whatever does not fit the question is ignored."""
    look = s.db.one("SELECT * FROM merge_looks WHERE ticket=? AND worker_id=? AND answered_at IS NULL", body.ticket, wid)
    if not look:
        return False
    asked = {m["line_id"]: m for m in json.loads(look["rows"])}
    ok, key = patrol.main_check.OID.fullmatch(body.tip or ""), (look["project"], look["repo"], look["main"])
    status = body.status if body.status in ("ok", "same") and ok else "error"
    if status == "same" and look["tip"] != body.tip:
        status = "error"
    if status == "same":
        patrol.compared(s, asked.values(), True)
    elif status == "ok":
        told = {r.line_id: r for r in body.rows if r.line_id in asked}
        for line, r in told.items():
            if r.how == "content" and asked[line].get("ancestor_only"):
                r.commit = None     # an older terminal compares contents anyway
            if r.commit and patrol.main_check.OID.fullmatch(r.commit) and r.how in ("ancestor", "content"):
                at = r.merged_at if r.merged_at and patrol.TIME.fullmatch(r.merged_at) else None
                patrol._record(s, asked[line], look["main"], r.commit, r.how, at)
        patrol.compared(s, [asked[line] for line, r in told.items() if not r.commit], True)
        # A request somebody turned down may have lost its branch since. The full passes ask for it again.
        if look["sweep"] and all(line in told or m.get("ancestor_only") for line, m in asked.items()):
            patrol._tips[key] = body.tip
    patrol.compared(s, asked.values(), False)
    shown = {k: v for k, v in (body.preview or {}).items() if k in ("status", "main_commit") and isinstance(v, str)}
    if shown.get("status") not in ("clean", "conflict", "changed"):
        shown = {}
    # Last: whoever waits for the ticket reads the finished state.
    s.db.run("UPDATE merge_looks SET answered_at=?,status=?,answer=? WHERE ticket=?", s.now(), status, json.dumps(shown),
             body.ticket)
    return True


# ---- right now -----------------------------------------------------------------------------------------------

def merged(m):
    row = s.db.one("SELECT state FROM merge_requests WHERE line_id=? AND commit_sha=?", m["line_id"], m["commit_sha"])
    return bool(row and row["state"] == "merged")


def _server(m, main, preview, out):
    """The server's own look. Runs beside the request, and records what it finds even if nobody waits any more."""
    try:
        row = dict(m)
        hits = patrol.inspect_remote(patrol.remote(m["repo"]), main, [row])
        if commit := hits.get(m["line_id"]):
            patrol._record(s, m, main, commit, row.get("how", "content"), row.get("merged_at"))
        elif row.get("checked"):
            patrol.compared(s, [m], True)
            if preview:
                out["preview"] = patrol.preview(m, main)
        out["read"] = bool(row.get("checked"))
    except Exception as exc:
        print(f"merge_look: {m['task_id']}: {type(exc).__name__}", flush=True)
    finally:
        if out.get("read"):
            _blind.pop(m["repo"], None)
        else:
            _blind[m["repo"]] = time.monotonic() + BLIND_S
        out["done"] = True


def now(m, seconds, preview=False):
    """Compare this one request with the newest main at once. -> {"merged", "preview"}
    The server and a terminal look side by side where the server was refused before."""
    if m["state"] == "merged" or not m["repo"] or patrol.busy(m):
        return {"merged": m["state"] == "merged", "preview": None}
    project_repositories.require(s.db, m["project"], m["repo"])
    m = s.db.one("SELECT * FROM merge_requests WHERE line_id=?", m["line_id"])
    main, end, own, ticket = jobs.main_branch(m["project"]), time.monotonic() + seconds, {}, None
    if server_side:
        threading.Thread(target=_server, args=(m, main, preview, own), daemon=True).start()
    else:
        own["done"] = True
    asked = False
    while True:
        if not asked and (own.get("done") and not own.get("read") or _blind.get(m["repo"], 0) > time.monotonic()):
            ticket, asked = ask(m["project"], m["repo"], main, [m], preview=preview), True
        if merged(m):
            return {"merged": True, "preview": None}
        if own.get("read"):
            return {"merged": False, "preview": own.get("preview")}
        found = ticket and s.db.one("SELECT * FROM merge_looks WHERE ticket=? AND answered_at IS NOT NULL", ticket)
        if found and found["status"] == "ok":
            return {"merged": merged(m), "preview": json.loads(found["answer"] or "{}") or None}
        if (own.get("done") and asked and (not ticket or found)) or time.monotonic() >= end or s.shutting_down():
            return {"merged": False, "preview": None}
        time.sleep(0.1)


class Row(BaseModel):
    line_id: str = Field(max_length=64)
    commit: str | None = Field(None, max_length=64)
    how: str | None = Field(None, max_length=16)
    merged_at: str | None = Field(None, max_length=32)


class LookIn(BaseModel):
    worker_id: str
    ticket: str = Field(max_length=64)
    status: str = Field(max_length=16)
    tip: str | None = Field(None, max_length=64)
    rows: list[Row] = Field(default_factory=list, max_length=MAX_ROWS)
    preview: dict | None = None


def mount(scheduler):
    global s
    s = scheduler

    @s.app.post("/w/merge-looks/answer", dependencies=[Depends(s.worker_auth)])
    def answered(body: LookIn):
        s.require_worker(body.worker_id)
        return {"ok": answer(body.worker_id, body)}
