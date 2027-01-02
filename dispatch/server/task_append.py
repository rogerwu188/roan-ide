"""Private, ordered supplements. Admission, lease changes and sealing share the task write lock."""
import asyncio
import hashlib
import json
import secrets
import threading

from fastapi import HTTPException

from server import continuation

FEATURE = "task_append_v1"
FEATURE_V2 = "task_append_v2"
OUTPUT = "append_output_v1"
MAX_PROMPT = 8000
MAX_REPLY = 16000
MAX_REASON = 500
MAX_ITEMS = 32
MAX_KEY = 200
BATCH = 8
ACTIVE = ("leased", "running")
WATCH_SECONDS = 25      # one held POST /w/append-watch
WATCH_RECHECK = 12      # the database is asked again after this long, whatever was or was not announced
WATCH_TASKS = 256
STATES = ("pending", "received", "done", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_additions(
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  prompt TEXT NOT NULL,
  state TEXT NOT NULL,
  reply TEXT NULL,
  reason TEXT NULL,
  idempotency_key TEXT NULL,
  created_at TEXT NOT NULL,
  created_by TEXT NULL,
  submitter_email TEXT NULL,
  submitter_member_id TEXT NULL,
  client_key_id TEXT NULL,
  received_at TEXT NULL,
  received_worker TEXT NULL,
  received_attempt INT NULL,
  received_leased_at TEXT NULL,
  answered_at TEXT NULL,
  answered_worker TEXT NULL,
  answered_attempt INT NULL,
  answered_leased_at TEXT NULL,
  UNIQUE(task_id, seq),
  UNIQUE(task_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS task_additions_task ON task_additions(task_id, seq);
CREATE INDEX IF NOT EXISTS task_additions_state ON task_additions(task_id, state);
CREATE TABLE IF NOT EXISTS task_append_state(
  task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
  enabled INTEGER NOT NULL DEFAULT 0,
  lease_worker TEXT NULL,
  lease_attempt INT NULL,
  lease_leased_at TEXT NULL,
  open INTEGER NOT NULL DEFAULT 0,
  opened_at TEXT NULL,
  opened_worker TEXT NULL,
  opened_attempt INT NULL,
  opened_leased_at TEXT NULL,
  sealed_at TEXT NULL,
  sealed_worker TEXT NULL,
  sealed_attempt INT NULL,
  sealed_leased_at TEXT NULL,
  updated_at TEXT NULL
);
CREATE TABLE IF NOT EXISTS task_append_files(
  draft_id TEXT PRIMARY KEY, addition_id TEXT NOT NULL UNIQUE, ids TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_append_routes(
  idempotency_key TEXT PRIMARY KEY, digest TEXT NOT NULL, task_id TEXT NOT NULL,
  addition_id TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS task_append_forward(
  addition_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, task_id TEXT NOT NULL, original_key TEXT
);
CREATE INDEX IF NOT EXISTS append_forward_source ON task_append_forward(source_id);
CREATE INDEX IF NOT EXISTS append_forward_task ON task_append_forward(task_id);
CREATE TRIGGER IF NOT EXISTS remove_task_append AFTER DELETE ON tasks
BEGIN
  DELETE FROM task_additions WHERE task_id=OLD.id;
  DELETE FROM task_append_state WHERE task_id=OLD.id;
END;
"""


class Hub:
    """Wakes held watches of this process. Only a hint: nothing is kept here, the rows in SQLite decide, and a watch
    reads them when it opens and every WATCH_RECHECK seconds (a restart, a standby taking over, another process)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.waiters = {}       # task id -> {(loop, event)}

    def add(self, ids, entry):
        with self.lock:
            for tid in ids:
                self.waiters.setdefault(tid, set()).add(entry)

    def remove(self, ids, entry):
        with self.lock:
            for tid in ids:
                entries = self.waiters.get(tid)
                if entries:
                    entries.discard(entry)
                    if not entries:
                        del self.waiters[tid]

    def notify(self, tid=None):
        """One task, or everybody (shutdown). From any thread."""
        with self.lock:
            entries = set(self.waiters.get(tid, ())) if tid is not None else set().union(*self.waiters.values())
        for loop, event in entries:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass            # that connection's event loop has already closed


def _file_ids(s, aid):
    row = s.db.one("SELECT ids FROM task_append_files WHERE addition_id=?", aid)
    return json.loads(row["ids"]) if row else []


def _files(s, aid, ttl):
    """Never move objects or expose draft keys. Sign only the frozen input ids, in request order."""
    draft = s.db.one("SELECT * FROM task_append_files WHERE addition_id=?", aid)
    if not draft:
        return []
    files = []
    for fid in json.loads(draft["ids"]):
        row = s.db.one("SELECT * FROM attachments WHERE task_id=? AND id=? AND role='input'",
                       draft["draft_id"], fid)
        if not row:
            files.append({"id": fid, "status": "missing"})
            continue
        try:
            view = s.attach_view(row, ttl)
        except (HTTPException, s.attach.StorageError):
            view = s.attach_view(row)
        files.append({k: view[k] for k in ("id", "name", "mime", "size", "sha256", "status", "expires_at",
                                          "url", "download_url", "url_expires_at") if k in view})
    return files


def _view(s, row, *, links=False):
    item = {k: row[k] for k in ("id", "prompt", "state", "reply", "reason")}
    files = _files(s, row["id"], s.VIEW_URL_TTL) if links else _file_ids(s, row["id"])
    if files:
        item["attachments"] = files
    dest = s.db.one("SELECT task_id FROM task_append_forward WHERE addition_id=?", row["id"])
    if dest:
        item["forwarded_to"] = dest["task_id"]
    return item


def _deny(code, reason):
    return {"visible": True, "can_append": False, "code": code, "reason": reason}


def _gen_ok(row, prefix, t):
    return (row[prefix + "_worker"], row[prefix + "_attempt"], row[prefix + "_leased_at"]) == (
        t["worker_id"], t["attempt"], t["leased_at"])


def _state(s, task_id):
    return s.db.one("SELECT * FROM task_append_state WHERE task_id=?", task_id)


# ---- lease lifecycle (called inside the task's write transaction)

def version(s, worker):
    if s.has_feature(worker, FEATURE_V2):
        return 2
    return int(s.has_feature(worker, FEATURE))


def queued_version(s, t):
    wid = t.get("pin_worker") or (s.session_row(t) or {}).get("worker_id")
    if wid:
        w = s.db.one("SELECT features FROM workers WHERE id=?", wid)
        return version(s, w) if w else 2
    # With no registrations yet, accept now and gate the future lease. With a known
    # legacy-only pool a continuation can run today instead of waiting for an upgrade.
    candidates = s.db.all("SELECT features,adapters FROM workers")
    return max((version(s, w) for w in candidates if not t["adapter"] or t["adapter"] in s.adapters_of(w)),
               default=2)


def compatible(s, task_id, worker):
    """Rechecked inside the lease transaction, including after a retry."""
    v = version(s, worker)
    if v == 2:
        return True
    return not s.db.one("""SELECT 1 FROM task_additions a WHERE a.task_id=?
        AND a.state IN ('pending','received') AND (?=0 OR EXISTS
        (SELECT 1 FROM task_append_files f WHERE f.addition_id=a.id)) LIMIT 1""", task_id, v)


def _reset_claims(db, task_id):
    db.run("""UPDATE task_additions SET state='pending', received_at=NULL, received_worker=NULL,
              received_attempt=NULL, received_leased_at=NULL WHERE task_id=? AND state='received'""", task_id)


def offer_lease(db, t, worker_id, supported, leased_at, now):
    """enabled stores the negotiated version for this lease, never the latest heartbeat."""
    _reset_claims(db, t["id"])
    db.run("""INSERT INTO task_append_state(task_id,enabled,lease_worker,lease_attempt,lease_leased_at,
              open,opened_at,opened_worker,opened_attempt,opened_leased_at,
              sealed_at,sealed_worker,sealed_attempt,sealed_leased_at,updated_at)
              VALUES(?,?,?,?,?,0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,?)
              ON CONFLICT(task_id) DO UPDATE SET enabled=excluded.enabled, lease_worker=excluded.lease_worker,
              lease_attempt=excluded.lease_attempt, lease_leased_at=excluded.lease_leased_at, open=0,
              output_started=0,
              opened_at=NULL, opened_worker=NULL, opened_attempt=NULL, opened_leased_at=NULL,
              sealed_at=NULL, sealed_worker=NULL, sealed_attempt=NULL, sealed_leased_at=NULL,
              updated_at=excluded.updated_at""",
           t["id"], supported, worker_id, t["attempt"], leased_at, now)
    return bool(supported)


def _restore_v1(db, task_id):
    # Old workers drain even if the original command never produced a usable session.
    # Only the two protocol-generated negative acknowledgements mean no turn ran.
    db.run("""UPDATE task_additions SET state='received', reply=NULL, reason=NULL, answered_at=NULL,
              answered_worker=NULL, answered_attempt=NULL, answered_leased_at=NULL
              WHERE task_id=? AND state='failed' AND COALESCE(reply,'')='' AND reason IN (?,?)
              AND EXISTS (SELECT 1 FROM task_append_state st WHERE st.task_id=task_additions.task_id
                          AND st.enabled=1 AND st.lease_worker=answered_worker
                          AND st.lease_attempt=answered_attempt AND st.lease_leased_at=answered_leased_at)""",
           task_id, "原轮未成功或无法确认原会话，未执行追加", "执行中断或租约已失效，无法确认追加结果")


def lease_lost(db, task_id, now):
    _restore_v1(db, task_id)
    _reset_claims(db, task_id)
    db.run("""UPDATE task_append_state SET open=0, opened_at=NULL, opened_worker=NULL, opened_attempt=NULL,
              opened_leased_at=NULL, updated_at=? WHERE task_id=?""", now, task_id)


def _forward(s, t, now):
    """One private continuation per failed run. Do not put private messages into a task prompt,
    title, receipt or event. The original ids and receipts remain addressable on both tasks."""
    db = s.db
    source = t["id"]
    todo = db.all("""SELECT id,idempotency_key FROM task_additions WHERE task_id=?
                     AND state IN ('pending','received') AND NOT EXISTS
                     (SELECT 1 FROM task_append_forward f WHERE f.addition_id=task_additions.id)
                     ORDER BY seq""", source)
    if not todo or not still_authorized(s, t):
        return
    if t.get("dispatch_parent"):
        try:
            s.dispatch_tools.check_counts(s, t["dispatch_parent"])
        except HTTPException as exc:
            _fail_unanswered(s, source, exc.detail["error_msg"], now)
            return
    if t.get("allow_dispatch_tools"):
        try:
            s.dispatch_tools.principal(s, t)
        except HTTPException:
            return
    tid = "t_" + secrets.token_hex(8)
    key = t["session_key"] or "continue:" + source
    if not t["session_key"]:
        if db.one("SELECT 1 FROM tasks WHERE session_key=?", key) or db.one(
                "SELECT 1 FROM sessions WHERE session_key=?", key):
            # An unrelated user already took the derived name. Never join that conversation.
            key = "continue:" + tid
        db.run("UPDATE tasks SET session_key=? WHERE id=?", key, source)
        saved = db.one("SELECT native_session_id FROM task_resume WHERE task_id=?", source)
        if saved and t["worker_id"]:
            db.run("""INSERT INTO sessions(session_key,worker_id,adapter,native_session_id,updated_at)
                      VALUES(?,?,?,?,?)""", key, t["worker_id"], t["adapter"], saved["native_session_id"], now)
            db.run("DELETE FROM task_resume WHERE task_id=?", source)
    # Copy the frozen dispatch contract, never a previous lease, result, retry budget or credentials.
    fields = """allow_dispatch_tools,dispatch_parent,project,psession,repo,base_ref,workdir,adapter,adapter_auto,adapter_from_project,
        pin_worker,pool_actor,project_from,created_by,source,submitter,client,client_app,client_key_id,
        submitter_email,submitter_member_id,priority,max_attempts,no_auto_retry,task_type,task_type_from,
        policy_version,policy_scope,policy_items,policy_plan,policy_overridden,prefer,resource_class,resource_class_from,
        task_model,task_effort,needs,timeout_s,idle_timeout_s,checkout_paths,checkout_only,gemini_site,
        prompt_prefix,prompt_prefix_sha,prompt_prefix_text,push,allow_protected_push,require_changes"""
    db.run(f"""INSERT INTO tasks(id,kind,status,created_at,title,prompt,continued_from,session_key,
               adapter_inherited,require_parent_delivery,{fields})
               SELECT ?,'run','queued',?,?,?,?,?,1,0,{fields} FROM tasks WHERE id=?""",
           tid, now, "接续未处理的追加", "本轮只需确认已准备好接收追加。不要重做原任务，后续指令将逐条送达。",   # i18n-skip
           source, key, source)
    if t["pin_worker"] and continuation.inherited_pin(s, t) == t["pin_worker"]:
        db.run("UPDATE tasks SET pin_source='inherited' WHERE id=?", tid)
    if continuation.admin_run(s, t):
        db.run("INSERT INTO meta(key,value) VALUES(?,'1')", "admin-run:" + tid)
    if wb := s.wb_turns.turn(s, t):
        db.run("INSERT INTO wb_turns(tid,scope,top,digest) VALUES(?,?,?,?)", tid, wb["scope"], wb["top"], tid)
    _reset_claims(db, source)
    for row in todo:
        db.run("INSERT INTO task_append_forward VALUES(?,?,?,?)", row["id"], source, tid, row["idempotency_key"])
        db.run("UPDATE task_additions SET task_id=?, idempotency_key=NULL WHERE id=?", tid, row["id"])
    s.receipts.accepted(db, tid, now, **s.continuation_expectation(t | {"session_key": key}))
    db.event(tid, "queued", {"source": t["source"], "continued_from": source})


def close_task(s, task_id, reason, now):
    db = s.db
    _restore_v1(db, task_id)
    if db.one("SELECT 1 FROM task_additions WHERE task_id=? AND state IN ('pending','received')", task_id):
        # A local turn must never turn into an ordinary continuation without its verified files.
        t = db.one("SELECT * FROM tasks WHERE id=? AND id NOT IN local_snapshot_tasks", task_id)
        if t and t["status"] != "cancelled" and t["error_code"] not in ("SESSION_CLOSED", "CONTENT_BLOCKED"):
            _forward(s, t, now)
        _fail_unanswered(s, task_id, reason, now)
    db.run("""UPDATE task_append_state SET open=0, sealed_at=COALESCE(sealed_at, ?), updated_at=?
              WHERE task_id=?""", now, now, task_id)


# ---- who may read / append (person, site member instance, project, dispatcher grant)

def caller_principal(s, user):
    user = user or {}
    via = user.get("via")
    if via == "key":
        return {"kind": "admin-key", "client_id": None, "email": None}
    if via == "client":
        kid = user.get("client_id")
        if not kid:
            return None
        row = s.db.one("SELECT owner_email FROM client_keys WHERE id=? AND revoked_at IS NULL", kid)
        if not row:
            return None
        return {"kind": "key", "client_id": kid, "email": row["owner_email"]}
    if via == "session":
        email = user.get("email")
        return {"kind": "member", "email": email} if email else None
    return None


def task_principal(s, t):
    if t.get("client_key_id"):
        return {"kind": "key", "client_id": t["client_key_id"], "email": t.get("submitter_email")}
    if t.get("submitter_email"):
        return {"kind": "member", "email": t["submitter_email"]}
    if continuation.admin_run(s, t):
        return {"kind": "admin-key", "client_id": None, "email": None}
    return None


def same_principal(a, b):
    return bool(a and b and a["kind"] == b["kind"]
                and a.get("client_id") == b.get("client_id")
                and (a.get("email") or None) == (b.get("email") or None))


def still_authorized(s, t):
    """The task's own dispatch principal still holds current permission. Rechecks the site-scoped member
    instance, the project, the dispatcher key/grant and its project limit; a shared key never widens."""
    project = s.task_project(t)
    if not s.db.one("SELECT 1 FROM projects WHERE name=? AND archived_at IS NULL", project):
        return False
    p = task_principal(s, t)
    if not p:
        return False
    if p["kind"] == "admin-key":
        return bool(continuation.admin_run(s, t))
    return bool(continuation.authorized(s, t))


def visible(s, t, user):
    return same_principal(task_principal(s, t), caller_principal(s, user)) and still_authorized(s, t)


def admin(user):
    return bool(user and user.get("role") == "admin" and user.get("via") in ("key", "session"))


def read_output(s, t, user):
    """Project scope is checked by the caller. Reading never grants append or attachment access."""
    return admin(user) or visible(s, t, user)


def output_sequence(payload):
    """events.append_seq is NULL for ordinary events, positive for private
    output, 0 for accounting only. Fail closed even for malformed markers."""
    if not isinstance(payload, dict):
        return None
    if "append" in payload or "append_id" in payload or "append_meter" in payload:
        n = payload.get("append")
        return n if type(n) is int and 0 < n <= MAX_ITEMS and not payload.get("append_meter") else 0
    # A pre-negotiation Claude meter contains model/counters but no blocks.
    m = payload.get("message")
    if (payload.get("type") == "assistant" and isinstance(m, dict) and "model" in m
            and m.keys() <= {"id", "model", "usage"}):
        return 0


def event_filter(allow):
    # Apply before ORDER BY / LIMIT so private rows cannot crowd out the public tail.
    return "(append_seq IS NULL OR append_seq > 0)" if allow else "append_seq IS NULL"


# ---- eligibility and read views

def eligibility(s, t, user, now, files=False):
    if not visible(s, t, user):
        return {"visible": False, "can_append": False, "code": None, "reason": None}
    if (t.get("kind") or "run") != "run":
        return _deny("APPEND_RUN_ONLY", "仅执行任务支持追加内容。")
    status = t.get("status")
    if status == "queued":
        v = queued_version(s, t)
        reason = "任务排队中，追加将在执行器启动后下发"
    elif status in ACTIVE:
        if not t.get("worker_id") or not t.get("leased_at") or (t.get("lease_expires_at") or "") <= now:
            return _deny("APPEND_LEASE_EXPIRED", "任务暂无有效租约，请稍后重试或用 continue_from 提交后续任务。")
        st = _state(s, t["id"])
        v = st["enabled"] if st and _gen_ok(st, "lease", t) else 0
        if v and st["sealed_at"] and _gen_ok(st, "sealed", t):
            return _deny("APPEND_SEALED", "工位已停止接收追加内容，请用 continue_from 提交后续任务。")
        reason = ("工位已接收任务，追加将在执行器启动后下发" if not v or not st["open"]
                  else "当前命令结束后，工位将依次处理追加")
    else:
        return _deny("APPEND_FINISHED", "任务已结束，请用 continue_from 提交后续任务。")
    if not v or (files and v < 2):
        return _deny("APPEND_UNSUPPORTED", "当前工位不支持带附件的追加" if files else "当前工位不支持追加")
    n = s.db.one("SELECT COUNT(*) n FROM task_additions WHERE task_id=?", t["id"])["n"]
    if n >= MAX_ITEMS:
        return _deny("APPEND_LIMIT", f"追加已达上限（{MAX_ITEMS} 条），请用 continue_from 提交后续任务。")
    return {"visible": True, "can_append": True, "code": None, "reason": reason}


# A forwarded item's public id never changes, including on retry of its original request.
ON_TASK = """(task_id=? OR id IN (SELECT addition_id FROM task_append_forward WHERE source_id=?))"""


def additions(s, task_id):
    rows = s.db.all(f"SELECT * FROM task_additions WHERE {ON_TASK} ORDER BY seq", task_id, task_id)
    return [_view(s, r, links=True) for r in rows]


def annotate(s, out, t, user, now, *, detail=False):
    """Top-level fields for get_task_status / web detail / get_task_result. can_append is a safe bool for
    every viewer. Admin detail is text-only and never includes attachment links."""
    e = eligibility(s, t, user, now)
    if not e["visible"]:
        out["can_append"] = False
        if detail and admin(user):
            rows = s.db.all(f"""SELECT id,prompt,state,reply,reason FROM task_additions
                                WHERE {ON_TASK} ORDER BY seq""", t["id"], t["id"])
            if rows:
                out["additions"] = rows
        return out
    out["can_append"] = bool(e["can_append"])
    out["append_reason"] = e["reason"] or ""
    out["additions"] = additions(s, t["id"])
    if any("attachments" in a for a in out["additions"]) and not visible(s, t, user):
        # A relay request can span a grant change.
        out.pop("additions")
        out.pop("append_reason")
        out["can_append"] = False
    elif detail and t["kind"] == "run":
        # Only op_status, behind the original dispatcher's visibility check, including finished turns.
        try:
            inputs = s.chosen_inputs(t["id"], require_submission=True)
        except json.JSONDecodeError:
            inputs = None  # An unreadable selection must not turn an empty file list into proof of zero.
        out["recovery_scope"] = {
            "own": True,
            "input_count": len(inputs) if inputs is not None else None,
            "prep_failed": continuation.restore_failed_before_launch(s, t, out),
        }
    return out


# ---- submitter POST /v1/tasks/{task_id}/append

def _clean_key(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(400, {"error_code": "BAD_IDEMPOTENCY_KEY",
                                  "error_msg": "idempotency_key 必须是字符串"})
    key = value.strip()
    if not key:
        return None
    if len(key) > MAX_KEY or any(ord(ch) < 32 for ch in key):
        raise HTTPException(400, {"error_code": "BAD_IDEMPOTENCY_KEY",
                                  "error_msg": f"idempotency_key 最多 {MAX_KEY} 个字符且不能含控制字符"})
    return key


def _check_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip():
        raise HTTPException(400, {"error_code": "EMPTY_PROMPT", "error_msg": "追加内容不能为空"})
    if len(prompt) > MAX_PROMPT:
        raise HTTPException(400, {"error_code": "APPEND_TOO_LONG",
                                  "error_msg": f"追加内容最多 {MAX_PROMPT} 字"})
    if "\x00" in prompt:
        raise HTTPException(400, {"error_code": "BAD_APPEND", "error_msg": "追加内容不能包含 NUL 字符"})


def _insert(s, t, prompt, key, user, now, files):
    draft = s.claim_draft(files, user, for_append=True) if files else None
    # A refusal here must escape route(), never select its continuation fallback.
    s.require_settlement_balance(s.db)
    if s.member_quota.require(s.db, t.get("submitter_member_id"), run=t):
        s.member_quota.restrict(s.db, t["id"])
    seq = s.db.one("SELECT COALESCE(MAX(seq),0)+1 n FROM task_additions WHERE task_id=?", t["id"])["n"]
    aid = "ap_" + secrets.token_hex(8)
    s.db.run("""INSERT INTO task_additions(id,task_id,seq,prompt,state,idempotency_key,created_at,
                created_by,submitter_email,submitter_member_id,client_key_id)
                VALUES(?,?,?,?,'pending',?,?,?,?,?,?)""",
             aid, t["id"], seq, prompt, key, now, user.get("name"),
             t.get("submitter_email"), t.get("submitter_member_id"), t.get("client_key_id"))
    s.safety_policy.bind(s.db, user, aid)
    if draft:
        s.freeze_selection(draft, set(files), s.input_owner(user))
        s.db.run("INSERT INTO task_append_files VALUES(?,?,?)", draft, aid, json.dumps(files))
    s.db.conn.after_commit(lambda: s.db.append_hub.notify(t["id"]))
    return s.db.one("SELECT * FROM task_additions WHERE id=?", aid)


def conflict():
    raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN",
                              "error_msg": "该 idempotency_key 已用于另一条请求"})


def submit(s, task_id, prompt, idempotency_key, user, now, attachments=()):
    _check_prompt(prompt)
    key = _clean_key(idempotency_key)
    files = list(dict.fromkeys(attachments))
    s.require_submitter(user)
    with s.db.conn.transaction():
        t = s.get_task(task_id, user)
        s.dispatch_tools.check_turn(s, user, t)
        if not same_principal(task_principal(s, t), caller_principal(s, user)):
            raise HTTPException(403, {"error_code": "APPEND_FORBIDDEN",
                                      "error_msg": "仅原提交人可追加内容。"})
        if not still_authorized(s, t):
            raise HTTPException(403, {"error_code": "APPEND_REVOKED",
                                      "error_msg": "提交权限已失效，请重新接入后用 continue_from 提交后续任务。"})
        if key:
            existing = s.db.one("""SELECT * FROM task_additions WHERE (task_id=? AND idempotency_key=?)
                OR id IN (SELECT addition_id FROM task_append_forward WHERE source_id=? AND original_key=?)""",
                                task_id, key, task_id, key)
            if existing:
                if existing["prompt"] != prompt or _file_ids(s, existing["id"]) != files:
                    conflict()
                return {"task_id": task_id, "addition": _view(s, existing), "created": False}
        e = eligibility(s, t, user, now, bool(files))
        if not e["can_append"]:
            raise HTTPException(409, {"error_code": e["code"], "error_msg": e["reason"]})
        row = _insert(s, t, prompt, key, user, now, files)
        return {"task_id": task_id, "addition": _view(s, row), "created": True}


def _digest(body):
    # Bind the decision to caller-supplied work, independent of CLI/HTTP/MCP transport metadata.
    data = body.model_dump(mode="json", exclude={"source", "submitter", "client", "client_app",
                                                "web_user", "created_by", "idempotency_key", "local_snapshot"})
    if not body.allow_dispatch_tools:
        data.pop("allow_dispatch_tools")
    if body.workspace is None:
        data.pop("workspace")
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def record(s, body, task, addition=None, reason=None):
    if body.idempotency_key:
        s.db.run("INSERT INTO task_append_routes VALUES(?,?,?,?,?)", body.idempotency_key, _digest(body),
                 task["id"], addition and addition["id"], reason)


def response(s, t, user, addition=None, reason=None, created=False):
    out = s.submission_view(t, created, user) | {"appended": bool(addition)}
    if addition:
        out["addition"] = {k: addition[k] for k in ("id", "prompt", "state")}
        out["addition"]["attachments"] = _file_ids(s, addition["id"])
    if reason:
        out["append_reason"] = reason
    return out


def route(s, body, parent, user):
    """Called under BEGIN IMMEDIATE, before changing a standalone task's session binding.
    Replay the persisted choice before checking the queue, the channel, or draft availability."""
    key = body.idempotency_key
    if key:
        s.task_deletion.check_submission(s.db, key)
        saved = s.db.one("SELECT * FROM task_append_routes WHERE idempotency_key=?", key)
        if saved:
            t = s.get_task(saved["task_id"], user)
            if (saved["digest"] != _digest(body) or not visible(s, t, user)
                    or s.task_project(t) != s.task_project(parent)):
                conflict()
            item = None
            if saved["addition_id"]:
                item = s.db.one(f"SELECT * FROM task_additions WHERE id=? AND {ON_TASK}",
                                saved["addition_id"], t["id"], t["id"])
                if not item:
                    conflict()
            return response(s, t, user, item, saved["reason"]), None
        if s.db.one("SELECT 1 FROM tasks WHERE idempotency_key=?", key):
            # A pre-upgrade continuation must go through create_task's normal replay checks.
            return None, None
    t = parent
    if parent["session_key"]:
        t = s.db.one("""SELECT * FROM tasks WHERE session_key=? AND kind='run'
                     AND status IN ('queued','leased','running') ORDER BY created_at,rowid LIMIT 1""",
                     parent["session_key"])
    if not t or t["status"] not in (*ACTIVE, "queued"):
        return None, None
    s.dispatch_tools.check_turn(s, user, t)
    if (s.task_project(t) != s.task_project(parent) or not visible(s, parent, user)
            or not visible(s, t, user)):
        return None, "前序任务的提交人或项目不同。"
    if body.workspace is not None:
        return None, "附带了新的本地项目，按续单执行"
    pin = s.resolve_pin(body.pin_worker or body.worker_id)
    if pin:
        s.require_pool(pin, user)
    if pin and pin != (t["worker_id"] or t["pin_worker"] or (s.session_row(t) or {}).get("worker_id")):
        return None, "指定了不同的机器"
    if body.adapter and body.adapter != t["adapter"]:
        return None, "指定了不同的执行器"
    if body.model or body.reasoning_effort:
        actual = s.run_models.view(t)["card"] or {}
        if body.model and body.model != (actual.get("actual_model") or t["task_model"] or t["claude_default_model"]):
            return None, "指定了不同的模型"
        if body.reasoning_effort and body.reasoning_effort != (actual.get("actual_effort") or t["task_effort"]):
            return None, "指定了不同的推理强度"
    if (body.output_refs or body.checkout_only or body.checkout_paths or body.prompt_prefix
            or (body.base_ref and body.base_ref != t["base_ref"])
            or (body.workdir and body.workdir != t["workdir"])):
        return None, "指定参数需单独准备输入文件。"
    if len(body.prompt) > MAX_PROMPT:
        return None, f"追加内容最多 {MAX_PROMPT} 字"
    _check_prompt(body.prompt)
    now = s.now()
    e = eligibility(s, t, user, now, bool(body.attachments))
    if not e["can_append"]:
        return None, None if e["code"] == "APPEND_SEALED" else e["reason"]
    item = _insert(s, t, body.prompt, None, user, now, list(dict.fromkeys(body.attachments)))
    record(s, body, t, item)
    return response(s, t, user, item), None


def get_addition(s, task_id, addition_id, user):
    """Completion receipt lookup by append id (authorized original dispatcher only)."""
    t = s.get_task(task_id)
    if not visible(s, t, user):
        raise HTTPException(404, {"error_code": "NOT_FOUND"})
    row = s.db.one(f"SELECT * FROM task_additions WHERE id=? AND {ON_TASK}", addition_id, task_id, task_id)
    if not row:
        raise HTTPException(404, {"error_code": "APPEND_NOT_FOUND", "error_msg": "追加条目不存在"})
    item = _view(s, row, links=True)
    if "attachments" in item and not visible(s, t, user):
        raise HTTPException(404, {"error_code": "NOT_FOUND"})
    return {"task_id": t["id"], "addition": item}


# ---- worker POST /w/tasks/{task_id}/append (owner verified by the caller)

def _fail_unanswered(s, task_id, reason, now):
    s.db.run("""UPDATE task_additions SET state='failed', reason=?, answered_at=?, answered_worker='system'
                WHERE task_id=? AND state IN ('pending','received')""", reason[:MAX_REASON], now, task_id)


def _reset_stale(s, t):
    s.db.run("""UPDATE task_additions SET state='pending', received_worker=NULL, received_at=NULL,
                received_attempt=NULL, received_leased_at=NULL WHERE task_id=? AND state='received'
                AND (received_worker IS NOT ? OR received_attempt IS NOT ? OR received_leased_at IS NOT ?)""",
             t["id"], t["worker_id"], t["attempt"], t["leased_at"])


def _seal(s, t, now):
    s.db.run("""UPDATE task_append_state SET open=0, sealed_at=?, sealed_worker=?, sealed_attempt=?,
                sealed_leased_at=?, updated_at=? WHERE task_id=?""",
             now, t["worker_id"], t["attempt"], t["leased_at"], now, t["id"])


def _claim(s, t, now):
    """At most BATCH items: unanswered items already claimed by this generation first, then pending ones
    marked received atomically. Re-polling returns the same claimed items once (no duplicates)."""
    gen = (t["worker_id"], t["attempt"], t["leased_at"])
    existing = s.db.all("""SELECT id,prompt FROM task_additions WHERE task_id=? AND state='received'
                           AND received_worker IS ? AND received_attempt IS ? AND received_leased_at IS ?
                           ORDER BY seq LIMIT ?""", t["id"], *gen, BATCH)
    items = [{"id": r["id"], "prompt": r["prompt"]} for r in existing]
    seen = {r["id"] for r in existing}
    room = BATCH - len(items)
    if room > 0:
        for r in s.db.all("""SELECT id,prompt FROM task_additions WHERE task_id=? AND state='pending'
                             ORDER BY seq LIMIT ?""", t["id"], room):
            if r["id"] in seen:
                continue
            if s.safety_tasks.repeated(s, r):
                s.db.run("""UPDATE task_additions SET state='failed', reason=?, answered_at=?, answered_worker='system'
                            WHERE id=? AND state='pending'""", s.safety_tasks.BLOCKED, now, r["id"])
                continue
            cur = s.db.run("""UPDATE task_additions SET state='received', received_at=?, received_worker=?,
                              received_attempt=?, received_leased_at=?
                              WHERE id=? AND task_id=? AND state='pending'""", now, *gen, r["id"], t["id"])
            if cur.rowcount == 1:
                items.append({"id": r["id"], "prompt": r["prompt"]})
                seen.add(r["id"])
    return items


def has_files(db, items):
    ids = json.dumps([item["id"] for item in items])
    return db.one("SELECT 1 FROM task_append_files WHERE addition_id IN (SELECT value FROM json_each(?))", ids)


def sign_batch(s, items):
    for item in items:
        files = _files(s, item["id"], s.LEASE_URL_TTL)
        if files:
            item["attachments"] = files


def _reply(s, t, body, now):
    aid = getattr(body, "id", None)
    state = getattr(body, "state", None)
    reply = getattr(body, "reply", None)
    reason = getattr(body, "reason", None)
    if not isinstance(aid, str) or not aid:
        raise HTTPException(400, {"error_code": "BAD_APPEND_REPLY", "error_msg": "缺少追加编号 id"})
    if state not in ("done", "failed"):
        raise HTTPException(400, {"error_code": "BAD_APPEND_REPLY", "error_msg": "state 只能是 done 或 failed"})
    if reply is not None and not isinstance(reply, str):
        raise HTTPException(400, {"error_code": "BAD_APPEND_REPLY", "error_msg": "reply 必须是字符串"})
    if len(reply or "") > MAX_REPLY:
        raise HTTPException(400, {"error_code": "APPEND_REPLY_TOO_LONG",
                                  "error_msg": f"回复最多 {MAX_REPLY} 个字符"})
    if reason is not None and not isinstance(reason, str):
        raise HTTPException(400, {"error_code": "BAD_APPEND_REPLY", "error_msg": "reason 必须是字符串"})
    reason = (reason or "").strip() or None
    if reason is not None and len(reason) > MAX_REASON:
        raise HTTPException(400, {"error_code": "BAD_APPEND_REPLY",
                                  "error_msg": f"reason 最多 {MAX_REASON} 个字符"})
    if state == "failed" and not reason:
        reason = "工位未能完成追加内容。"
    row = s.db.one("SELECT * FROM task_additions WHERE task_id=? AND id=?", t["id"], aid)
    if not row:
        raise HTTPException(404, {"error_code": "APPEND_NOT_FOUND", "error_msg": "追加条目不存在"})
    if row["state"] in ("done", "failed"):
        if (row["state"] == state and (row["reply"] or "") == (reply or "")
                and (row["reason"] or "") == (reason or "")):
            return {"ok": True}
        raise HTTPException(409, {"error_code": "APPEND_ALREADY_ANSWERED",
                                  "error_msg": "该追加已回复，不能更改"})
    if row["state"] != "received" or not (
            row["received_worker"] == t["worker_id"] and row["received_attempt"] == t["attempt"]
            and row["received_leased_at"] == t["leased_at"]):
        raise HTTPException(409, {"error_code": "APPEND_NOT_CLAIMED",
                                  "error_msg": "该追加尚未下发给当前租约"})
    cur = s.db.run("""UPDATE task_additions SET state=?, reply=?, reason=?, answered_at=?, answered_worker=?,
                      answered_attempt=?, answered_leased_at=?
                      WHERE id=? AND task_id=? AND state='received'
                      AND received_worker IS ? AND received_attempt IS ? AND received_leased_at IS ?""",
                   state, reply, reason, now, t["worker_id"], t["attempt"], t["leased_at"],
                   aid, t["id"], t["worker_id"], t["attempt"], t["leased_at"])
    if cur.rowcount != 1:
        raise HTTPException(409, {"error_code": "APPEND_NOT_CLAIMED",
                                  "error_msg": "该追加状态已变化，请重新获取"})
    return {"ok": True}


def idle(s, t):
    """Read-only: would this lease's poll neither deliver nor change anything? In doubt False: worker_action decides
    (and refuses) inside the write transaction."""
    st = _state(s, t["id"])
    return bool(st and st["enabled"] and _gen_ok(st, "lease", t) and st["open"] and _gen_ok(st, "opened", t)
                and not (st["sealed_at"] and _gen_ok(st, "sealed", t))
                and not s.db.one("""SELECT 1 FROM task_additions WHERE task_id=? AND state IN ('pending','received')
                                    LIMIT 1""", t["id"])
                and still_authorized(s, t))


def waiting(s, worker_id, leases, now):
    """Which of a worker's own running leases a poll would hand something new. Ids only, one read-only query. The
    poll that follows checks the lease and the dispatcher's permission again."""
    return [r["id"] for r in s.db.all(f"""
        SELECT DISTINCT t.id FROM json_each(?) j
        JOIN tasks t ON t.id=json_extract(j.value,'$[0]')
        JOIN task_append_state st ON st.task_id=t.id
        WHERE t.worker_id=? AND t.attempt=json_extract(j.value,'$[1]') AND t.leased_at=json_extract(j.value,'$[2]')
          AND t.kind='run' AND t.status IN {ACTIVE} AND t.lease_expires_at>?
          AND st.enabled AND st.open AND st.opened_worker=t.worker_id AND st.opened_attempt=t.attempt
          AND st.opened_leased_at=t.leased_at
          AND EXISTS(SELECT 1 FROM task_additions a WHERE a.task_id=t.id AND a.state='pending')
          AND (SELECT COUNT(*) FROM task_additions a WHERE a.task_id=t.id AND a.state='received'
               AND a.received_worker=t.worker_id AND a.received_attempt=t.attempt
               AND a.received_leased_at=t.leased_at)<{BATCH}""", json.dumps(leases), worker_id, now)]


async def watch(s, request, worker_id, leases, seconds):
    """Hold one request for all running leases of a worker. No thread, transaction or database connection is held
    while it waits."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, min(seconds, WATCH_SECONDS))
    ids = {lease[0] for lease in leases}
    event = asyncio.Event()
    entry = loop, event

    async def disconnected():
        try:
            await request.receive()     # the body has been read: only a disconnect can follow
        finally:
            event.set()

    hub = s.db.append_hub
    gone = asyncio.create_task(disconnected())
    hub.add(ids, entry)                 # before the first look, so that nothing falls in between
    try:
        while True:
            event.clear()
            if gone.done() or s.shutting_down():
                return []
            with s.db.conn.reading():
                found = waiting(s, worker_id, leases, s.now())
            left = deadline - loop.time()
            if found or left <= 0:
                return found
            try:
                await asyncio.wait_for(event.wait(), min(left, WATCH_RECHECK))
            except asyncio.TimeoutError:
                pass
    finally:
        hub.remove(ids, entry)
        gone.cancel()
        await asyncio.gather(gone, return_exceptions=True)


def worker_action(s, t, body, now):
    action = getattr(body, "action", None)
    st = _state(s, t["id"])
    if not st or not st["enabled"] or not _gen_ok(st, "lease", t):
        raise HTTPException(409, {"error_code": "APPEND_UNSUPPORTED",
                                  "error_msg": "该租约未启用运行中追加"})
    if action in ("open", "poll", "seal") and not still_authorized(s, t):
        # Revoked dispatcher: never deliver; give accepted items an explicit failed receipt and seal.
        _fail_unanswered(s, t["id"], "提交人授权已撤销，已停止下发。", now)
        _seal(s, t, now)
        if action == "open":
            return {"open": False, "reason": "提交人授权已撤销，已停止下发。"}
        return {"open": False, "items": [], "reason": "提交人授权已撤销，已停止下发。"}
    if action == "open":
        if st["sealed_at"] and _gen_ok(st, "sealed", t):
            return {"open": False, "reason": "追加通道已关闭。"}
        s.db.run("""UPDATE task_append_state SET open=1, opened_at=?, opened_worker=?, opened_attempt=?,
                    opened_leased_at=?, updated_at=? WHERE task_id=?""",
                 now, t["worker_id"], t["attempt"], t["leased_at"], now, t["id"])
        return {"open": True}
    if action == "poll":
        if st["sealed_at"] and _gen_ok(st, "sealed", t):
            return {"open": False, "items": []}
        if not st["open"] or not _gen_ok(st, "opened", t):
            raise HTTPException(409, {"error_code": "APPEND_NOT_OPEN", "error_msg": "追加通道尚未开启"})
        _reset_stale(s, t)
        return {"open": True, "items": _claim(s, t, now)}
    if action == "reply":
        return _reply(s, t, body, now)
    if action == "seal":
        if st["sealed_at"] and _gen_ok(st, "sealed", t):
            return {"open": False, "items": []}
        _reset_stale(s, t)
        if not st["open"] and s.db.one(
                "SELECT 1 FROM task_additions WHERE task_id=? AND state IN ('pending','received')", t["id"]):
            raise HTTPException(409, {"error_code": "APPEND_NOT_OPEN", "error_msg": "请先开启追加通道"})
        items = _claim(s, t, now)
        if items:
            # Only seal authorizes execution. Keep legacy item shapes, including
            # attachment manifests, unchanged. Sequence survives partial retries.
            numbers = {row["id"]: row["seq"] for row in s.db.all(
                "SELECT id,seq FROM task_additions WHERE task_id=? AND state='received'", t["id"])}
            if not st.get("output_started"):
                s.db.run("UPDATE task_append_state SET output_started=1 WHERE task_id=?", t["id"])
                s.db.conn.after_commit(lambda: s.db.live.require_tag(t["id"]))
            return {"open": True, "items": items, OUTPUT: numbers}
        _seal(s, t, now)
        return {"open": False, "items": []}
    raise HTTPException(400, {"error_code": "BAD_ACTION", "error_msg": "action: open | poll | reply | seal"})
