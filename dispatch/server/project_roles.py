"""roles in two layers.

System role (members.role, one per person): 管理员 (admin) runs the whole scheduler (members, 终端池, settings and
every project); everyone else is a 成员. The old global value "owner" (项目负责人) is still stored and read by the
old pages and APIs, but no right comes from it any more.

Project role (one per person and project): the project's 负责人 (project_leads, one per project) or a 成员
(member_projects). Whoever creates a project leads it from that moment; the lead may hand it to another member
of the project, and an administrator may hand it to anyone in the project. A lead may change the project's
settings, share it with other members or take them off it, and handle its 待合并. People are shown by name and
member id (members.instance_id). An email is output in one place only: op_lead's candidates who share a name, to
someone who may change the lead.
"""
import json
import re
from collections import Counter
from typing import Optional

from fastapi import Depends, HTTPException
from pydantic import BaseModel

from server import console_batch

SCHEMA = """
CREATE TABLE IF NOT EXISTS project_leads(
  project TEXT PRIMARY KEY, email TEXT NOT NULL, set_by TEXT NULL, set_at TEXT NULL);
CREATE INDEX IF NOT EXISTS project_leads_email ON project_leads(email);
"""
MIGRATED = "role2:project_leads"   # meta key: the one-time migration ran (value: its report, JSON)

s = None   # server.app, set by mount()


# ---- plain lookups (work on any DB object with one/all/run) ------------------------------------------------

def lead_email(db, project: str) -> Optional[str]:
    batch = console_batch.current()
    row = batch.row("project_leads", project) if batch else db.one("SELECT email FROM project_leads WHERE project=?", project)
    return row["email"] if row else None


def lead_connector(project: str) -> Optional[dict]:
    """The explicit primary connector, otherwise the lead's single project session key.

    Neither a person's display name, a free-form staff description nor the deputy is an address.
    A stale primary binding needs repair, never silently switch it to someone else.
    """
    primary = s.db.one("""SELECT k.* FROM connector_roles r LEFT JOIN client_keys k ON k.id=r.client_id
                          WHERE r.project=? AND r.role=?""", project, s.CONNECTOR_ROLES[0])
    if primary:
        key = primary
    else:
        keys = s.db.all("""SELECT * FROM client_keys WHERE project=? AND owner_email=? AND kind='session'
                           AND revoked_at IS NULL""", project, lead_email(s.db, project))
        if len(keys) != 1:
            return None
        key = keys[0]
    target = key["name"]
    if (not target or not re.fullmatch(s.TARGET_RE, target) or project not in s.effective_client_projects(key)
            or (s.inbox_profile(project, target) or {}).get("disabled_at") or s.inbox_retired(project, target)):
        return None
    return {"id": key["id"], "name": target}


def lead_inbox(project: str) -> Optional[str]:
    connector = lead_connector(project)
    return connector and connector["name"]


def lead_projects(db, email: Optional[str]) -> list:
    if not email:
        return []
    return [r["project"] for r in db.all("""SELECT l.project FROM project_leads l JOIN projects p ON p.name=l.project
                                            WHERE p.archived_at IS NULL AND l.email=? ORDER BY l.project""", email)]


# Member h still has the project that l (a project_leads row) says they lead.
HAS_PROJECT = """(h.role='admin' OR EXISTS (SELECT 1 FROM member_projects p
                 WHERE p.project=h.project AND p.email=h.email AND p.pname=l.project))"""


def current_leads(project: Optional[str] = None) -> dict:
    """project -> its lead's member row, only while that person is still a member of this site with access to the
    project. project_leads keeps the email of somebody who was removed, so a row there alone says nothing."""
    return {r.pop("led"): r for r in s.db.all(
        f"""SELECT l.project led,h.email,h.name,h.role,h.instance_id FROM project_leads l
            JOIN members h ON h.project=? AND h.email=l.email
            WHERE l.project=COALESCE(?,l.project) AND {HAS_PROJECT}""", s.project(), project)}


