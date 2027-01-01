"""Append-only IDE controls. The browser never writes worker frames or receives tool arguments."""
import json

from fastapi import APIRouter, Depends

from server import ide_cloud as api

ROOT = "/v1/live/{tid}/remote"
ONLINE = 35
SCHEMA = """
CREATE TABLE IF NOT EXISTS ide_remote_presence(
 id TEXT PRIMARY KEY, session TEXT NOT NULL, seen TEXT NOT NULL, approvals TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ide_remote_commands(
 id TEXT NOT NULL, operation TEXT NOT NULL, digest TEXT NOT NULL, session TEXT NOT NULL,
 request TEXT, seq INTEGER NOT NULL, expires TEXT NOT NULL, acked TEXT,
 PRIMARY KEY(id,operation), UNIQUE(id,session,request));
CREATE INDEX IF NOT EXISTS ide_remote_pending ON ide_remote_commands(id,session,acked,seq);
CREATE TRIGGER IF NOT EXISTS ide_remote_cleanup AFTER DELETE ON tasks BEGIN
 DELETE FROM ide_remote_commands WHERE id=OLD.id;
 DELETE FROM ide_remote_presence WHERE id=OLD.id;
END;
"""


TITLE = "IDE 对话"


def enabled(s):
    return s.db.has_ide_live or hasattr(s, "ide_live")


def content_filter(s, caller):
    own, args = _content_filter(s, caller)
    if mid := s.trial_caller(caller):
        return f"({own} AND submitter_member_id=?)", [*args, mid]
    return own, args


def _content_filter(s, caller):
    """Only the issuing client or its current member instance may open the conversation."""
    if not caller or not enabled(s):
        return "1", []
    if caller.get("via") == "client" and caller.get("client_id"):
        return "(ide_live IS NULL OR client_key_id=?)", [caller["client_id"]]
    if caller.get("via") == "session" and caller.get("email"):
        return ("(ide_live IS NULL OR client_key_id IN (SELECT id FROM client_keys WHERE owner_member_id=?))",
                [s.member_instance(caller["email"])])
    return "ide_live IS NULL", []


def task_filter(s, caller):
    """Visible rows within the caller's existing project scope, including read-only summaries."""
    if not caller or s._admin_role(caller):
        return "1", []
    if s.trial_caller(caller):
        return content_filter(s, caller)
    if not enabled(s):
        return "1", []
    own, args = _content_filter(s, caller)
    if caller.get("via") == "session" and caller.get("email"):
        return (f"({own} OR COALESCE(project,'default') IN (SELECT project FROM project_leads WHERE email=?))",
                [*args, caller["email"]])
    return own, args


def list_filter(s, caller, *, summaries=False):
    local, args = s.local_projects.list_filter(s, caller)
    visible, params = (task_filter if summaries else content_filter)(s, caller)
    return (local, args) if visible == "1" else (f"{local} AND {visible}", args + params)


def task_visible(s, task, caller):
    if not caller:
        return True
    condition, args = content_filter(s, caller)
    return s.db.one(f"SELECT 1 FROM tasks WHERE id=? AND {condition}", task["id"], *args)


def private_active(s, caller):
    """For busy machines, map each other person's IDE task to whether its summary may be shown."""
    if not caller or not enabled(s):
        return {}

    def load():
        full, args = content_filter(s, caller)
        visible, params = task_filter(s, caller)
        return {r["id"]: bool(r["visible"]) for r in s.db.all(f"""
            SELECT id, {visible} AS visible FROM tasks WHERE status IN ('leased','running')
            AND ({full}) IS NOT TRUE""", *params, *args)}

    batch = s.console_batch.current()
    return batch.get((private_active, id(caller)), load) if batch else load()


