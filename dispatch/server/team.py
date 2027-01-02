"""Project invitations. Mail is a notification, never a bearer credential."""
import json
import secrets

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from server import auto_open, mailer, project_roles

SCHEMA = """
CREATE TABLE IF NOT EXISTS team_invites(
    id TEXT PRIMARY KEY, site TEXT NOT NULL, sender TEXT NOT NULL, email TEXT NOT NULL,
    projects TEXT NOT NULL, created TEXT NOT NULL, expires TEXT NOT NULL, status TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS team_sender ON team_invites(site,sender,created);
CREATE INDEX IF NOT EXISTS team_address ON team_invites(site,email,created);
CREATE TABLE IF NOT EXISTS team_shares(
    member_id TEXT NOT NULL, pname TEXT NOT NULL, PRIMARY KEY(member_id,pname));
CREATE TRIGGER IF NOT EXISTS team_unshare AFTER DELETE ON member_projects BEGIN
    DELETE FROM team_shares WHERE pname=OLD.pname AND member_id IN
        (SELECT instance_id FROM members WHERE project=OLD.project AND email=OLD.email);
END;
CREATE TRIGGER IF NOT EXISTS team_removed AFTER DELETE ON members BEGIN
    DELETE FROM team_shares WHERE member_id=OLD.instance_id;
    UPDATE team_invites SET status='withdrawn' WHERE site=OLD.project
        AND (sender=OLD.instance_id OR email=OLD.email);
END;
"""


def denied():
    raise HTTPException(403, {"error_code": "PROJECT_LEAD_REQUIRED"})


def led(s, email):
    return set(project_roles.lead_projects(s.db, email)).intersection(s.member_projects(email))


def signup(s, *, check=False):
    c = s.trial_campaign()
    settings = auto_open.local(s.db)
    if not (settings and c and c["enabled"] and c["expires_at"] > s.now()
            and s.db.quota_enabled and s.member_quota.settings(s.db)["enabled"]
            and s.op_pool_summary({})["public_total"]):
        if check:
            raise HTTPException(403, {"error_code": "TEAM_EXISTING_ONLY",
                                      "error_msg": "仅可添加本站成员。新用户由管理员邀请。"})
        return False
    if check and (not s.trial_open(c) or not auto_open.remaining(s.db, settings)):
        raise HTTPException(409, {"error_code": "TRIAL_FULL", "error_msg": "试用名额已满"})
    return True


def candidates(s, email):
    rows = s.db.all("""SELECT i.*,m.email inviter FROM team_invites i JOIN members m
        ON m.instance_id=i.sender AND m.project=i.site WHERE i.site=? AND i.email=?
        AND i.expires>? AND i.status='pending'""", s.project(), email, s.now())
    return [(r, names) for r in rows if (names := led(s, r["inviter"]).intersection(json.loads(r["projects"])))]


def share(s, email, names, by):
    mid = s.member_instance(email)
    for name in names:
        s.db.run("""INSERT OR IGNORE INTO member_projects(project,email,pname,created_at,created_by)
                    VALUES(?,?,?,?,?)""", s.project(), email, name, s.now(), by)
        s.db.run("INSERT OR IGNORE INTO team_shares VALUES(?,?)", mid, name)
    s.db.conn.after_commit(s.db.pages.clear)


def accept(s, email, request, jobs):
    # Called only after the regular OTP verifier, under its writer lock. Recheck
    # sender instance, project leadership, site policy and both seat limits here.
    invitations = candidates(s, email)
    if not invitations:
        return None
    signup(s, check=True)
    result = s.trial_register(dict(s.trial_campaign(), inviter_id=None), email, request, jobs)
    if not s.member_instance(email):
        denied()
    for row, names in invitations:
        share(s, email, names, row["inviter"])
        s.db.run("UPDATE team_invites SET status='accepted' WHERE id=?", row["id"])
    return result


