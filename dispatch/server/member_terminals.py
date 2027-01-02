"""Private, member-enrolled hosts. Legacy owner columns alone confer no rights."""
import json
from typing import Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from server import own_dispatch, own_terminal, source_policy, team

SCHEMA = """
CREATE TABLE IF NOT EXISTS member_terminals(
    host TEXT PRIMARY KEY, member_id TEXT NOT NULL, projects TEXT,
    state TEXT NOT NULL DEFAULT 'active');
CREATE INDEX IF NOT EXISTS member_terminal_owner ON member_terminals(member_id);
"""


def hosts(s):
    return source_policy.fact(s.db, "personal_hosts", None, lambda: {None: read_hosts(s)}, lambda: read_hosts(s))


def read_hosts(s):
    return {r["host"]: r for r in s.db.all("SELECT * FROM member_terminals")}


def hidden(s, user):
    if user and user.get("role") == "admin":
        return set()
    inventory = hosts(s)
    if not inventory:
        return set()
    mid = s.member_instance(s.pool_actor(user or {}))
    return {h for h, r in inventory.items() if r["member_id"] != mid}


def missing():
    raise HTTPException(404, {"error_code": "UNKNOWN_MACHINE"})


def redeem(s, ec, host, wid):
    # An admin's private installation uses the existing private allowlist.
    # It cannot overwrite another enrollment or turn a member host public.
    if ec["own_terminal"] == 3:
        if s.host_taken(host) or s.db.one("SELECT 1 FROM worker_tokens WHERE worker_id=?", wid):
            raise HTTPException(409, {"error_code": "HOST_TAKEN"})
        actor = ec["owner_email"] or s.ADMIN_KEY_ID
        if ec["owner_email"] and ec["owner_member_id"] != s.member_instance(actor):
            missing()
        s.record_pool(host, "private", [actor], actor)
        s.db.conn.after_commit(s.db.pages.clear)
        return
    if ec["own_terminal"] != 2:
        if s.db.one("SELECT 1 FROM member_terminals WHERE host=?", host):
            raise HTTPException(409, {"error_code": "HOST_TAKEN"})
        return own_terminal.redeem(s, ec, host, wid)
    db = s.db
    mid = ec["owner_member_id"]
    if not mid or mid != s.member_instance(ec["owner_email"]) or own_terminal.mode(db) != "shared":
        missing()
    if (s.host_taken(host) or db.one("SELECT 1 FROM worker_meta WHERE worker_id=?", wid)
            or db.one("SELECT 1 FROM workers WHERE id=?", wid)
            or db.one("SELECT 1 FROM worker_tokens WHERE worker_id=?", wid)
            or db.one("SELECT 1 FROM member_terminals WHERE host=?", host)):
        raise HTTPException(409, {"error_code": "HOST_TAKEN"})
    if db.plan.site and db.plan.limit is not None:
        reserved = set(read_hosts(s)) | set(s.site_plan.terminals(db))
        if len(reserved) >= db.plan.limit:
            own_terminal._fail("TERMINAL_LIMIT")
    db.run("INSERT INTO member_terminals(host,member_id) VALUES(?,?)", host, mid)
    # Never put project members in the legacy private allowlist: a pin
    # there would authorize *any* project. The lease checks the live team.
    s.record_pool(host, "private", [], ec["owner_email"])
    db.conn.after_commit(db.pages.clear)


def project_access(s, task):
    # An external API probe carries no project grant, even on a site where
    # someone leads the default project.
    if not task.get("project"):
        return None
    name = s.task_project(task)
    mid = own_dispatch.member(s.db, task)
    if not mid:
        return None
    return s.db.one("""SELECT owner.instance_id AS mid FROM project_leads l
        JOIN projects p ON p.name=l.project AND p.archived_at IS NULL
        JOIN members owner ON owner.project=? AND owner.email=l.email
        JOIN members submitter ON submitter.project=owner.project AND submitter.instance_id=?
        JOIN member_projects a ON a.project=owner.project AND a.email=owner.email AND a.pname=l.project
        JOIN member_projects b ON b.project=submitter.project AND b.email=submitter.email AND b.pname=l.project
        WHERE l.project=?""", s.project(), mid, name)


def selected(s, task, terminal):
    if terminal["state"] != "active" or (terminal["projects"] is not None and
            s.task_project(task) not in json.loads(terminal["projects"])):
        return False
    return True


def permits(s, task, terminal):
    owner = selected(s, task, terminal) and project_access(s, task)
    return bool(owner and owner["mid"] == terminal["member_id"])


def subscription(s, worker, adapter):
    """Match the current host enrollment and the account at that login location."""
    host = worker["host"]
    terminal = hosts(s).get(host)
    token = terminal and s.gemini_enrollment(worker["id"])
    if (not token or token["owner_member_id"] != terminal["member_id"]
            or worker.get("owner_member_id") != terminal["member_id"]):
        return False
    if adapter == "gemini":
        return s.gemini_enabled(worker) and s.gemini_ready(worker)
    usage = s.host_usage(host, [adapter])[0]
    return (usage.get("account_type") == "subscription" and not usage.get("base_host")
            and s.account_checks.has_login(usage) and usage["health_at"] >= token["created_at"]
            and source_policy.local_allowed(s, worker, adapter, usage))