def merge_recipients(project: str) -> tuple:
    """Who hears about the project's merges: (members, vacant). Its lead alone, or, where it has none (any more),
    every administrator of this site. Being told gives nobody a right they did not have."""
    if lead := current_leads(project).get(project):
        return [lead], False
    return s.db.all("""SELECT email,name,role,instance_id FROM members WHERE project=? AND role='admin'
                       ORDER BY rowid""", s.project()), True


def set_lead(db, project: str, email: str, by: Optional[str], at: str) -> None:
    db.run("""INSERT INTO project_leads(project,email,set_by,set_at) VALUES(?,?,?,?)
              ON CONFLICT(project) DO UPDATE SET email=excluded.email, set_by=excluded.set_by, set_at=excluded.set_at""",
           project, email, by, at)


def migrate(db, site: str) -> Optional[dict]:
    """Once (a meta mark; running it again changes nothing). For every project that has no lead yet:
    1. its recorded creator, while still a member; else 2. the earliest member whose stored global role is
    owner and whose project list has it (the others are kept in the report); else 3. no lead (an admin names one)."""
    if db.one("SELECT 1 FROM meta WHERE key=?", MIGRATED):
        return None
    report = {}
    for p in db.all("SELECT name, creator_email FROM projects ORDER BY name"):
        name = p["name"]
        if db.one("SELECT 1 FROM project_leads WHERE project=?", name):
            continue
        creator = p["creator_email"]
        if creator and db.one("SELECT 1 FROM members WHERE project=? AND email=?", site, creator):
            set_lead(db, name, creator, "migration", "migration")
            report[name] = {"lead": creator, "from": "creator", "others": []}
            continue
        owners = [r["email"] for r in db.all(
            """SELECT m.email FROM members m JOIN member_projects mp ON mp.project=m.project AND mp.email=m.email
               WHERE m.project=? AND m.role='owner' AND mp.pname=? ORDER BY m.created_at IS NULL, m.created_at, m.email""",
            site, name)]
        if owners:
            set_lead(db, name, owners[0], "migration", "migration")
            report[name] = {"lead": owners[0], "from": "owner", "others": owners[1:]}
        else:
            report[name] = {"lead": None, "from": None, "others": []}
    db.run("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", MIGRATED, json.dumps(report, ensure_ascii=False))
    return report


def migration_report(scheduler) -> dict:
    """The one-time migration's outcome by display name (never an email)."""
    row = scheduler.db.one("SELECT value FROM meta WHERE key=?", MIGRATED)
    data = json.loads(row["value"]) if row and row["value"] else {}

    def name(email):
        return (member_ref(scheduler, email) or {}).get("name")
    return {p: {"lead": name(v["lead"]), "from": v["from"], "others": [name(e) for e in v["others"]]}
            for p, v in data.items()}


# ---- who --------------------------------------------------------------------------------------------------

def caller_email(user: Optional[dict]) -> Optional[str]:
    user = user or {}
    return user.get("email") or user.get("agent_owner") or user.get("key_owner")


def is_admin(scheduler, user: Optional[dict]) -> bool:
    """System role 管理员: the admin key, an admin session, or a key issued to an admin."""
    user = user or {}
    if user.get("role") == "admin":
        return True
    email = caller_email(user)
    m = email and scheduler.db.one("SELECT role FROM members WHERE project=? AND email=?", scheduler.project(), email)
    return bool(m and m["role"] == "admin")


def member_ref(scheduler, email: Optional[str]) -> Optional[dict]:
    if not email:
        return None
    m = scheduler.db.one("SELECT name, instance_id FROM members WHERE project=? AND email=?", scheduler.project(), email)
    if not m:
        return {"member_id": None, "name": "（已不是成员）"}
    return {"member_id": m["instance_id"], "name": m["name"] or email.split("@")[0]}


def caller_lead_projects(scheduler, user: Optional[dict]) -> list:
    return lead_projects(scheduler.db, caller_email(user))


def is_lead(user: Optional[dict], project: str) -> bool:
    email = caller_email(user)
    return bool(email) and email == lead_email(s.db, project)


