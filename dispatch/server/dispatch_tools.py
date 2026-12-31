"""One MCP-only capability per running lease. No reusable worker or user credential."""
import json
import secrets
import re

from fastapi import HTTPException

from common import push_policy
from common.dispatch_tools import CONTROLLER, FEATURE, PREFIX, TOKEN, TOOLS

SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_grants(
 task_id TEXT PRIMARY KEY, lease INTEGER NOT NULL, worker TEXT NOT NULL, project TEXT NOT NULL,
 digest TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS dispatch_worker ON dispatch_grants(worker);
CREATE INDEX IF NOT EXISTS dispatched_by ON tasks(dispatch_parent) WHERE dispatch_parent IS NOT NULL;
CREATE INDEX IF NOT EXISTS dispatch_sessions ON tasks(project,psession) WHERE allow_dispatch_tools=1;
CREATE TABLE IF NOT EXISTS dispatch_calls(
 seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, task_id TEXT NOT NULL, tool TEXT NOT NULL, result TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS dispatch_history ON dispatch_calls(task_id,seq);
CREATE TRIGGER IF NOT EXISTS dispatch_end AFTER UPDATE OF status,worker_id,leased_at,attempt,project,lease_expires_at ON tasks
 WHEN OLD.allow_dispatch_tools AND (NEW.status NOT IN ('leased','running') OR NEW.worker_id IS NOT OLD.worker_id
 OR NEW.leased_at IS NOT OLD.leased_at OR NEW.attempt IS NOT OLD.attempt OR NEW.project IS NOT OLD.project
 OR NEW.lease_expires_at IS NULL OR OLD.lease_expires_at <= NEW.last_lease_renew_at
 OR OLD.lease_expires_at <= NEW.last_output_at OR julianday(OLD.lease_expires_at) <= julianday('now'))
 BEGIN DELETE FROM dispatch_grants WHERE task_id=OLD.id; END;
CREATE TRIGGER IF NOT EXISTS dispatch_disconnect AFTER UPDATE OF status,last_heartbeat_at ON workers
 WHEN NEW.status='offline' OR NEW.last_heartbeat_at IS NULL
 OR (julianday(NEW.last_heartbeat_at)-julianday(OLD.last_heartbeat_at))*86400 > {offline}
 BEGIN DELETE FROM dispatch_grants WHERE worker=OLD.id; END;
CREATE TRIGGER IF NOT EXISTS dispatch_removed AFTER DELETE ON workers
 BEGIN DELETE FROM dispatch_grants WHERE worker=OLD.id; END;
"""


def reject(code="DISPATCH_FORBIDDEN", message="仅管理员或项目负责人可以启用调度工具。", status=403):
    raise HTTPException(status, {"error_code": code, "error_msg": message})


def require(s, user, project):
    """Only interactive members and their personal agent (including ROAN IDE)."""
    user = user or {}
    if user.get("dispatch_parent") or user.get("assistant"):
        reject()
    if user.get("via") == "session":
        email = user.get("email")
    elif user.get("via") == "client" and user.get("agent_owner"):
        email = user["agent_owner"]
        if not s.db.one("""SELECT 1 FROM client_keys WHERE id=? AND owner_email=? AND owner_member_id=?
                           AND client_type='agent' AND kind='submitter' AND revoked_at IS NULL""",
                        user.get("client_id"), email, s.member_instance(email)):
            reject()
    else:
        reject()
    member = s.db.one("SELECT role FROM members WHERE project=? AND email=?", s.project(), email)
    if not member or (member["role"] != "admin" and not (
            project in s.member_projects(email) and s.project_roles.lead_email(s.db, project) == email)):
        reject()
    s.project_allowed(user, project)


def check_turn(s, user, task):
    if (user or {}).get("dispatch_parent"):
        verify(s, user)
        s.project_allowed(user, s.task_project(task))
    if task.get("allow_dispatch_tools"):
        require(s, user, s.task_project(task))


def setting(s, body, user, parent):
    origin = parent
    if not origin and body.session_key:
        origin = s.db.one("SELECT allow_dispatch_tools FROM tasks WHERE session_key=? ORDER BY rowid LIMIT 1",
                          body.session_key)
    enabled = bool(origin.get("allow_dispatch_tools")) if origin else body.allow_dispatch_tools
    if enabled or body.allow_dispatch_tools:
        require(s, user, body.project or s.DEFAULT_PROJECT)
        if not enabled:
            reject("DISPATCH_SESSION", "当前会话未启用调度工具，请新建会话。", 409)
        if (body.kind or "run") != "run" or body.adapter == "gemini":
            reject("DISPATCH_EXECUTOR", "调度工具仅支持 Codex 和 Claude 执行的任务。", 400)
    return enabled


def principal(s, t):
    if not t.get("allow_dispatch_tools") or t.get("dispatch_parent") or not s.continuation.authorized(s, t):
        reject()
    project, email = s.task_project(t), t["submitter_email"]
    user = dict(via="session", email=email, name=t["submitter"], role="member",
                project=project, projects=[project], connector_projects=[project])
    if t["client_key_id"]:
        user.update(via="client", agent_owner=email, client_id=t["client_key_id"], kind="submitter")
    require(s, user, project)
    return user


def active(s, tid, lease, digest=None):
    row = s.db.one("""SELECT t.id, t.worker_id, t.project, t.submitter, t.submitter_email,
        t.submitter_member_id, t.client_key_id, t.dispatch_parent, t.allow_dispatch_tools,
        t.controller_job, g.digest, w.status worker_status, w.last_heartbeat_at beat
        FROM dispatch_grants g JOIN tasks t ON g.task_id=t.id JOIN workers w ON g.worker=w.id
        WHERE t.id=? AND g.lease=? AND t.worker_id=g.worker AND g.project=coalesce(t.project,'default')
          AND t.status='running' AND t.lease_expires_at>? AND (t.adapter IN ('codex','claude_code') OR (t.controller_job AND t.adapter='gemini'))
          AND NOT EXISTS (SELECT 1 FROM task_finishing f WHERE f.task_id=t.id AND f.leased_at=t.leased_at
                           AND f.attempt=t.attempt)""", tid, lease, s.now())
    if (not row or row["worker_status"] == "offline" or (row["beat"] or "") < s.now(-s.WORKER_ONLINE_SECONDS)
            or s.worker_token_kind(row["worker_id"]) == "revoked"
            or (digest is not None and row["digest"] != digest)):
        reject("DISPATCH_EXPIRED", "执行租约已失效。", 401)
    user = principal(s, row)
    if row["controller_job"]:
        user["auto_controller"] = True
    return user


def issue(s, tid, body):
    with s.db.conn.transaction():
        t = s.owned_task(tid, body)
        if not t or body.attempt is None or not body.leased_at:
            reject("STALE_LEASE", "执行租约已失效。", 409)
        if body.close:
            s.db.run("DELETE FROM dispatch_grants WHERE task_id=? AND lease=?", tid, body.lease)
            return {"closed": True}
        active(s, tid, body.lease)
        token = PREFIX + secrets.token_urlsafe(32)
        s.db.run("UPDATE dispatch_grants SET digest=? WHERE task_id=? AND lease=?", s.token_hash(token), tid, body.lease)
        if t.get("controller_job"):
            # Bind the seat and issue its lease capability atomically. No general tool window.
            packet = s.controller_watch.begin(s, authenticate(s, token), t)
            return {"token": token, "controller": packet}
        return {"token": token}


def authenticate(s, token):
    if not TOKEN.fullmatch(token):
        return None
    digest = s.token_hash(token)
    grant = s.db.one("SELECT task_id,lease FROM dispatch_grants WHERE digest=?", digest)
    if grant:
        uid, lease = grant["task_id"], grant["lease"]
        return active(s, uid, lease, digest) | dict(dispatch_parent=uid, dispatch_lease=lease, dispatch_digest=digest)


def verify(s, user):
    current = active(s, user["dispatch_parent"], user["dispatch_lease"], user["dispatch_digest"])
    if current["project"] != user["project"]:
        reject()


def check_child(s, user, body, push):
    if not (user or {}).get("dispatch_parent"):
        return
    verify(s, user)
    if body.project != user["project"] or body.allow_dispatch_tools or body.create_session or push not in (None, "1"):
        reject("DISPATCH_SCOPE", "禁止跨项目、再次授权、创建员工或指定推送分支。")
    check_counts(s, user["dispatch_parent"])


def check_counts(s, parent):
    counts = s.db.one("""SELECT count(*) total, sum(status NOT IN ('succeeded','failed','cancelled')) pending
                         FROM tasks WHERE dispatch_parent=?""", parent)
    if counts["total"] >= 20:
        reject("DISPATCH_TOTAL_LIMIT", "每个任务最多提交 20 个子任务。", 429)
    if (counts["pending"] or 0) >= 10:
        reject("DISPATCH_ACTIVE_LIMIT", "未完成的子任务已达到 10 个。", 429)


def audit(s, user, name, result):
    s.db.run("INSERT INTO dispatch_calls(ts,task_id,tool,result) VALUES(?,?,?,?)",
             s.now(), user["dispatch_parent"], name, result)


def branches(p):
    if p.get("inbox_branches") is None:
        return ["project-inbox"] if p["name"] in ("multiagent", "sampleproject") else []
    return json.loads(p["inbox_branches"])


def valid_branch(value):
    return bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,199}", value)
                and all(part and not part.startswith(".") and not part.endswith((".", ".lock"))
                        for part in value.split("/"))
                and ".." not in value and not value.startswith(("refs/", "ar/"))
                and value not in {"HEAD", "main", "master", *push_policy.protected_branches("")})