def has_subscription(s, task):
    """A configured subscription permits queuing, even while the machine is busy."""
    if not hosts(s) or not (owner := project_access(s, task)):
        return False
    for worker in s.db.all("""SELECT w.* FROM workers w JOIN member_terminals m USING(host)
                           WHERE m.member_id=? AND w.status!='revoked'""", owner["mid"]):
        if task.get("pin_worker") and worker["id"] != task["pin_worker"]:
            continue
        if selected(s, task, hosts(s)[worker["host"]]) and any(
                (not task.get("adapter") or task["adapter"] == a) and subscription(s, worker, a)
                for a in s.adapters_of(worker)):
            return True
    return False


def only(s, task):
    name = s.task_project(task)
    if not task.get("project"):
        return False
    return source_policy.fact(s.db, "personal_only", name,
            lambda: {p["name"]: True for p in s.db.all("SELECT name FROM projects WHERE own_only=1")},
            lambda: bool(s.db.one("SELECT 1 FROM projects WHERE name=? AND own_only=1", name)))


def prefer(s, task, worker):
    """Defer a public claim only when a private worker can actually run this task.
    Called in selection and again with fresh facts inside the lease writer lock.
    """
    inventory = hosts(s)
    if (not inventory or worker["host"] in inventory or task.get("pin_worker")
            or "_own_host" in task or task.get("_holder") or task.get("_only")):
        return False
    owner = project_access(s, task)
    if not owner:
        return False
    allowed = [h for h, row in inventory.items() if row["member_id"] == owner["mid"] and selected(s, task, row)]
    if not allowed:
        return False
    for other in s.db.all("""SELECT w.*,i.os machine_os FROM workers w LEFT JOIN machine_info i ON w.host=i.host
            WHERE w.host IN (SELECT value FROM json_each(?)) AND w.status!='offline' AND w.maintenance_at IS NULL""",
            json.dumps(allowed)):
        if (s.worker_online(other) and s.worker_token_kind(other["id"]) == "own" and s.worker_room(other)
                and s.mem_ok(other, task) and s._eligible(task, other)):
            return True
    return False


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=40)
    projects: list[str] | None = None
    state: Literal["paused", "offline", "active"] | None = None


def owned(s, user, host):
    row = s.db.one("SELECT * FROM member_terminals WHERE host=? AND member_id=?",
                   host, s.member_instance(user["email"]))
    if not row:
        missing()
    return row


def mount(s):
    path = "/v1/me/terminals"

    @s.app.get(path)
    def inventory(user: dict = Depends(s.web_member)):
        mid = s.member_instance(user["email"])
        projects = team.led(s, user["email"])
        rows = []
        for t in s.db.all("SELECT * FROM member_terminals WHERE member_id=? ORDER BY host", mid):
            host = t["host"]
            ws = s.db.all("SELECT * FROM workers WHERE host=?", host)
            selected = sorted(projects.intersection(json.loads(t["projects"]))) if t["projects"] is not None else None
            rows.append(dict(host=host, name=s.machine_row(host)["note"] or host, projects=selected,
                             state=t["state"], connected=bool(ws),
                             online=any(s.worker_online(w) and w["status"] != "offline" for w in ws)))
        return dict(terminals=rows, projects={p: dict(label=s.project_label(p)) for p in sorted(projects)},
                    shared=own_terminal.mode(s.db) == "shared", pool=s.op_pool_summary(user))

    @s.app.post(path + "/enroll", status_code=201)
    def install(body: s.EnrollCreateIn, request: Request, user: dict = Depends(s.web_member)):
        with s.trial_access(request, user):
            if not s.member_session(user) or own_terminal.mode(s.db) != "shared" or not s.member_instance(user["email"]):
                missing()
            result = s.mint_enrollment(user, s.ENROLL_TTL_SECONDS, note=s.clean_name(body.note))
            s.db.run("UPDATE enroll_codes SET own_terminal=2 WHERE code_hash=?", s.code_hash(result["code"]))
            return result

    @s.app.patch(path + "/{host}")
    def edit(host: str, body: Edit, request: Request, user: dict = Depends(s.web_member)):
        with s.trial_access(request, user):
            owned(s, user, host)
            if "projects" in body.model_fields_set:
                if body.projects is not None and not set(body.projects) <= team.led(s, user["email"]):
                    team.denied()
                s.db.run("UPDATE member_terminals SET projects=? WHERE host=?",
                         None if body.projects is None else json.dumps(sorted(set(body.projects))), host)
            if body.name is not None:
                s.set_machine(host, dict(note=s.clean_name(body.name)))
            if body.state:
                s.db.run("UPDATE member_terminals SET state=? WHERE host=?", body.state, host)
                s.record_pool(host, "offline" if body.state == "offline" else "private", [], user["email"])
            s.db.conn.after_commit(s.db.pages.clear)
            s.db.conn.after_commit(s.db.lease_wakeup.notify)
        return {"ok": True}

    @s.app.delete(path + "/{host}")
    async def remove(host: str, request: Request, user: dict = Depends(s.web_member)):
        with s.trial_access(request, user):
            owned(s, user, host)
            if s.db.one("SELECT 1 FROM workers WHERE host=?", host):
                await s.pool_set(host, s.PoolIn(state="removed", confirm_host=host), user)
            else:
                s.db.run("UPDATE worker_tokens SET revoked_at=? WHERE bound_host=? AND revoked_at IS NULL", s.now(), host)
                s.record_pool(host, "removed", [], user["email"])
            s.db.run("DELETE FROM member_terminals WHERE host=?", host)
            s.db.conn.after_commit(s.db.pages.clear)
        return {"ok": True}