def require_manager(user: Optional[dict], project: str) -> str:
    """The project's lead or an administrator; anyone else: 403 PROJECT_LEAD_REQUIRED."""
    name = s.project_key(project) or ""
    if is_admin(s, user):
        s.project_get(name)
        return name
    s.project_allowed(user, name)
    s.project_get(name)
    if not is_lead(user, name):
        raise HTTPException(403, {"error_code": "PROJECT_LEAD_REQUIRED", "error_msg": "只有该项目负责人或管理员可以操作"})
    return name


def project_member(email: str, project: str) -> bool:
    return bool(s.db.one("SELECT 1 FROM member_projects WHERE project=? AND email=? AND pname=?",
                         s.project(), email, project))


# ---- operations -------------------------------------------------------------------------------------------

def visible_team(user, project):
    """Previously assigned site members stay private to trials until explicitly shared."""
    if not (mid := s.trial_caller(user)):
        return None
    rows = s.db.all("""SELECT member_id FROM team_shares WHERE pname=?
                     UNION SELECT instance_id FROM members WHERE project=? AND email=?""",
                    project, s.project(), lead_email(s.db, project))
    return {mid, *(r["member_id"] for r in rows)}


def op_members(user: Optional[dict], project: str) -> dict:
    name = s.project_key(project) or ""
    if not is_admin(s, user):
        s.project_allowed(user, name)
    s.project_get(name)
    lead = lead_email(s.db, name)
    rows = s.db.all("""SELECT m.email, m.name, m.instance_id FROM member_projects mp JOIN members m
                       ON m.project=mp.project AND m.email=mp.email WHERE mp.project=? AND mp.pname=?
                       ORDER BY m.email!=?, m.name, m.created_at""", s.project(), name, lead or "")
    members = [{"member_id": r["instance_id"], "name": r["name"] or r["email"].split("@")[0],
                "role": "owner" if r["email"] == lead else "member"} for r in rows]
    if lead and not any(m["role"] == "owner" for m in members):   # an admin may lead without a share row
        members.insert(0, (member_ref(s, lead) or {}) | {"role": "owner"})
    if visible := visible_team(user, name):
        members = [m for m in members if m["member_id"] in visible]
    return {"project": name, "lead": member_ref(s, lead), "lead_missing": lead is None, "members": members,
            "can_manage": is_admin(s, user) or is_lead(user, name)}


def target_member(member_id: Optional[str] = None, email: Optional[str] = None) -> dict:
    m = None
    if member_id:
        m = s.db.one("SELECT email, role, instance_id FROM members WHERE project=? AND instance_id=?", s.project(), member_id)
    elif email:
        m = s.db.one("SELECT email, role, instance_id FROM members WHERE project=? AND email=?",
                     s.project(), s.norm_email(email))
    if not m:
        raise HTTPException(404, {"error_code": "UNKNOWN_MEMBER", "error_msg": "成员不存在。"})
    return m


def op_share(user: Optional[dict], project: str, member_id: Optional[str], email: Optional[str]) -> dict:
    with s.db.conn.transaction():
        name = require_manager(user, project)
        m = target_member(member_id, email)
        s.team.share(s, m["email"], [name], caller_email(user) or (user or {}).get("name"))
        return op_members(user, name)


def op_unshare(user: Optional[dict], project: str, member_id: str) -> dict:
    with s.db.conn.transaction():
        name = require_manager(user, project)
        m = target_member(member_id)
        if not project_member(m["email"], name) or (visible := visible_team(user, name)) and member_id not in visible:
            raise HTTPException(404, {"error_code": "UNKNOWN_MEMBER", "error_msg": "成员不存在。"})
        if m["email"] == lead_email(s.db, name):
            raise HTTPException(409, {"error_code": "LEAD_CANNOT_LEAVE", "error_msg": "请先转让项目负责人权限，再移除该成员。"})
        s.db.run("DELETE FROM member_projects WHERE project=? AND email=? AND pname=?", s.project(), m["email"], name)
        s.db.conn.after_commit(s.db.pages.clear)
        return op_members(user, name)


