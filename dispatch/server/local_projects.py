"""Browser local projects. Each turn is a fresh isolated lease of a verified v1 manifest.

The opaque binding is a conversation identifier, never a native worker session or a
directory handle. Only the owning web membership can read it. Object reads happen
outside the DB write lock, followed by a fresh ownership and head check.
"""
import json
import re
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from common import local_snapshot as spec
from server import local_snapshot_settings, snapshot_attachments, workbench

SCHEMA = """
CREATE TABLE IF NOT EXISTS local_snapshot_tasks(tid TEXT PRIMARY KEY NOT NULL);
CREATE TABLE IF NOT EXISTS local_project_turns(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, tid TEXT UNIQUE NOT NULL,
    scope TEXT NOT NULL, binding TEXT NOT NULL, name TEXT NOT NULL,
    version TEXT UNIQUE NOT NULL, parent TEXT, request_key TEXT UNIQUE NOT NULL, digest TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS local_project_history ON local_project_turns(scope,binding,seq);
"""

TOKEN = "^[a-f0-9]{32}$"


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1)
    attachment_id: str = Field(pattern=r"^a_[a-f0-9]{16}$")
    idempotency_key: str = Field(min_length=1, max_length=200)
    name: str | None = Field(default=None, max_length=255)
    binding: str | None = Field(default=None, pattern=TOKEN)
    version: str | None = Field(default=None, pattern=TOKEN)


def missing():
    return HTTPException(404, {"error_code": "NOT_FOUND", "error_msg": "未找到当前账号和项目的本地对话"})


def stale():
    return HTTPException(409, {"error_code": "LOCAL_SNAPSHOT_STALE",
                               "error_msg": "快照版本或内容不一致，请刷新对话或重新选择文件夹上传。"})


def scope(s, user, project):
    if user.get("via") != "session" or not user.get("email"):
        raise HTTPException(403, {"error_code": "SESSION_REQUIRED"})
    s.project_allowed(user, project)
    p = s.project_open(project)
    member = s.member_instance(user["email"])
    live = s.member_identity(user["email"])
    if not member or not live or (live["role"] != "admin" and project not in s.member_projects(user["email"])):
        raise missing()
    return workbench.fingerprint(s.project(), member, project, p.get("created_at"))


def visible(s, task, caller):
    # Generic task/result/download routes also expose signed links. A project grant alone
    # must not confer access to another member's computer files. Workers run without CUR_USER.
    if not task.get("local_snapshot") or not caller:
        return True
    try:
        s.check_turn_owner(task, caller)
    except HTTPException:
        return False
    return True


# No titles, descriptions, receipts, paths, signed links or output metadata.
_STATUS_FIELDS = ("id", "project", "status", "worker_id", "created_at", "leased_at", "started_at")


def admin_status(task):
    return {k: task[k] for k in _STATUS_FIELDS} | {"local_snapshot": True, "redacted": True}


def admin_active(s, user):
    allow = s.allowed_projects(user)
    where = " AND " + s.p_sql(allow) if allow is not None else ""
    rows = s.db.all(f"""SELECT {','.join(_STATUS_FIELDS)} FROM tasks
                        WHERE id IN local_snapshot_tasks AND status IN ('queued','leased','running'){where}
                        ORDER BY created_at, id""", *(allow or []))
    return [admin_status(row) for row in rows]


def list_filter(s, caller):
    # Internal reports may have no acting principal. Only a complete identity
    # can add private rows to the ordinary task scope.
    caller = caller or {}
    if caller.get("via") == "session" and caller.get("email"):
        return "(id NOT IN local_snapshot_tasks OR (client_key_id IS NULL AND submitter_member_id=?))", [s.member_instance(caller["email"])]
    if caller.get("via") == "client" and caller.get("client_id"):
        return "(id NOT IN local_snapshot_tasks OR client_key_id=?)", [caller["client_id"]]
    if caller.get("via") == "key":
        return "(id NOT IN local_snapshot_tasks OR (client_key_id IS NULL AND submitter_email IS NULL))", []
    return "id NOT IN local_snapshot_tasks", []


def cache_key(visibility):
    """A shared page or nested count containing IDs needs the same owner scope as the SQL."""
    if visibility is not None:
        clause, args = visibility
        return clause, tuple(args)


