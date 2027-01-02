"""Durable IDE conversations. Each active turn is a normal, independently settled run."""
import asyncio
import collections
import contextlib
import hashlib
import json
import secrets
import time
import weakref
from typing import Optional

from fastapi import Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field

from common import ide_live as wire, ide_timing
from server import i18n, task_models
from server.lease_wakeup import LeaseWakeup

FEATURE = wire.FEATURE
# Events only accelerate local delivery. Reopening the DB requires no socket state.
_WAITERS = weakref.WeakValueDictionary()


_TRACES = collections.OrderedDict()   # (db, conversation) -> the turn whose first word is still out. In memory only
MAX_TRACES = 512


def trace(s, row, kind=None, adapter=None):
    """The timing of the turn in progress; kind starts a new one."""
    key = (id(s.db), row["id"])
    if kind:
        _TRACES[key] = ide_timing.Trace("site", row["id"], adapter, kind)
        _TRACES.move_to_end(key)
        while len(_TRACES) > MAX_TRACES:
            _TRACES.popitem(last=False)
    return _TRACES.get(key)


def timed(s, row, name):
    if found := trace(s, row):
        found.mark(name)


def signal(db, tid):
    if wake := _WAITERS.get((id(db), tid)):
        db.conn.after_commit(wake.notify)

SCHEMA = """
DROP TABLE IF EXISTS ide_transfer;
DROP TABLE IF EXISTS ide_delegates;
DROP TABLE IF EXISTS ide_mirror;
CREATE TABLE IF NOT EXISTS ide_sessions(
 id TEXT PRIMARY KEY, active TEXT UNIQUE, owner TEXT NOT NULL, options TEXT NOT NULL,
 state TEXT NOT NULL, received INTEGER DEFAULT 0, sent INTEGER DEFAULT 0,
 worker_seq INTEGER DEFAULT 0, cursor INTEGER DEFAULT 0, turn INTEGER DEFAULT 0,
 pending TEXT DEFAULT '{}', checkpoint TEXT DEFAULT '{}', history TEXT DEFAULT '[]',
 last_worker TEXT);
CREATE TABLE IF NOT EXISTS ide_frames(
 id TEXT, inbound INTEGER, seq INTEGER, dir TEXT, data TEXT,
 PRIMARY KEY(id,inbound,seq)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ide_client_state(
 id TEXT PRIMARY KEY REFERENCES ide_sessions(id) ON DELETE CASCADE,
 skipped INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS ide_original_options(
 id TEXT PRIMARY KEY REFERENCES ide_sessions(id) ON DELETE CASCADE,
 options TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS ide_client_cleanup AFTER DELETE ON ide_sessions
 BEGIN
 DELETE FROM ide_client_state WHERE id=OLD.id;
 DELETE FROM ide_original_options WHERE id=OLD.id;
 END;
CREATE TRIGGER IF NOT EXISTS ide_cleanup AFTER DELETE ON tasks WHEN OLD.ide_live IS NOT NULL
 BEGIN
 DELETE FROM ide_frames WHERE id=OLD.ide_live;
 DELETE FROM ide_sessions WHERE id=OLD.ide_live;
 END;
"""
REASONS = {"queued": "正在排队", "starting": "正在启动对话", "ready": "可以开始对话了",
           "idle": "等待下一条消息", "moved": "正在切换工位继续对话", "ended": "对话已结束"}
ADAPTERS = ("claude_code", "codex")