def op_lead(user: Optional[dict], project: str) -> dict:
    name = s.project_key(project) or ""
    admin = is_admin(s, user)
    if not admin:
        s.project_allowed(user, name)
    s.project_get(name)
    lead_here = is_lead(user, name)
    lead = lead_email(s.db, name)
    out = {"project": name, "lead": member_ref(s, lead), "lead_missing": lead is None,
           "my_role": "owner" if lead_here else "member", "can_edit": admin or lead_here,
           "can_resolve": admin or lead_here, "can_reopen": admin,
           "pending": s.db.one("SELECT count(*) n FROM merge_requests WHERE project=? AND state='pending'", name)["n"]}
    if out["can_edit"]:
        rows = s.db.all("""SELECT m.name, m.email, m.instance_id FROM members m
                           WHERE m.project=? AND (m.email=? OR EXISTS(SELECT 1 FROM member_projects mp
                           WHERE mp.project=m.project AND mp.email=m.email AND mp.pname=?)
                           OR (? AND m.role='admin')) ORDER BY m.name, m.created_at""",
                        s.project(), lead or "", name, 1 if admin else 0)
        if visible := visible_team(user, name):
            rows = [r for r in rows if r["instance_id"] in visible]
        people = [(r, (r["name"] or r["email"].split("@")[0]).strip()) for r in rows if r["instance_id"]]
        seen = Counter(shown.casefold() for _, shown in people)
        # the email only tells apart candidates who share a name
        out["candidates"] = [{"member_id": r["instance_id"], "name": shown}
                             | ({"email": r["email"]} if seen[shown.casefold()] > 1 else {}) for r, shown in people]
    return out


def op_set_lead(user: Optional[dict], project: str, member_id: str) -> dict:
    """An administrator, or the current lead handing the role on. The new lead must be in the project
    (an administrator may also name another administrator)."""
    with s.db.conn.transaction():
        name = require_manager(user, project)
        admin = is_admin(s, user)
        m = target_member(member_id)
        if not admin and (not project_member(m["email"], name) or
                          (visible := visible_team(user, name)) and member_id not in visible):
            raise HTTPException(404, {"error_code": "UNKNOWN_MEMBER", "error_msg": "成员不存在。"})
        if not (project_member(m["email"], name) or (admin and m["role"] == "admin")):
            raise HTTPException(400, {"error_code": "LEAD_NOT_MEMBER", "error_msg": "负责人须是该项目的成员"})
        previous = lead_email(s.db, name)
        if previous and previous != m["email"] and project_member(previous, name):
            # A trial taking over a project must still see the outgoing lead.
            s.db.run("""INSERT OR IGNORE INTO team_shares SELECT instance_id,? FROM members
                        WHERE project=? AND email=?""", name, s.project(), previous)
        set_lead(s.db, name, m["email"], (user or {}).get("name"), s.now())
        s.merge_queue.refresh_assignment(name)
        s.db.conn.after_commit(s.db.pages.clear)
        return op_lead(user, name)


# ---- HTTP -------------------------------------------------------------------------------------------------

class LeadIn(BaseModel):
    member_id: str


class ShareIn(BaseModel):
    member_id: Optional[str] = None
    email: Optional[str] = None   # input only (whom to share with); never returned


def mount(scheduler) -> None:
    global s
    s = scheduler
    app, auth = s.app, s.api_auth

    @app.get("/v1/projects/{name}/lead")
    def http_lead(name: str, user: dict = Depends(auth)):
        return op_lead(user, name)

    @app.put("/v1/projects/{name}/lead")
    def http_set_lead(name: str, body: LeadIn, user: dict = Depends(auth)):
        return op_set_lead(user, name, body.member_id)

    @app.get("/v1/projects/{name}/members")
    def http_members(name: str, user: dict = Depends(auth)):
        return op_members(user, name)

    @app.post("/v1/projects/{name}/members")
    def http_share(name: str, body: ShareIn, user: dict = Depends(auth)):
        return op_share(user, name, body.member_id, body.email)

    @app.delete("/v1/projects/{name}/members/{member_id}")
    def http_unshare(name: str, member_id: str, user: dict = Depends(auth)):
        return op_unshare(user, name, member_id)

    @app.get("/v1/role-migration", dependencies=[Depends(s.admin_auth)])
    def http_migration():
        return {"projects": migration_report(s)}