def hidden_order_ids(conn, visibility):
    """Use the ledger's own read snapshot so pagination, totals and CSV rows agree."""
    if visibility is None:
        return set()
    clause, args = visibility
    sources = ["tasks"]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_usage'").fetchone():
        sources.append("deleted_usage")
    return {r[0] for table in sources for r in conn.execute(
        f"SELECT id FROM {table} WHERE id IN local_snapshot_tasks AND ({clause}) IS NOT TRUE", args)}


def _hidden_ids(s, user, ids):
    if not ids:
        return set()
    allow = s.allowed_projects(user)
    blocked = set()
    for row in s.db.all("""SELECT id,project,1 AS local_snapshot,client_key_id,submitter_email,submitter_member_id
                           FROM tasks WHERE id IN local_snapshot_tasks
                           AND id IN (SELECT value FROM json_each(?))""", json.dumps(list(ids))):
        if (allow is not None and s.task_project(row) not in allow) or not visible(s, row, user):
            blocked.add(row["id"])
    return blocked


def filter_receipts(s, user, events):
    blocked = _hidden_ids(s, user, {ev["task_id"] for ev in events})
    return [ev for ev in events if ev["task_id"] not in blocked]


def filter_storage(s, user, projects):
    # Worker directories are named by task id. Keep the aggregate bytes intact.
    def task_id(item):
        return re.sub(r"-retry-[0-9]+$", "", item["name"])

    blocked = _hidden_ids(s, user, {task_id(d) for p in projects for d in p["top"]})
    for p in projects:
        p["top"] = [d for d in p["top"] if task_id(d) not in blocked]


def turn(s, owner, binding, version=None):
    row = s.db.one("""SELECT l.*,t.status,t.project FROM local_project_turns l JOIN tasks t ON t.id=l.tid
                      WHERE l.scope=? AND l.binding=? AND (? IS NULL OR l.version=?)
                      ORDER BY l.seq DESC LIMIT 1""", owner, binding, version, version)
    if not row:
        raise missing()
    return row


def summary(row):
    return {"id": row["tid"], **{k: row[k] for k in ("project", "name", "binding", "version", "status")}}


def resume_from(s, head):
    """Only a terminal failed or cancelled tail can fall back to its last successful files."""
    if head["status"] not in ("failed", "cancelled"):
        return head
    return s.db.one("""SELECT l.*,t.status,t.project FROM local_project_turns l JOIN tasks t ON t.id=l.tid
                       WHERE l.scope=? AND l.binding=? AND l.seq<? AND t.status='succeeded'
                       ORDER BY l.seq DESC LIMIT 1""", head["scope"], head["binding"], head["seq"])


def history(s, user, project, binding):
    owner = scope(s, user, project)
    head = turn(s, owner, binding)
    rows = s.db.all("""SELECT l.version,t.id,t.status,t.prompt,t.result,t.error_msg FROM local_project_turns l
                       JOIN tasks t ON t.id=l.tid WHERE l.scope=? AND l.binding=? AND l.seq<=?
                       ORDER BY l.seq""", owner, binding, head["seq"])
    for row in rows:
        result = json.loads(row.pop("result") or "{}") or {}
        row["final_text"] = result.get("final_text") or ""
        row["local_snapshot_skipped"] = result.get("local_snapshot_skipped") or []
    latest = s.get_task(head["tid"])
    s.output_recovery.annotate(s, [latest], s.now())
    base = resume_from(s, head)
    resume = base["version"] if base and base["version"] != head["version"] else None
    return summary(head) | {"history": rows, "outputs_delivery": latest.get("outputs_delivery"),
                            "resume_version": resume}


def context(s, task):   # i18n-skip: for the AI, not a page
    """Only the recent verified conversation, without introducing affinity or reusing a checkout."""
    rows = s.db.all("""SELECT t.prompt,t.result FROM local_project_turns cur
                       JOIN local_project_turns prev ON prev.binding=cur.binding AND prev.scope=cur.scope
                       JOIN tasks t ON t.id=prev.tid
                       WHERE cur.tid=? AND prev.seq<cur.seq AND t.status='succeeded'
                       ORDER BY prev.seq DESC LIMIT 8""", task["id"])
    if not rows:
        return ""
    lines = []
    for row in reversed(rows):
        reply = (json.loads(row["result"] or "{}") or {}).get("final_text") or ""
        lines.append("用户：" + row["prompt"][:1200] + "\n回复：" + str(reply)[:1200])
    return ("【本地项目历史，仅供参考。当前文件以上传的最新快照为准】\n" +
            "\n".join(lines) + "\n\n【本次要求】\n")


