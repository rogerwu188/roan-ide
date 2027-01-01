"""Project access requests. Decisions, project settings and inbox notices commit together."""
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field

from server import console_batch, project_board, project_roles, project_repositories

SCHEMA = """
CREATE TABLE IF NOT EXISTS project_requests(
  id INTEGER PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL DEFAULT '',
  applicant TEXT NOT NULL, applicant_name TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', decided_at TEXT, decision_reason TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS project_requests_open ON project_requests(project,kind,subject)
  WHERE status='pending';
CREATE INDEX IF NOT EXISTS project_requests_history ON project_requests(project,kind,id);
"""

s = None  # server.app, set by mount()


class TrustRequest(BaseModel):
    reason: str = Field(max_length=500)


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str = Field("", max_length=500)


def applicant(user):
    email = project_roles.caller_email(user)
    return s.member_instance(email) if email else None


def can_request(p, user):
    email = project_roles.caller_email(user)
    return bool(email and (email == p["creator_email"] or project_roles.is_lead(user, p["name"])))


def summary(row, user):
    if not row:
        return None
    out = {k: row[k] for k in ("id", "status", "created_at", "decided_at")}
    if s._admin_role(user) or applicant(user) == row["applicant"]:
        out.update(reason=row["reason"], decision_reason=row["decision_reason"])
    return out


def access(p, user):
    if s.trial_caller(user):
        return dict(trusted=False, access_mode="sandbox", trust_pending=False,
                    trust_request=None, can_request_trust=False)
    batch = console_batch.current()
    last = batch.row("project_trust", p["name"]) if batch else s.db.one(
        """SELECT * FROM project_requests WHERE project=? AND kind='trust' ORDER BY id DESC LIMIT 1""", p["name"])
    pending = bool(last and last["status"] == "pending")
    return {"trusted": bool(p["trusted"]), "access_mode": "full" if p["trusted"] else "sandbox",
            "trust_pending": pending, "trust_request": summary(last, user),
            "can_request_trust": not p["trusted"] and not pending and can_request(p, user)}


def submit(name, user, reason, kind="trust", subject=""):
    member = project_roles.member_ref(s, project_roles.caller_email(user))
    if not member or not member["member_id"]:
        raise HTTPException(403, {"error_code": "MEMBER_REQUIRED", "error_msg": "请用本人账号提交申请"})
    return s.db.run("""INSERT INTO project_requests(project,kind,subject,applicant,applicant_name,reason,created_at)
                       VALUES(?,?,?,?,?,?,?)""", name, kind, subject, member["member_id"],
                    project_board.scrub(member["name"]), project_board.scrub(reason), s.now()).lastrowid


def request_trust(user, project, reason=None):
    name = s.project_key(project)
    s.project_allowed(user, name)
    with s.db.conn.transaction():
        p = s.project_open(name)
        if reason is not None:
            if not can_request(p, user):
                raise HTTPException(403, {"error_code": "PROJECT_LEAD_REQUIRED",
                                          "error_msg": "请由项目负责人或创建人申请整机权限"})
            if not reason.strip() or len(reason) > 500:
                raise HTTPException(400, {"error_code": "BAD_REASON", "error_msg": "请填写申请理由，最多 500 字"})
            if not p["trusted"] and not pending_for(name):
                submit(name, user, reason.strip())
        return s.project_identity(p) | access(p, user)


def pending_for(name):
    return s.db.one("SELECT * FROM project_requests WHERE project=? AND kind='trust' AND status='pending'", name)


def notify(row, message):
    # A session key names its own inbox. Never match by a mutable display name.
    target = s.db.one("""SELECT k.name target FROM client_keys k
        JOIN members m ON m.instance_id=k.owner_member_id AND m.project=?
        LEFT JOIN inbox_staff i ON i.project=k.project AND i.target=k.name
        WHERE k.kind='session' AND k.revoked_at IS NULL AND k.owner_member_id=? AND k.project=?
          AND i.disabled_at IS NULL ORDER BY k.last_used_at DESC, k.created_at DESC LIMIT 1""",
                      s.project(), row["applicant"], row["project"])
    if not target:
        target = s.db.one("""SELECT i.target FROM inbox_staff i JOIN members m ON i.owner=m.email
                             WHERE m.project=? AND m.instance_id=? AND i.project=? AND i.disabled_at IS NULL
                             ORDER BY i.created_at DESC LIMIT 1""", s.project(), row["applicant"], row["project"])
    if target:
        s.create_task(s.TaskIn(kind="inbox", project=row["project"], target=target["target"],
                              created_by="project-approvals", title="项目审批结果", prompt=message))


def resolve(row, approved, reason=""):
    name = row["project"]
    reason = project_board.scrub(reason.strip()) if not approved else ""
    status = "approved" if approved else "rejected"
    s.db.run("UPDATE project_requests SET status=?,decided_at=?,decision_reason=? WHERE id=?",
             status, s.now(), reason or None, row["id"])
    title = "整机权限"
    if row["kind"] == "repo":
        details = s.db.one("SELECT * FROM repo_request_details WHERE request_id=?", row["id"])
        title = "关联仓库 " + details["repo"] + (" 并设为默认仓库" if details["set_default"] else "")
        if approved:
            project_repositories.approve(s, row, details)
    elif approved and row["kind"] == "trust":
        s.db.run("UPDATE projects SET trusted=1 WHERE name=?", name)
    result = "已同意" if approved else "已拒绝"
    notify(row, f"「{s.project_label(name)}」{title}申请{result}。" + reason)
    return {"id": row["id"], "status": status}


def mount(scheduler):
    global s
    s = scheduler

    @s.app.post("/v1/projects/{name}/trust-requests")
    def apply(name: str, body: TrustRequest, user: dict = Depends(s.api_auth)):
        return request_trust(user, name, body.reason)

    @s.app.get("/v1/project-requests", dependencies=[Depends(s.admin_auth)])
    def pending():
        rows = s.db.all("""SELECT r.id,r.project,r.kind,r.applicant_name,r.reason,r.created_at,
                                  d.repo,d.set_default,d.route
                           FROM project_requests r JOIN projects p ON p.name=r.project
                           LEFT JOIN repo_request_details d ON d.request_id=r.id
                           WHERE r.status='pending' AND p.archived_at IS NULL ORDER BY r.id""")
        return {"count": len(rows), "requests": [r | {"display_name": s.project_label(r["project"])} for r in rows]}

    @s.app.post("/v1/project-requests/{request_id}/decision", dependencies=[Depends(s.admin_auth)])
    def decide(request_id: int, body: Decision):
        with s.db.conn.transaction():
            row = s.db.one("SELECT * FROM project_requests WHERE id=? AND status='pending'", request_id)
            if not row:
                raise HTTPException(409, {"error_code": "REQUEST_CLOSED", "error_msg": "申请不存在或已处理"})
            s.project_open(row["project"])
            return resolve(row, body.decision == "approve", body.reason)