def project_rows(s, rows):
    """Only allowlisted fields survive, including after queue, failure and attachment annotations."""
    summaries = {}
    for i, task in enumerate(rows):
        if not task.pop("ide_redacted", False):
            continue
        row = {k: task[k] for k in (
            "id", "kind", "project", "display_name", "status", "submitter", "created_by",
            "created_at", "leased_at", "started_at", "finished_at", "worker_id", "worker_label",
            "adapter", "task_model") if k in task}
        row.update(title=TITLE, redacted=True)
        rows[i] = summaries[row["id"]] = row
    if not summaries:
        return
    # Fetch only this page's model and usage facts, never events or the conversation history.
    for fact in s.db.all("""SELECT id,adapter,status,worker_id,leased_at,run_models,exec_model_v1,
            (SELECT SUM(tokens) FROM task_tokens WHERE task_id=tasks.id) AS tokens
            FROM tasks WHERE id IN (SELECT value FROM json_each(?))""", json.dumps(list(summaries))):
        card = s.run_models.view(fact)["card"] or {}
        summaries[fact["id"]].update(actual_model=card.get("actual_model"),
                                     token_usage={"total_tokens": fact["tokens"]})


def session(s, tid, who):
    # Older sites don't have the live extension or its tables yet.
    live = getattr(s, "ide_live", None)
    api.check(live, 404, "LIVE_NOT_FOUND")
    row = live.session(s, tid)
    key = s.db.one("SELECT * FROM client_keys WHERE id=? AND owner_member_id=?", row["owner"], who["uid"])
    project = json.loads(row["options"])["project"]
    api.check(key and api.access(s, who, project) and project in s.effective_client_projects(key),
              404, "LIVE_NOT_FOUND")
    task = s.db.one("SELECT status,project,ide_live FROM tasks WHERE id=?", row["active"])
    api.check(task and task["project"] == project and task["ide_live"] == tid, 404, "LIVE_NOT_FOUND")
    if task["status"] in s.TERMINAL and row["state"] != "idle":
        row["state"] = "ended"
    return row


def transcript(row):
    # Claude stores structured content. Codex stores just the assistant's text.
    claude = json.loads(row["options"])["adapter"] == "claude_code"
    messages = []
    for role, text in json.loads(row["history"]):
        if role not in ("assistant", "user") or not isinstance(text, str):
            continue
        if claude and role == "assistant":
            try:
                content = json.loads(text)
            except (ValueError, RecursionError):
                continue  # never show a truncated raw tool call
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "\n".join(b["text"] for b in content if isinstance(b, dict)
                                 and b.get("type") == "text" and isinstance(b.get("text"), str))
            else:
                continue
        if text:
            messages.append(dict(role=role, text=text))
    return messages


def current(s, row):
    if row["state"] == "ended":
        return None
    return s.db.one("SELECT * FROM ide_remote_presence WHERE id=? AND seen>?", row["id"], s.now(-ONLINE))


def approvals(s, presence):
    if not presence:
        return []
    acted = {x["request"] for x in s.db.all("""SELECT request FROM ide_remote_commands
             WHERE id=? AND session=? AND request IS NOT NULL AND (acked IS NOT NULL OR expires>?)""",
                                             presence["id"], presence["session"], s.now())}
    return [a for a in json.loads(presence["approvals"]) if a["requestId"] not in acted]