def manifests(s, row):
    if row["status"] != "succeeded":
        raise HTTPException(409, {"error_code": "LOCAL_SNAPSHOT_NOT_READY",
                                  "error_msg": "请等待上一轮成功并完成变更包回传。"})
    tid = row["tid"]
    chosen = s.chosen_inputs(tid)
    if not chosen or len(chosen) != 1:
        raise stale()
    source = s.db.one("SELECT * FROM attachments WHERE task_id=? AND id=? AND role='input'",
                      tid, next(iter(chosen)))
    result = s.db.one(f"""SELECT a.* FROM attachments a JOIN tasks t ON a.task_id=t.id
                         WHERE a.task_id=? AND a.role='output' AND a.name=? AND a.status='ready'
                         AND a.created_at>=t.leased_at AND {snapshot_attachments.CURRENT_OUTPUT}
                         ORDER BY a.rowid DESC LIMIT 1""", tid, spec.OUTPUT)
    if not source or not result:
        raise stale()
    original, files = snapshot_attachments.manifests(s, source)
    output, changes = snapshot_attachments.manifests(s, result)
    if original != output or any(text is None and path not in files for path, text in changes.items()):
        raise stale()
    return original, files, changes


def files(s, user, project, binding, version):
    owner = scope(s, user, project)
    row = turn(s, owner, binding, version)
    key, source, changes = manifests(s, row)
    if owner != scope(s, user, project):
        raise missing()
    return {"input": {"id": key, "version": 1, "files": [{"path": p, "text": v} for p, v in source.items()]},
            "output": {"id": key, "version": 1, "changes": [{"path": p, "text": v} for p, v in changes.items()]}}


def check_next(s, previous, draft):
    old_id, files, delta = manifests(s, previous)
    new_id, incoming = snapshot_attachments.manifests(s, draft)
    for path, value in delta.items():
        if value is None:
            del files[path]
        else:
            files[path] = value
    if new_id == old_id or files != incoming:
        raise stale()


def submit(s, user, body):
    owner = scope(s, user, body.project)
    local_snapshot_settings.require(s, body.project)
    if body.binding is None:
        name = (body.name or "").strip()
        if body.version is not None or not name or name in (".", "..") or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', name):
            raise HTTPException(400, {"error_code": "BAD_LOCAL_NAME", "error_msg": "请选择本地文件夹，无需填写路径。"})
    elif body.name is not None or not body.version:
        raise stale()
    request_key = "local-web:" + workbench.fingerprint(owner, body.idempotency_key)
    digest = workbench.fingerprint(body.model_dump())

    def replay():
        old = s.db.one("""SELECT l.*,t.status,t.project FROM local_project_turns l
                          JOIN tasks t ON t.id=l.tid WHERE l.request_key=? AND l.scope=?""", request_key, owner)
        if old and old["digest"] != digest:
            raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN"})
        return old

    if body.binding:
        # A concurrent retry may already have advanced the head and consumed this draft.
        # Read all three together, then release the transaction before storage I/O.
        with s.db.conn.transaction():
            if owner != scope(s, user, body.project):
                raise missing()
            if old := replay():
                return summary(old), False
            observed = turn(s, owner, body.binding)
            previous = resume_from(s, observed)
            if not previous or previous["version"] != body.version:
                raise stale()
            name = previous["name"]
            s.claim_draft([body.attachment_id], user, snapshot=True)
            draft = s.db.one("SELECT * FROM attachments WHERE id=?", body.attachment_id)
        check_next(s, previous, draft)

    with s.db.conn.transaction():
        if owner != scope(s, user, body.project):
            raise missing()
        if old := replay():
            return summary(old), False
        binding = body.binding or uuid.uuid4().hex
        if body.binding:
            head = turn(s, owner, binding)
            base = resume_from(s, head)
            if (head["version"] != observed["version"] or not base
                    or base["version"] != body.version or base["status"] != "succeeded"):
                raise stale()
        task = s.TaskIn(prompt=body.prompt, project=body.project, local_snapshot=True,
                        attachments=[body.attachment_id], idempotency_key=request_key)
        task = s.with_project(user, s.as_client(user, task))
        created, fresh = s.create_task(task, user)
        if not fresh:
            raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN"})
        version = uuid.uuid4().hex
        s.db.run("""INSERT INTO local_project_turns(tid,scope,binding,name,version,parent,request_key,digest)
                    VALUES(?,?,?,?,?,?,?,?)""", created["id"], owner, binding, name, version, body.version, request_key, digest)
        return summary(turn(s, owner, binding)), True