class Create(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    adapter: str
    model: Optional[str] = None
    effort: Optional[str] = None
    project: Optional[str] = None
    title: Optional[str] = Field(None, max_length=200)
    continue_from: Optional[str] = None
    idempotency_key: str = Field(min_length=1, max_length=200)


def capabilities(s, user):
    # Use the local scheduling inventory. A busy slot can queue another turn,
    # but an offline, paused or incompatible terminal cannot run one.
    task = dict(kind="run", task_type="coding", session_key=None, pool_actor=s.pool_actor(user),
                client_key_id=user["client_id"], project=s.workspace_project_hint(user) or s.key_project(user))
    if s.own_dispatch.active(s.db):
        task = s.own_dispatch.project(s, task)
    result = []
    has_models = False
    with s.source_policy.scope():
        workers = [w for w in s.online_executors() if w["status"] != "offline" and not w["maintenance_at"]
                   and s.has_feature(w, FEATURE) and s.has_feature(w, task_models.FEATURE)
                   and s.pool_candidate(task, w)]
        for adapter in ADAPTERS:
            group = task_models.group(s, adapter) or {}
            if not group.get("default"):
                continue
            has_models = True
            candidates = [w for w in workers if adapter in s.adapters_of(w)
                          and (not s.has_feature(w, "slots") or s.host_slots(w["host"], [adapter])[adapter])]
            models = [name for name in group["models"] if any(s.source_policy.choose(
                dict(task, adapter=adapter, task_model=name), w, adapter, slots=False).ok for w in candidates)]
            if models:
                default = group["default"] if group["default"] in models else models[0]
                result.append(dict(adapter=adapter, models=models, default_model=default,
                                   efforts=group.get("allowed_efforts", list(wire.EFFORTS))))
    reason, message = None, ""
    if not result:
        if workers and not has_models:
            reason, message = "no_model", i18n.tr(i18n.asked.get(), "暂无可用模型")
        else:
            reason, message = "no_executor", i18n.tr(i18n.asked.get(), "本站还没有可用的终端。")
    return dict(version=1, available=bool(result), adapters=result, reason=reason, reason_text=message)


def principal(user):
    if not user or user.get("via") != "client" or user.get("kind") != "submitter" or not user.get("client_id"):
        raise HTTPException(403, {"error_code": "CLIENT_KEY_REQUIRED"})
    return user["client_id"]


def session(s, tid, user=None):
    row = s.db.one("""SELECT i.*, coalesce(c.skipped,0) AS skipped FROM ide_sessions i
                      LEFT JOIN ide_client_state c USING(id) WHERE i.id=?""", tid)
    if not row or (user is not None and row["owner"] != principal(user)):
        raise HTTPException(404, {"error_code": "LIVE_NOT_FOUND"})
    if user is not None:
        s.project_allowed(user, json.loads(row["options"])["project"])
    return row


def project(s, user, body):
    if body.project:
        return s.project_key(body.project)
    allow = s.allowed_projects(user)
    projects = [p for p in s.active_projects() if allow is None or p in allow]
    for key in (s.workspace_project_hint(user), s.key_project(user), s.DEFAULT_PROJECT, *projects):
        if key in projects:
            return key
    email = user.get("agent_owner") or user.get("key_owner")
    if not email or s.dispatcher_limit(user["client_id"]) is not None:
        raise HTTPException(403, {"error_code": "PROJECT_REQUIRED"})
    created = s.op_project_create(s.ProjectIn(name="personal-" + secrets.token_hex(6)), creator=email, user=user)
    user["connector_projects"] = [created["name"]]
    return created["name"]


def add(s, row, direction, data):
    field = "received" if direction == "in" else "sent"
    row[field] += 1
    s.db.run("INSERT INTO ide_frames VALUES(?,?,?,?,?)", row["id"], int(direction == "in"),
             row[field], direction, json.dumps(data, ensure_ascii=False))
    s.db.run(f"UPDATE ide_sessions SET {field}=? WHERE id=?", row[field], row["id"])
    signal(s.db, row["id"])


def state(s, row, value):
    if row["state"] == value:
        return
    row["state"] = value
    s.db.run("UPDATE ide_sessions SET state=? WHERE id=?", value, row["id"])
    add(s, row, "ctl", {"state": value, "reason": REASONS[value]})


def order(s, user, body, key, previous=None):
    title = body.title or i18n.tr(i18n.asked.get(), "IDE 对话")
    task = s.TaskIn(title=title, prompt="ROAN IDE", adapter=body.adapter, model=body.model,
                    reasoning_effort=body.effort if body.adapter == "codex" else None, task_type="coding",
                    project=body.project, idempotency_key=key, client_app="ROAN IDE")
    # Deliberately skip project_code_defaults. An IDE never checks out the project's default repository.
    task = s.with_project(user, s.as_client(user, task))
    t, created = s.create_task(task, user, explicit_adapter=True)
    if previous and not created:
        raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN"})
    if created:
        s.db.run("UPDATE tasks SET ide_live=?,prefer_worker=? WHERE id=?", previous["id"] if previous else t["id"],
                 previous and previous["last_worker"], t["id"])
    return t["id"], created


def create(s, user, body):
    owner = principal(user)
    if body.adapter not in ADAPTERS or (body.adapter == "claude_code" and body.effort is not None
                                       and body.effort not in wire.EFFORTS):
        raise HTTPException(400, {"error_code": "BAD_LIVE_OPTIONS"})
    key = "ide:" + hashlib.sha256(json.dumps([owner, body.idempotency_key]).encode()).hexdigest()
    with s.db.conn.transaction():
        parent = session(s, body.continue_from, user) if body.continue_from else None
        history = "[]"
        if parent:
            old = json.loads(parent["options"])
            body.project = s.project_key(body.project) if body.project else old["project"]
            if body.project != old["project"] or body.adapter != old["adapter"]:
                raise HTTPException(403, {"error_code": "LIVE_SCOPE"})
            history = parent["history"]
        body.project = project(s, user, body)
        tid, created = order(s, user, body, key)
        if created:
            s.db.run("""INSERT INTO ide_sessions(id,active,owner,options,state,history)
                        VALUES(?,?,?,?,'',?)""", tid, tid, owner, body.model_dump_json(), history)
        row = session(s, tid, user)
        original = s.db.one("SELECT options FROM ide_original_options WHERE id=?", tid) if not created else None
        if json.loads((original or row)["options"]) != body.model_dump():
            raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN"})
        if created:
            trace(s, row, "new", body.adapter)
            state(s, row, "queued")
        return {"id": tid, "state": row["state"], "channel": f"/v1/live/{tid}/channel"}


def grant(s, task, out):
    row = session(s, task["ide_live"])
    if row["active"] != task["id"] or row["state"] == "ended":
        raise HTTPException(409, {"error_code": "STALE_LEASE"})
    retry = row["state"] not in ("queued", "idle")
    if retry or row["last_worker"] not in (None, task["worker_id"]):
        state(s, row, "moved")
    state(s, row, "starting")
    timed(s, row, "leased")
    # Resume only the interrupted turn. Reconstruct the SDK handshake from the
    # checkpoint rather than sending old tool replies to new request IDs.
    cursor = row["turn"] - 1 if retry and row["turn"] else row["cursor"]
    out[FEATURE] = dict(id=row["id"], cursor=cursor, history=json.loads(row["history"]), turn=row["turn"],
                        checkpoint=json.loads(row["checkpoint"]), effort=json.loads(row["options"])["effort"],
                        retry_until=row["received"] if retry else 0)
    s.db.run("UPDATE ide_sessions SET worker_seq=0,pending='{}',last_worker=? WHERE id=?",
             task["worker_id"], row["id"])


def meter(s, row, owner, payload):
    lease = s.db.one("SELECT executor_lease FROM task_progress WHERE task_id=?", row["active"])
    if not lease or not lease["executor_lease"]:
        raise HTTPException(409, {"error_code": "STALE_LEASE"})
    s._post_events(row["active"], s.EventsIn(**owner, **lease, events=[dict(kind="stdout", payload=payload)]))


def finish(s, row, owner, data):
    code = data.get("fault")
    success = not code and data["state"] == "idle"
    error = {"quota": "QUOTA", "auth": "AGENT_FAILED"}.get(code, "IDE_LIVE_FAILED")
    msg = "authentication_failed" if code == "auth" else "IDE_LIVE_FAILED"
    body = s.CompleteIn(**owner, status="succeeded" if success else "failed",
                        error_code=None if success else error, error_msg=None if success else msg,
                        result={"final_text": ""})
    s._complete(row["active"], body)
    t = s.get_task(row["active"])
    if t["status"] == "queued":
        state(s, row, "moved")
    elif t["status"] == "succeeded":
        s.db.run("UPDATE ide_sessions SET cursor=received,turn=0,pending='{}' WHERE id=?", row["id"])
        state(s, row, "idle")
    else:
        add(s, row, "err", "无法完成这次对话")
        state(s, row, "ended")


def history(s, row, role, content):
    entries = json.loads(row["history"])
    entries.append([role, content[:65536]])
    while len(entries) > 1 and sum(len(item[1]) for item in entries) > 256000:
        entries.pop(0)
    row["history"] = json.dumps(entries, ensure_ascii=False)
    s.db.run("UPDATE ide_sessions SET history=? WHERE id=?", row["history"], row["id"])


class SelectionDenied(wire.Rejected):
    pass


def selection(s, options, parsed):
    """Resolve the exact choices offered to this adapter. Never accept CLI flags or aliases."""
    obj, kind, _ = parsed
    if kind not in ("select", "turn", "thread"):
        return options
    group = task_models.group(s, options["adapter"]) or {}
    updated = options.copy()
    if kind == "select":
        chosen = obj["request"]["model"]
        updated["model"] = group.get("default") if chosen is None else chosen
    elif kind == "turn":
        for field in ("model", "effort"):
            if field in obj.get("params", {}):
                updated[field] = obj["params"][field]
    elif "model" in obj["params"] and obj["params"]["model"] != (options["model"] or group.get("default")):
        raise SelectionDenied()
    model = updated["model"] if updated["model"] is not None else group.get("default")
    if model not in group.get("models", ()) or (updated["effort"] is not None
            and updated["effort"] not in group.get("allowed_efforts", wire.EFFORTS)):
        raise SelectionDenied()
    return updated


def save_selection(s, row, parsed):
    previous = json.loads(row["options"])
    choices = selection(s, previous, parsed)
    if choices != previous:
        # A retry of POST /live still compares against the original creation request.
        s.db.run("INSERT OR IGNORE INTO ide_original_options VALUES(?,?)", row["id"], row["options"])
        row["options"] = json.dumps(choices, ensure_ascii=False)
        s.db.run("UPDATE ide_sessions SET options=? WHERE id=?", row["options"], row["id"])
        s.db.event(row["id"], "ide_selection", {k: choices[k] for k in ("model", "effort")})
    return choices


def return_handshake(s, row, task):
    """Release a setup-only lease before any user input can go to its old model."""
    s.db.run("""UPDATE tasks SET status='queued',worker_id=NULL,lease_expires_at=NULL WHERE id=?""", task["id"])
    s.db.event(task["id"], "lease_returned", dict(worker_id=task["worker_id"], reason="IDE_MODEL_CHANGED"))
    s.db.run("UPDATE ide_sessions SET cursor=received,pending='{}' WHERE id=?", row["id"])
    state(s, row, "queued")


def retarget_setup(s, row, choices):
    # Before the very first turn the CLI may already have completed its handshake.
    # The user has not started inference, so reuse the task but select a source afresh.
    task = s.get_task(row["active"])
    group = task_models.group(s, choices["adapter"]) or {}
    effort = choices["effort"] if choices["adapter"] == "codex" else None
    if ((choices["model"] or group.get("default")) == (task["task_model"] or group.get("default"))
            and (effort or group.get("default_effort")) == (task["task_effort"] or group.get("default_effort"))):
        return
    body = s.TaskIn(title=task["title"], prompt="ROAN IDE", adapter=choices["adapter"],
                    model=choices["model"], reasoning_effort=effort, task_type="coding")
    fields = task_models.for_task(s, task_models.prepare(s, body), None, choices["adapter"], task["submitter"])
    if task["status"] in s.ACTIVE:
        return_handshake(s, row, task)
    s.db.run("""UPDATE tasks SET task_model=?,task_effort=?,model_source=?,model_named_by=?
                WHERE id=? AND status='queued'""", fields["task_model"], fields["task_effort"],
             fields["model_source"], fields["model_named_by"], task["id"])


def incoming(s, row, user, data, parsed, ignored):
    obj, kind, text = parsed
    if row["state"] == "ended":
        raise HTTPException(410, {"error_code": "LIVE_ENDED"})
    checkpoint = json.loads(row["checkpoint"])
    if kind == "select":
        choices = save_selection(s, row, parsed)
        result = dict(subtype="success", request_id=obj["request_id"], response={})
        add(s, row, "out", json.dumps(dict(type="control_response", response=result)))
        # Resolve null on the customer's site. Only the scheduler consumes this request.
        obj["request"]["model"] = choices["model"]
        add(s, row, "in", json.dumps(obj, ensure_ascii=False))
        return
    if kind in ("compat", "mcp_reply"):
        wire.require("init" in checkpoint and "request" in checkpoint["init"])
        req = obj["request"]
        if req["subtype"] == "mcp_message":
            wire.require(req["server_name"] in checkpoint["init"]["request"].get("sdkMcpServers", []))
        # Complete SDK control calls locally. Never put a client control method on CLI stdin.
        ack = dict(type="control_response", response=dict(subtype="success", request_id=obj["request_id"],
                                                         response={}))
        if kind == "mcp_reply":
            obj = wire.sdk_reply(json.loads(row["pending"]), req)
            kind = "reply"
            data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        add(s, row, "out", json.dumps(ack, ensure_ascii=False))
    if ignored:
        # Store only the cleaned message, including in replay and the restore checkpoint.
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        s.db.event(row["id"], "ide_ignored", {"fields": ignored})
        add(s, row, "err", wire.IGNORED_PREFIX + ", ".join(ignored))
    if kind == "compat":
        add(s, row, "in", data)
        return
    if kind == "initialize":
        wire.require("init" not in checkpoint and not row["turn"] and not row["cursor"])
        checkpoint["init"] = obj
    elif kind == "initialized":
        wire.require("init" in checkpoint and "thread" not in checkpoint)
    elif kind == "thread":
        wire.require("init" in checkpoint and "thread" not in checkpoint)
        selection(s, json.loads(row["options"]), parsed)
        checkpoint["thread"] = obj
    elif kind == "interrupt":
        wire.require(row["turn"])
        if "method" in obj:
            wire.require(obj["params"]["threadId"] == checkpoint.get("thread_id")
                         and obj["params"]["turnId"] == checkpoint.get("turn_id"))
    elif kind == "reply" and "result" in obj:
        pending = json.loads(row["pending"])
        wire.require(pending.pop(json.dumps(obj["id"]), None) == "dynamic")
        s.db.run("UPDATE ide_sessions SET pending=? WHERE id=?", json.dumps(pending), row["id"])
        history(s, row, "tool", data)
    elif kind == "reply":
        pending = json.loads(row["pending"])
        method, _, name = wire.reply_to(pending, obj)
        s.db.run("UPDATE ide_sessions SET pending=? WHERE id=?", json.dumps(pending), row["id"])
        if method in ("initialize", "tools/list"):
            checkpoint.setdefault("servers", {}).setdefault(name, {})[method] = obj["response"]
        elif method == "tools/call":
            history(s, row, "tool", data)
    elif kind == "turn":
        wire.require(not row["turn"])
        if "method" in obj:
            wire.require("thread" in checkpoint and obj["params"]["threadId"] == checkpoint.get("thread_id"))
            checkpoint.pop("turn_id", None)
        choices = save_selection(s, row, parsed)
        if "thread" in checkpoint and choices["model"]:
            checkpoint["thread"]["params"]["model"] = choices["model"]
        if row["state"] != "idle":
            retarget_setup(s, row, choices)
        history(s, row, "user", text)
        s.db.run("UPDATE ide_sessions SET turn=? WHERE id=?", row["received"] + 1, row["id"])
    if row["state"] == "idle":
        wire.require(kind in ("turn", "initialize", "initialized", "thread"))
        body = Create.model_validate_json(row["options"])
        tid, _ = order(s, user, body, "ide:" + secrets.token_hex(32), row)
        s.db.run("UPDATE ide_sessions SET active=? WHERE id=?", tid, row["id"])
        if kind == "turn":
            trace(s, row, "next", body.adapter)
        state(s, row, "queued")
    if kind in ("initialize", "reply", "thread", "turn"):
        s.db.run("UPDATE ide_sessions SET checkpoint=? WHERE id=?", json.dumps(checkpoint), row["id"])
    if kind in ("initialize", "turn"):
        timed(s, row, "hello" if kind == "initialize" else "message")
    add(s, row, "in", data)


def outgoing(s, row, owner, direction, data):
    if direction == "err":
        wire.string(data)
    if direction == "ctl":
        if data.get("meter"):
            meter(s, row, owner, data["meter"])
        value = data["state"]
        if value == "ready":
            timed(s, row, "ready")
            state(s, row, value)
        elif value in ("idle", "moved", "ended"):
            finish(s, row, owner, data)
        else:
            raise wire.Rejected()
        return
    if direction == "out":
        obj = wire.parse(data)
        if obj.get("method") == "item/tool/call":
            pending = json.loads(row["pending"])
            pending[json.dumps(obj["id"])] = "dynamic"
            s.db.run("UPDATE ide_sessions SET pending=? WHERE id=?", json.dumps(pending), row["id"])
        elif isinstance(obj.get("result"), dict) and obj["result"].get("thread"):
            checkpoint = json.loads(row["checkpoint"])
            checkpoint["thread_id"] = obj["result"]["thread"]["id"]
            s.db.run("UPDATE ide_sessions SET checkpoint=? WHERE id=?", json.dumps(checkpoint), row["id"])
        elif obj.get("method") == "turn/started" or (isinstance(obj.get("result"), dict) and obj["result"].get("turn")):
            checkpoint = json.loads(row["checkpoint"])
            checkpoint["turn_id"] = (obj.get("result") or obj["params"])["turn"]["id"]
            s.db.run("UPDATE ide_sessions SET checkpoint=? WHERE id=?", json.dumps(checkpoint), row["id"])
        elif obj.get("method") == "item/completed":
            item = obj["params"]["item"]
            if item["type"] == "agentMessage":
                history(s, row, "assistant", item["text"])
            elif item["type"] == "dynamicToolCall":
                history(s, row, "call", json.dumps([item["tool"], item["arguments"]]))
        elif obj.get("type") == "control_request":
            pending = json.loads(row["pending"])
            pending[obj["request_id"]] = wire.pending_call(obj)
            s.db.run("UPDATE ide_sessions SET pending=? WHERE id=?", json.dumps(pending), row["id"])
        elif obj.get("type") == "assistant":
            history(s, row, "assistant", json.dumps(obj["message"]["content"], ensure_ascii=False))
        if obj.get("type") == "assistant":
            message = {k: v for k, v in obj["message"].items() if k in ("id", "model", "usage", "role")}
            meter(s, row, owner, dict(type="assistant", message=message))
        elif obj.get("type") == "result":
            meter(s, row, owner, {k: obj[k] for k in ("type", "usage", "modelUsage", "is_error") if k in obj})
        elif obj.get("subtype") == "init":
            meter(s, row, owner, dict(type="system", subtype="init", model=obj.get("model")))
        found = trace(s, row)
        if found and (step := ide_timing.progress(obj)):
            found.mark(step)
            if step == "word" and not hasattr(found, "seq"):
                found.seq = row["sent"] + 1
    add(s, row, direction, data)


class Channel:
    def __init__(self, s, conn, tid):
        self.s, self.conn, self.tid = s, conn, tid
        self.worker = conn.url.path.startswith("/w/")
        self.lang = i18n.known(conn.headers.get("x-ar-lang")) or "zh"
        self.token = conn.headers.get("authorization", "").removeprefix("Bearer ").strip()
        self.owner = None
        self.user = None
        self.auth_at = 0
        if self.worker:
            q = conn.query_params
            if not q.get("attempt", "").isdecimal() or len(q["attempt"]) > 8:
                raise HTTPException(401)
            self.owner = dict(worker_id=q.get("worker_id"), attempt=int(q["attempt"]), leased_at=q.get("leased_at"))

    def check(self):
        s = self.s
        if guard := self.conn.scope.get("writer_allowed"):
            if not guard():
                raise HTTPException(503)
        if time.monotonic() - self.auth_at >= 1 or not self.auth_at:
            if self.worker:
                if not s.worker_known(self.owner["worker_id"], self.token):
                    raise HTTPException(401)
            else:
                self.user = s.bearer_user(self.token) if self.token else None
                if not self.user:
                    raise HTTPException(401)
                principal(self.user)
            self.auth_at = time.monotonic()
        row = session(s, self.tid, self.user)
        if self.worker:
            t = s.db.one("SELECT * FROM tasks WHERE id=?", row["active"])
            if (not t or any(t[k] != v for k, v in self.owner.items()) or t["status"] not in ("leased", "running")
                    or (t["lease_expires_at"] or "") <= s.now() or not s.task_append.still_authorized(s, t)):
                raise HTTPException(409, {"error_code": "STALE_LEASE"})
        elif row["state"] not in ("ended", "idle"):
            t = s.db.one("SELECT status FROM tasks WHERE id=?", row["active"])
            if t and t["status"] in s.TERMINAL:
                with s.db.conn.transaction():
                    row = session(s, self.tid, self.user)
                    if row["state"] not in ("idle", "ended"):
                        state(s, row, "ended")
        return row

    def ack(self, row):
        return row["worker_seq"] if self.worker else row["received"] + row["skipped"]

    def reject(self, seq, reason, request_id=None):
        # Rejected IDE messages advance only its public ACK. The worker sees a dense, independently replayable stream of valid inputs.
        s = self.s
        with s.db.conn.transaction():
            row = self.check()
            if row["state"] == "ended":
                raise HTTPException(410, {"error_code": "LIVE_ENDED"})
            current = self.ack(row)
            if seq <= current:
                return {"ack": current}
            if seq != current + 1:
                raise HTTPException(409, {"error_code": "SEQUENCE_GAP", "ack": current})
            s.db.run("""INSERT INTO ide_client_state(id,skipped) VALUES(?,1)
                        ON CONFLICT(id) DO UPDATE SET skipped=skipped+1""", self.tid)
            s.db.event(self.tid, "ide_rejected", {"worker": False, "seq": seq, "reason": reason})
            add(s, row, "err", reason)
            if request_id is not None:
                response = dict(subtype="error", request_id=request_id, error=i18n.tr(self.lang, reason))
                add(s, row, "out", json.dumps(dict(type="control_response", response=response), ensure_ascii=False))
            return {"ack": seq}

    async def write(self, frame):
        s = self.s
        if not self.worker:
            self.auth_at = 0
        row = self.check()
        try:
            wire.fields(frame, "seq ack dir data")
            seq, ack, direction, data = (frame[k] for k in ("seq", "ack", "dir", "data"))
            wire.require(type(seq) is int and type(ack) is int and 0 <= ack <= row["received" if self.worker else "sent"])
            if seq == 0 and direction == "ctl" and data == {}:
                return {"ack": self.ack(row)}
            wire.require(seq > 0 and direction in (("out", "err", "ctl") if self.worker else ("in",)))
            if seq <= self.ack(row):
                return {"ack": self.ack(row)}
            parsed = None
            ignored = []
            if not self.worker:
                options = json.loads(row["options"])
                parsed = wire.validate(options["adapter"], data, ignored)
                options = selection(s, options, parsed)
                if parsed[2] and await s.safety_policy.task(s, self.user, parsed[2], options["model"]):
                    return self.reject(seq, "任务未通过安全检查，请修改内容后重试。")
            with s.db.conn.transaction():
                row = self.check()
                if seq > self.ack(row) + 1:
                    raise HTTPException(409, {"error_code": "SEQUENCE_GAP", "ack": self.ack(row)})
                if seq == self.ack(row) + 1:
                    if self.worker:
                        # A message may have committed just after a long poll timed out.
                        # Refuse to seal an unread turn. The worker consumes it on this lease.
                        if (direction == "ctl" and data.get("state") == "idle" and ack < row["received"]
                                and (not row["turn"] or ack < row["turn"])):
                            raise HTTPException(425, {"error_code": "LIVE_INPUT_PENDING"})
                        outgoing(s, row, self.owner, direction, data)
                        s.db.run("UPDATE ide_sessions SET worker_seq=? WHERE id=?", seq, row["id"])
                    else:
                        if parsed[1] == "turn" and s.db.quota_enabled:
                            s.require_settlement_balance(s.db)
                            if row["state"] != "idle":
                                task = s.get_task(row["active"])
                                mid = s.member_instance(s.pool_actor(self.user))
                                if s.member_quota.require(s.db, mid, self.lang, run=task):
                                    s.member_quota.restrict(s.db, task["id"])
                        incoming(s, row, self.user, data, parsed, ignored)
                return {"ack": max(seq, self.ack(row))}
        except SelectionDenied:
            rid = parsed[0]["request_id"] if parsed[1] == "select" else None
            return self.reject(seq, "所选模型或推理强度不可用，请重新选择。", rid)
        except (wire.Rejected, TypeError, KeyError, AttributeError, RecursionError):
            if not self.worker and isinstance(frame, dict) and type(frame.get("seq")) is int and frame["seq"] > 0:
                return self.reject(frame["seq"], "此操作不受支持")
            s.db.event(self.tid, "ide_rejected", {"worker": self.worker, "reason": "此操作不受支持"})
            raise HTTPException(400, {"error_code": "IDE_MESSAGE_DENIED"}) from None

    async def read(self, after, wait):
        end = time.monotonic() + max(0, min(wait, 20))
        wake = _WAITERS.setdefault((id(self.s.db), self.tid), LeaseWakeup())
        while True:
            generation = wake.snapshot()
            row = self.check()
            high = row["received" if self.worker else "sent"]
            if not 0 <= after <= high:
                raise HTTPException(409, {"error_code": "BAD_CURSOR"})
            if high > after or time.monotonic() >= end or row["state"] == "ended":
                break
            await wake.wait(generation, min(1., max(0., end - time.monotonic())))
        frames = self.s.db.all("""SELECT seq,dir,data FROM ide_frames WHERE id=? AND inbound=? AND seq>?
                                  ORDER BY seq LIMIT 64""", self.tid, int(self.worker), after)
        for frame in frames:
            frame.update(ack=self.ack(row), data=json.loads(frame["data"]))
            if frame["dir"] == "ctl":
                frame["data"]["reason"] = i18n.tr(self.lang, frame["data"]["reason"])
            elif frame["dir"] == "err":
                value = frame["data"]
                if value.startswith(wire.IGNORED_PREFIX):
                    frame["data"] = i18n.tr(self.lang, wire.IGNORED_NOTICE, value[len(wire.IGNORED_PREFIX):])
                else:
                    frame["data"] = i18n.tr(self.lang, value)
        if frames and not self.worker and (found := trace(self.s, row)) and frames[-1]["seq"] >= getattr(
                found, "seq", float("inf")):
            found.mark("delivered")
            found.report()
            _TRACES.pop((id(self.s.db), self.tid), None)
        return dict(frames=frames, ack=self.ack(row))


def mount(s):
    @s.app.get("/v1/me/live")
    async def discover(user=Depends(s.api_auth)):
        principal(user)
        return capabilities(s, user)

    @s.app.post("/v1/live")
    async def start(body: Create, user=Depends(s.api_auth)):
        s.entry_access.client_info(None, "ROAN IDE", s.identify_client)
        s.entry_access.task_request(body.model)
        result = create(s, user, body)
        s.entry_access.submitted(result, body.model)
        return result

    @s.app.delete("/v1/live/{tid}")
    async def end(tid: str, user=Depends(s.api_auth)):
        with s.db.conn.transaction():
            row = session(s, tid, user)
            if row["state"] != "ended":
                s.op_cancel(row["active"], user)
                state(s, row, "ended")
        return {"id": tid, "state": "ended"}

    @s.app.get("/w/live/{tid}/idle")
    async def parked(tid: str, request: Request, worker_id: str, cursor: int):
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not s.worker_known(worker_id, token):
            raise HTTPException(401)
        wake = _WAITERS.setdefault((id(s.db), tid), LeaseWakeup())
        end = time.monotonic() + 20
        while True:
            generation = wake.snapshot()
            row = s.db.one("SELECT state,cursor,last_worker FROM ide_sessions WHERE id=?", tid)
            if not row or row["last_worker"] != worker_id or row["cursor"] != cursor or row["state"] == "ended":
                return {"keep": False}
            if time.monotonic() >= end:
                return {"keep": True}
            await wake.wait(generation, end - time.monotonic())

    @s.app.get("/v1/live/{tid}/channel")
    @s.app.get("/w/live/{tid}/channel")
    async def poll(tid: str, request: Request, last_seq: int = 0, wait: int = 20):
        return await Channel(s, request, tid).read(last_seq, wait)

    @s.app.post("/v1/live/{tid}/channel")
    @s.app.post("/w/live/{tid}/channel")
    async def send(tid: str, request: Request, body: dict):
        return await Channel(s, request, tid).write(body)

    @s.app.websocket("/v1/live/{tid}/channel")
    @s.app.websocket("/w/live/{tid}/channel")
    async def socket(tid: str, websocket: WebSocket, last_seq: int = 0):
        async def deliver():
            after = last_seq
            while True:
                response = await channel.read(after, 20)
                if not response["frames"]:
                    if channel.check()["state"] == "ended":
                        return
                    await websocket.send_json(dict(seq=0, ack=response["ack"], dir="ctl", data={}))
                for frame in response["frames"]:
                    await websocket.send_json(frame)
                    after = frame["seq"]
                    if frame["dir"] == "ctl" and frame["data"]["state"] == "ended":
                        return

        async def receive():
            while True:
                frame = await websocket.receive_json()
                try:
                    result = await channel.write(frame)
                except HTTPException as exc:
                    if exc.status_code != 402 or channel.worker or not s.db.quota_enabled:
                        raise
                    # An upgraded socket cannot send another HTTP status. Leave
                    # the input unacknowledged so the same turn can be retried.
                    await websocket.send_json(dict(seq=0, ack=channel.ack(channel.check()), dir="err",
                                                   data=exc.detail.get("error_msg"), status=402, **exc.detail))
                    continue
                if frame["seq"]:
                    await websocket.send_json(dict(seq=0, ack=result["ack"], dir="ctl", data={}))

        tasks = []
        try:
            channel = Channel(s, websocket, tid)
            channel.check()
            await websocket.accept()
            tasks = [asyncio.create_task(f()) for f in (deliver, receive)]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            await websocket.close()
        except (HTTPException, ValueError):
            await websocket.close(code=1008)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*tasks, return_exceptions=True)