def router(s):
    r = APIRouter(route_class=api.PrivateRoute)
    auth = Depends(api.member(s))

    @r.get(ROOT)
    def view(tid: str, operation: str = "", who=auth):
        row = session(s, tid, who)
        presence = current(s, row)
        status = None
        if operation:
            entry = s.db.one("SELECT * FROM ide_remote_commands WHERE id=? AND operation=?", tid, operation)
            if entry:
                status = ("received" if entry["acked"] else "pending" if presence and entry["expires"] > s.now()
                          and presence["session"] == entry["session"] else "expired")
        return dict(online=bool(presence), state=row["state"], messages=transcript(row),
                    approvals=approvals(s, presence), operationStatus=status)

    @r.post(ROOT + "/sync")
    def sync(tid: str, who=auth, data=Depends(api.body)):
        sid = api.identifier(data, "sessionId")
        asks, ack = data.get("approvals", []), data.get("ack", [])
        api.check(isinstance(asks, list) and len(asks) <= 16 and isinstance(ack, list) and len(ack) <= 64)
        visible = []
        for ask in asks:
            api.check(isinstance(ask, dict) and set(ask) == {"requestId", "text"})
            visible.append(dict(requestId=api.field(ask, "requestId"), text=api.field(ask, "text", 2048)))
        api.check(len({a["requestId"] for a in visible}) == len(visible))
        with s.db.conn.transaction():
            row = session(s, tid, who)
            api.check(who.get("client_id") == row["owner"], 403, "LIVE_DESKTOP_REQUIRED")
            api.check(row["state"] != "ended", 410, "LIVE_ENDED")
            before = current(s, row)
            api.check(not before or before["session"] == sid, 409, "LIVE_ALREADY_CONNECTED")
            for op in ack:
                api.check(isinstance(op, str) and api.ID.fullmatch(op))
                s.db.run("""UPDATE ide_remote_commands SET acked=? WHERE id=? AND session=? AND operation=?
                         AND expires>? AND acked IS NULL""", s.now(), tid, sid, op, s.now())
            if data.get("disconnect") is True:
                s.db.run("DELETE FROM ide_remote_presence WHERE id=?", tid)
                s.db.run("UPDATE ide_remote_commands SET expires=? WHERE id=? AND acked IS NULL", s.now(), tid)
                return {"frames": []}
            s.db.run("INSERT OR REPLACE INTO ide_remote_presence VALUES(?,?,?,?)",
                     tid, sid, s.now(), json.dumps(visible))
            frames = s.db.all("""SELECT f.seq,f.dir,f.data FROM ide_remote_commands c JOIN ide_frames f
                ON c.id=f.id AND c.seq=f.seq AND f.inbound=0 WHERE c.id=? AND c.session=?
                AND c.acked IS NULL AND c.expires>? ORDER BY c.seq""", tid, sid, s.now())
            return {"frames": [dict(f, data=json.loads(f["data"])) for f in frames]}

    @r.post(ROOT, status_code=202)
    def send(tid: str, who=auth, data=Depends(api.body)):
        op = api.identifier(data, "id")
        kind = data.get("type")
        control = dict(id=op, type=kind)
        if kind == "remote.message":
            control.update(text=api.field(data, "text", 16000))
        else:
            api.check(kind == "remote.approval" and data.get("decision") in ("allow", "deny"))
            control.update(requestId=api.field(data, "requestId"), decision=data["decision"])
        api.check(data == control)
        digest = api.sha(json.dumps(control, sort_keys=True).encode())
        with s.db.conn.transaction():
            row = session(s, tid, who)
            entry = s.db.one("SELECT * FROM ide_remote_commands WHERE id=? AND operation=?", tid, op)
            if entry:
                api.check(entry["digest"] == digest, 409, "LIVE_CONFLICT")
                api.check(entry["acked"] or entry["expires"] > s.now(), 410, "LIVE_COMMAND_EXPIRED")
                return {"id": op, "seq": entry["seq"]}
            api.check(row["state"] != "ended", 410, "LIVE_ENDED")
            presence = current(s, row)
            api.check(presence, 409, "IDE_OFFLINE")
            sid = presence["session"]
            request = control.get("requestId")
            if request:
                api.check(any(a["requestId"] == request for a in approvals(s, presence)), 409, "STALE_APPROVAL")
                s.db.run("""UPDATE ide_remote_commands SET request=NULL WHERE id=? AND session=? AND request=?
                         AND expires<=? AND acked IS NULL""", tid, sid, request, s.now())
            count = s.db.one("""SELECT count(*) n FROM ide_remote_commands WHERE id=? AND session=?
                             AND expires>? AND acked IS NULL""", tid, sid, s.now())
            api.check(count["n"] < 16, 429, "LIVE_BUSY")
            expiry = s.now(ONLINE)
            control.update(sessionId=sid, expiresAt=expiry, state=row["state"], reason="")
            # Live owns sequence allocation, reconnect replay, and after-commit notification.
            s.ide_live.add(s, row, "ctl", control)
            s.db.run("INSERT INTO ide_remote_commands VALUES(?,?,?,?,?,?,?,NULL)",
                     tid, op, digest, sid, request, row["sent"], expiry)
            return {"id": op, "seq": row["sent"]}

    return r