def overview(s, user):
    email = user["email"]
    mid = s.member_instance(email)
    names = set(s.allowed_projects(user) or [])
    projects = {}
    people = {mid: dict(email=email, name=user.get("name") or email.split("@")[0], projects=[])}
    for name in sorted(names):
        if s.project_get(name)["archived_at"]:
            continue
        lead = project_roles.lead_email(s.db, name)
        projects[name] = dict(label=s.project_label(name), manage=lead == email)
        visible = project_roles.visible_team(user, name)
        for row in s.db.all("""SELECT m.instance_id,m.email,m.name FROM members m
                JOIN member_projects p ON p.project=m.project AND p.email=m.email
                WHERE m.project=? AND p.pname=? ORDER BY m.name,m.email""", s.project(), name):
            if visible and row["instance_id"] not in visible:
                continue
            person = people.setdefault(row["instance_id"], dict(email=row["email"],
                name=row["name"] or row["email"].split("@")[0], projects=[]))
            person["projects"].append(dict(project=name, lead=row["email"] == lead))
    invites = []
    for row in s.db.all("""SELECT id,email,projects,expires,status FROM team_invites
            WHERE site=? AND sender=? AND status IN ('pending','failed','sending') ORDER BY created DESC""",
                        s.project(), mid):
        row["projects"] = [p for p in json.loads(row["projects"]) if projects.get(p, {}).get("manage")]
        if row["projects"]:
            if row["expires"] <= s.now():
                row["status"] = "expired"
            invites.append(row)
    return dict(members=[dict(p, member_id=k) for k, p in people.items()], projects=projects,
                invitations=invites, signup=signup(s))


class Invite(BaseModel):
    email: str
    projects: list[str] = Field(min_length=1)
    retry: str | None = None


async def send(s, body, request, user):
    email = s.norm_email(body.email)
    names = sorted(set(body.projects))
    db = s.db
    with s.trial_access(request, user):
        mid = s.member_instance(user["email"])
        if email == user["email"] or not set(names) <= led(s, user["email"]):
            denied()
        if body.retry and not db.run("""UPDATE team_invites SET status='withdrawn' WHERE id=? AND site=?
                AND sender=? AND email=? AND projects=? AND status IN ('pending','failed','sending')""",
                body.retry, s.project(), mid, email, json.dumps(names)).rowcount:
            denied()
        known = s.member_instance(email)
        if not known:
            signup(s, check=True)
            if (auto_open.address(email) in auto_open.existing(db, s.project()) or
                    db.one("""SELECT 1 FROM trial_registrations WHERE campaign_id=? AND address=?
                              AND review IN ('waiting','rejected')""", s.trial_campaign()["id"], auto_open.address(email))
                    or db.one("SELECT 1 FROM invitations WHERE project=? AND email=? AND expires_at>?",
                              s.project(), email, s.now())):
                denied()
        day = s.now()[:10]
        if (db.one("SELECT count(*) n FROM team_invites WHERE site=? AND sender=? AND created>=?",
                   s.project(), mid, day)["n"] >= 20 or
                db.one("SELECT count(*) n FROM team_invites WHERE site=? AND email=? AND created>=?",
                       s.project(), email, day)["n"] >= 3):
            raise HTTPException(429, {"error_code": "INVITE_LIMIT", "error_msg": "今日邀请次数已用完。"})
        if known:
            share(s, email, names, user["email"])
        key = secrets.token_urlsafe(18)
        db.run("INSERT INTO team_invites VALUES(?,?,?,?,?,?,?,?)", key, s.project(), mid, email, json.dumps(names),
               s.now(), s.now(s.INVITE_TTL), "sending")
        parts = mailer.team_mail("https://" + s.trial_host() + "/admin", user["name"], user["email"],
                                 [s.project_label(p) for p in names], bool(known),
                                 s.invitation_language(email, request, user))
    status = "failed"
    if mailer.configured():
        job = s.mail_later(email, "team", parts)
        if job is None or await job:
            status = "accepted" if known else "pending"
    db.run("UPDATE team_invites SET status=? WHERE id=? AND status='sending'", status, key)
    return dict(id=key, status=status)


def mount(s):
    @s.app.get("/v1/me/team")
    def team_view(user: dict = Depends(s.web_member)):
        return overview(s, user)

    @s.app.post("/v1/me/team/invitations", status_code=201)
    async def invite(body: Invite, request: Request, user: dict = Depends(s.web_member)):
        return await send(s, body, request, user)

    @s.app.delete("/v1/me/team/invitations/{key}")
    def withdraw(key: str, user: dict = Depends(s.web_member)):
        if not s.db.run("""UPDATE team_invites SET status='withdrawn' WHERE id=? AND site=? AND sender=?
                          AND status IN ('pending','failed','sending')""",
                        key, s.project(), s.member_instance(user["email"])).rowcount:
            denied()
        return {"ok": True}
