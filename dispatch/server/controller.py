"""Project controller handover. The sequence fences writes, it is never a credential."""
import asyncio
import json
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException, Request

from server import controller_actions as actions, controller_brief as brief
from server import member_quota, controller_safety, dispatch_tools, entry_access, project_roles, settlement_admission
from server.controller_brief import error, require

SCHEMA = brief.SCHEMA + """
CREATE TABLE IF NOT EXISTS project_controllers(
 project TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, timeout_minutes INTEGER NOT NULL DEFAULT 45,
 sequence INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'vacant',
 holder TEXT, connection TEXT, deadline TEXT);
CREATE TABLE IF NOT EXISTS controller_audit(
 id INTEGER PRIMARY KEY, at TEXT NOT NULL, project TEXT, member_id TEXT, connection TEXT,
 sequence INTEGER, operation TEXT NOT NULL, result TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS controller_connections ON controller_audit(connection,project)
 WHERE operation='take_controller' AND result='ok';
CREATE INDEX IF NOT EXISTS controller_history ON controller_audit(project,id);
"""
ROUTES = {
    "settings": ("PUT", "/controller/settings"),
    "reclaim": ("POST", "/controller/reclaim"),
    "get_controller": ("GET", "/controller"),
    "take_controller": ("POST", "/controller/take"),
    "renew_controller": ("POST", "/controller/renew"),
    "hand_over_controller": ("POST", "/controller/hand-over"),
    "get_project_brief": ("GET", "/brief"),
    "update_project_brief": ("PATCH", "/brief"),
    "controller_action": ("POST", "/controller/actions"),
}
TOOLS = frozenset(ROUTES) - {"settings", "reclaim"}
PROOF = {"sequence", "session_id"}
ALLOWED = {
    "settings": {"enabled", "timeout_minutes", "auto_takeover", "wait_minutes"},
    "get_controller": set(),
    "reclaim": {"expected_sequence"},
    "take_controller": {"client_type", "session_id", "model", "force", "expected_sequence"},
    "renew_controller": PROOF | {"quota_exhausted"},
    "hand_over_controller": PROOF | {"version", "note", "abandon"},
    "get_project_brief": set(),
    "update_project_brief": PROOF | {"version", "changes"},
    "controller_action": PROOF | {"action", "arguments"},
}


def upgrade(db):
    columns = {r[1] for r in db.conn.execute("PRAGMA table_info(project_controllers)")}
    fields = {"auto_owner": "TEXT", "wait_minutes": "INTEGER NOT NULL DEFAULT 30",
              "warned_at": "TEXT", "pending_task": "TEXT", "pool_task": "TEXT", "pool_lease": "INTEGER",
              "return_to": "TEXT", "last_takeover": "TEXT", "startup_failures": "INTEGER NOT NULL DEFAULT 0"}
    for key, spec in fields.items():
        if key not in columns:
            db.conn.execute(f"ALTER TABLE project_controllers ADD COLUMN {key} {spec}")
    db.conn.execute("""CREATE INDEX IF NOT EXISTS controller_due ON project_controllers(deadline)
                     WHERE auto_owner IS NOT NULL AND holder IS NOT NULL AND pending_task IS NULL""")


def authorize(s, user, project):
    try:
        s.project_open(project)
        if user.get("dispatch_parent"):
            # Revalidates grant digest, executing lease, worker and original manager on every call.
            dispatch_tools.verify(s, user)
            s.project_allowed(user, project)
        else:
            dispatch_tools.require(s, user, project)
            if user.get("via") == "client":
                limit = s.dispatcher_limit(user["client_id"])
                if limit is not None and project not in limit:
                    raise error(403, "CONTROLLER_FORBIDDEN")
        email = project_roles.caller_email(user)
        member = project_roles.member_ref(s, email)
        if not member or not member["member_id"]:
            raise error(403, "CONTROLLER_FORBIDDEN")
        member["name"] = brief.clean(s, member["name"], 100)
        return member
    except HTTPException:
        raise error(403, "CONTROLLER_FORBIDDEN") from None


def available(s, user):
    """Keep the original MCP inventory for callers with no enabled, manageable project."""
    if not (user.get("agent_owner") or user.get("dispatch_parent")):
        return False
    allowed = s.allowed_projects(user)
    for row in s.db.all("SELECT project FROM project_controllers WHERE enabled=1"):
        if allowed is not None and row["project"] not in allowed:
            continue
        try:
            authorize(s, user, row["project"])
            return True
        except HTTPException:
            continue
    return False


def connection(s, user):
    if user.get("dispatch_parent"):
        return s.token_hash(f"pool:{user['dispatch_parent']}:{user['dispatch_lease']}")
    if user.get("via") == "session":
        return user.get("controller_session")
    return s.token_hash(brief.encode([user.get("client_id"), user.get("controller_mcp")]))


def restricted(s, user):
    # Even an old connection cannot silently fall back to ordinary tools after losing its seat.
    if user.get("auto_controller"):
        return dict(project=user["project"], member_id=s.member_instance(user["email"]), sequence=None)
    if not (user.get("dispatch_parent") or user.get("agent_owner")):
        return None
    return s.db.one("""SELECT a.project,a.member_id,a.sequence FROM controller_audit a
                     JOIN project_controllers c ON c.project=a.project WHERE c.enabled=1 AND a.connection=?
                     AND a.operation='take_controller' AND a.result='ok' ORDER BY a.id DESC LIMIT 1""",
                    connection(s, user))


def audit(s, project, member, user, sequence, op, result):
    s.db.run("""INSERT INTO controller_audit(at,project,member_id,connection,sequence,operation,result)
              VALUES(?,?,?,?,?,?,?)""", s.now(), project, member, connection(s, user), sequence, op, result)


def deny_tool(s, user, bound, name):
    with s.db.conn.transaction():
        if user.get("auto_controller"):
            defer_blocked(s, user, bound["project"], name)
        audit(s, bound["project"], bound["member_id"], user, bound["sequence"], "outside_scope", "CONTROLLER_SCOPE")
    raise error(403, "CONTROLLER_SCOPE")


def defer_blocked(s, user, project, name, body=None):
    # A rejected call from a replaced controller must not modify the brief either.
    seat, bound = current(s, project, s.now())
    if (not seat["auto_takeover"] or seat["state"] != "active" or bound != connection(s, user)):
        return
    try:
        member = authorize(s, user, project)
        if body is not None:
            verify(s, user, seat, bound, member, body)
    except HTTPException:
        return
    args = (body or {}).get("arguments")
    controller_safety.defer(s, user, seat, member, name, args if isinstance(args, dict) else {})


def current(s, project, now):
    row = s.db.one("SELECT * FROM project_controllers WHERE project=?", project)
    if not row:
        row = dict(enabled=False, timeout_minutes=45, sequence=0, state="vacant", holder=None, deadline=None)
    auto = bool(row.get("auto_owner") and row["auto_owner"] == s.member_instance(
        project_roles.lead_email(s.db, project)))
    holder = row["holder"] and json.loads(row["holder"])
    state = row["state"]
    if holder:
        holder["deadline"] = row["deadline"]
        if row["deadline"] <= now:
            state = "expired"
    return dict(project=project, enabled=bool(row["enabled"]), timeout_minutes=row["timeout_minutes"],
                auto_takeover=auto, wait_minutes=row.get("wait_minutes", 30),
                warned_at=row.get("warned_at"), pending_task=row.get("pending_task"),
                sequence=row["sequence"], state=state, controller=holder,
                brief_path=f"/v1/projects/{project}/brief"), row.get("connection")


def deadline(s, now, minutes):
    return s.utc_text(datetime.fromisoformat(now.replace("Z", "+00:00")) + timedelta(minutes=minutes))


def settings(s, user, seat, body, now):
    if user.get("via") != "session" or user.get("dispatch_parent"):
        raise error(403, "CONTROLLER_FORBIDDEN")
    project = seat["project"]
    auto = body.get("auto_takeover", seat["auto_takeover"])
    wait = body.get("wait_minutes", seat["wait_minutes"])
    if {"auto_takeover", "wait_minutes"} & body.keys():
        if not project_roles.is_lead(user, project):
            raise error(403, "CONTROLLER_FORBIDDEN")
        require(type(auto) is bool and type(wait) is int and 15 <= wait <= 180)
    else:
        require("enabled" in body)
    enabled = body.get("enabled", seat["enabled"] or auto)
    minutes = body.get("timeout_minutes", seat["timeout_minutes"])
    require(type(enabled) is bool and type(minutes) is int and 15 <= minutes <= 180)
    require(enabled or not body.get("auto_takeover"))
    owner = s.member_instance(project_roles.lead_email(s.db, project)) if enabled and auto else None
    s.db.run("""INSERT INTO project_controllers(project,enabled,timeout_minutes,auto_owner,wait_minutes)
              VALUES(?,?,?,?,?) ON CONFLICT(project) DO UPDATE SET enabled=excluded.enabled,
              timeout_minutes=excluded.timeout_minutes,auto_owner=excluded.auto_owner,wait_minutes=excluded.wait_minutes""",
             project, enabled, minutes, owner, wait)
    if not enabled:
        release(s, project, "vacant")
        s.db.run("UPDATE project_controllers SET return_to=NULL WHERE project=?", project)
    elif not auto and s.db.one("SELECT 1 FROM project_controllers WHERE project=? AND return_to IS NOT NULL", project):
        # Revocation must survive switching monitoring on again. Leave the job itself alone.
        release(s, project, "vacant")
    elif seat["controller"] and (auto != seat["auto_takeover"] or wait != seat["wait_minutes"]
                                  or not auto and seat["state"] == "active"):
        until = deadline(s, seat["controller"]["last_seen_at"], wait + 5 if auto else minutes)
        s.db.run("""UPDATE project_controllers SET deadline=?,warned_at=NULL,pending_task=NULL
                  WHERE project=?""", until, project)
    return current(s, project, now)[0]


def expiry(s, seat, now):
    return deadline(s, now, seat["wait_minutes"] + 5 if seat["auto_takeover"] else seat["timeout_minutes"])


def release(s, project, state):
    s.db.run("""UPDATE project_controllers SET holder=NULL, connection=NULL, deadline=NULL, state=?,
              warned_at=NULL,pending_task=NULL,pool_task=NULL,pool_lease=NULL
              WHERE project=?""", state, project)


def take(s, user, seat, member, body, now):
    project = seat["project"]
    pool = bool(user.get("dispatch_parent"))
    kind = body.get("client_type")
    require(kind in (("pool",) if pool else ("claude_desktop", "roan_ide")), "client_type")
    for key in ("session_id", "model"):
        brief.check_text(s, key, body.get(key), required=True, opaque=False)
        require(len(body[key]) <= 128 and body[key].isprintable(), key)
    force = body.get("force", False)
    require(type(force) is bool)
    if force and pool:
        raise error(403, "CONTROLLER_SCOPE")
    if force or "expected_sequence" in body:
        if type(body.get("expected_sequence")) is not int or body["expected_sequence"] != seat["sequence"]:
            raise error(409, "CONTROLLER_STALE", current=seat)
    if seat["state"] == "active" and not force:
        raise error(409, "CONTROLLER_BUSY", current=seat)
    owner = dict(member=member, client_type=kind, session_id=body["session_id"], model=body["model"],
                 taken_at=now, last_seen_at=now)
    previous = None
    if user.get("auto_controller"):
        row = s.db.one("SELECT * FROM project_controllers WHERE project=?", project)
        previous = brief.encode(previous_holder(row))
    occupy(s, seat, now, owner, connection(s, user), user.get("dispatch_parent"), user.get("dispatch_lease"), previous)
    if previous:
        shift = dict(model=body["model"], at=now, task_id=user["dispatch_parent"], sequence=seat["sequence"] + 1)
        s.db.run("UPDATE project_controllers SET last_takeover=? WHERE project=?", brief.encode(shift), project)
    return packet(s, user, project, member, seat["state"], now)


def occupy(s, seat, now, owner, bound, task, lease, previous=None):
    # A manual takeover or reclaim is conclusive. An automatic grant precedes
    # executor startup and must preserve the failure streak until the AI responds.
    changed = s.db.run("""UPDATE project_controllers SET sequence=sequence+1,state='active',holder=?,
                       connection=?,deadline=?,warned_at=NULL,pending_task=NULL,pool_task=?,pool_lease=?,return_to=?,
                       startup_failures=CASE WHEN ? IS NULL THEN 0 ELSE startup_failures END
                       WHERE project=? AND sequence=?""", brief.encode(owner), bound, expiry(s, seat, now),
                       task, lease, previous, previous, seat["project"], seat["sequence"])
    if not changed.rowcount:
        raise error(409, "CONTROLLER_STALE", current=current(s, seat["project"], now)[0])


def previous_holder(row):
    if row["return_to"]:
        return json.loads(row["return_to"])
    return dict(holder=json.loads(row["holder"]), connection=row["connection"],
                pool_task=row["pool_task"], pool_lease=row["pool_lease"])


def original(s, seat, member):
    row = s.db.one("SELECT * FROM project_controllers WHERE project=?", seat["project"])
    if not row or not (row["return_to"] or row["pending_task"]):
        return
    previous = previous_holder(row)
    if member["member_id"] != previous["holder"]["member"]["member_id"]:
        return
    if previous["pool_task"]:
        try:
            dispatch_tools.active(s, previous["pool_task"], previous["pool_lease"])
        except HTTPException:
            return
    return previous


def reclaim(s, user, seat, member, body, now):
    if user.get("via") != "session" or user.get("dispatch_parent"):
        raise error(403, "CONTROLLER_FORBIDDEN")
    expected = body.get("expected_sequence")
    require(type(expected) is int)
    if expected != seat["sequence"]:
        raise error(409, "CONTROLLER_STALE", current=seat)
    previous = original(s, seat, member)
    if not previous:
        raise error(403, "CONTROLLER_FORBIDDEN")
    # Restore the original client's binding, never copy its rights to the browser.
    owner = previous["holder"] | dict(member=member, taken_at=now, last_seen_at=now)
    occupy(s, seat, now, owner, previous["connection"], previous["pool_task"], previous["pool_lease"])
    return current(s, seat["project"], now)[0]


def overview(s, user, seat, member):
    project = seat["project"]
    row = s.db.one("SELECT last_takeover FROM project_controllers WHERE project=?", project)
    if not row or not seat["enabled"]:
        return seat
    seat["can_reclaim"] = bool(original(s, seat, member))
    seat["awaiting_user"] = brief.load(s, project)["awaiting_user"]
    if seat["pending_task"]:
        pending = s.db.one("SELECT status FROM tasks WHERE id=?", seat["pending_task"])
        seat["pending_failed"] = not pending or pending["status"] in s.TERMINAL
    if row["last_takeover"]:
        shift = json.loads(row["last_takeover"])
        counts = s.db.all("""SELECT operation,count(*) n FROM controller_audit
                          WHERE project=? AND sequence=? AND result='ok' GROUP BY operation""",
                          project, shift["sequence"])
        shift["actions"] = {r["operation"]: r["n"] for r in counts
                            if r["operation"] in actions.FIELDS or r["operation"] == "update_project_brief"}
        children = brief.tasks(s, user, project, member["member_id"], "dispatch_parent=?", [shift["task_id"]], 20)
        shift["tasks"] = actions.describe(s, user, project, member["member_id"], children)
        result = brief.tasks(s, user, project, member["member_id"], "id=? AND status='succeeded'",
                             [shift["task_id"]], 1, ",json_extract(result,'$.final_text') summary")
        if result and isinstance(result[0]["summary"], str):
            shift["summary"] = brief.clean(s, result[0]["summary"], 2000)
        seat["last_takeover"] = shift
    return seat


def packet(s, user, project, member, previous_state, now):
    info = brief.read(s, user, project, member["member_id"])
    previous = info["last_handover"] if previous_state == "handed_over" else None
    return current(s, project, now)[0] | dict(brief=info, previous_handover=previous,
        inbox=brief.pending(s, user, project, member["member_id"]), merge_requests=brief.merges(s, project))


def verify(s, user, seat, bound, member, body):
    owner = seat["controller"]
    if (seat["state"] != "active" or bound != connection(s, user)
            or member["member_id"] != owner["member"]["member_id"]
            or body.get("session_id") != owner["session_id"]
            or type(body.get("sequence")) is not int or body["sequence"] != seat["sequence"]):
        raise error(409, "CONTROLLER_STALE", current=seat)


def activity(s, seat, now):
    holder = seat["controller"].copy()
    holder.pop("deadline")
    holder["last_seen_at"] = now
    s.db.run("""UPDATE project_controllers SET holder=?,deadline=?,warned_at=NULL,pending_task=NULL,startup_failures=0
              WHERE project=? AND sequence=?""", brief.encode(holder), expiry(s, seat, now),
             seat["project"], seat["sequence"])


def execute(s, user, op, seat, bound, member, body, now):
    project = seat["project"]
    require(isinstance(body, dict) and body.keys() <= ALLOWED[op])
    if op == "settings":
        return settings(s, user, seat, body, now)
    if user.get("auto_controller"):
        if bound != connection(s, user) or not seat["auto_takeover"] or seat["state"] != "active":
            raise error(409, "CONTROLLER_STALE", current=seat)
        if op == "take_controller":
            raise error(403, "CONTROLLER_SCOPE")
    if op == "get_controller":
        return overview(s, user, seat, member)
    if not seat["enabled"]:
        raise error(409, "CONTROLLER_DISABLED")
    if op == "reclaim":
        return reclaim(s, user, seat, member, body, now)
    if op == "get_project_brief":
        return brief.read(s, user, project, member["member_id"])
    if op == "take_controller":
        return take(s, user, seat, member, body, now)
    verify(s, user, seat, bound, member, body)
    if op == "renew_controller":
        exhausted = body.get("quota_exhausted", False)
        require(type(exhausted) is bool)
        if exhausted and seat["auto_takeover"]:
            row = s.db.one("SELECT * FROM project_controllers WHERE project=?", project)
            s.controller_watch.remind(s, row, now, exhausted=True)
        else:
            activity(s, seat, now)
    elif op == "hand_over_controller":
        abandon = body.get("abandon", False)
        require(type(abandon) is bool)
        if abandon:
            require(not body.get("note"))
        else:
            brief.update(s, user, project, member, now, body.get("version"), None,
                         handover=dict(sequence=seat["sequence"], note=body.get("note")))
        release(s, project, "vacant" if abandon else "handed_over")
    elif op == "update_project_brief":
        changes = body.get("changes")
        if user.get("auto_controller") and isinstance(changes, dict):
            if "awaiting_user" in changes:
                before = brief.load(s, project)["awaiting_user"]
                if before and not str(changes["awaiting_user"]).startswith(before):
                    raise error(403, "CONTROLLER_SCOPE")
            if isinstance(changes.get("decisions"), list) and any(
                    isinstance(item, dict) and (item.get("source") == "user" or "supersedes" in item)
                    for item in changes["decisions"]):
                raise error(403, "CONTROLLER_SCOPE")
        value = brief.update(s, user, project, member, now, body.get("version"), changes)
        if seat["auto_takeover"]:
            activity(s, seat, now)
        return value
    elif op == "controller_action":
        scoped = user | dict(connector_projects=[project])
        token = s.CUR_USER.set(scoped)
        try:
            value = actions.action(s, scoped, project, member["member_id"], body)
            if seat["auto_takeover"] and body["action"] in actions.SUBMISSIONS | {"resolve_merge_request"}:
                activity(s, seat, now)
            return value
        finally:
            s.CUR_USER.reset(token)
    return current(s, project, now)[0]


def safe_error(exc):
    if isinstance(exc.detail, dict) and (exc.detail.get("error_code") in brief.MESSAGES
                                        or exc.detail.get("error_code") in member_quota.DENIALS):
        return exc
    # Downstream validation messages can contain arbitrary client text, URLs and project names.
    return error(exc.status_code, "CONTROLLER_ACTION_FAILED")


def perform(s, user, name, op, body, failure=None):
    """No await between fencing and commit. Even a rejected operation gets a durable, body-free record."""
    with s.db.conn.transaction():
        project = s.project_key(name) if isinstance(name, str) else None
        project = project if s.db.one("SELECT 1 FROM projects WHERE name=?", project) else None
        member_id = s.member_instance(project_roles.caller_email(user))
        label, sequence = op, None
        if isinstance(body, dict):
            if op == "hand_over_controller" and body.get("abandon") is True:
                label = "abandon_controller"
            if op == "controller_action":
                action = body.get("action")
                label = action if isinstance(action, str) and action in actions.FIELDS else "outside_scope"
            seq = body.get("sequence")
            if type(seq) is int and 0 <= seq < 2**63:
                sequence = seq
        try:
            with s.db.conn.savepoint():
                member = authorize(s, user, project)
                now = s.now()
                seat, bound = current(s, project, now)
                if failure:
                    raise failure
                value = execute(s, user, op, seat, bound, member, body, now)
                sequence = value.get("sequence", seat["sequence"])
        except HTTPException as exc:
            failure = safe_error(exc)
        except (ValueError, RecursionError, OverflowError):
            failure = error(400, "CONTROLLER_INVALID")
        if (failure and failure.detail["error_code"] in ("CONTROLLER_SCOPE", "CONTROLLER_AUTO_REQUIRED")
                and user.get("auto_controller") and op == "controller_action" and isinstance(body, dict)):
            defer_blocked(s, user, project, body.get("action"), body)
        audit(s, project, member_id, user, sequence, label, failure.detail["error_code"] if failure else "ok")
    if s.mirror_models.is_mirror(s.db):
        if failure and "current" in failure.detail:
            failure.detail["current"] = brief.mirror_view(failure.detail["current"])
        if not failure:
            return brief.mirror_view(value)
    if failure:
        raise failure
    return value


async def invoke(s, user, name, op, body):
    user = dict(user)
    failure = None
    action = body.get("action") if isinstance(body, dict) else None
    if op == "controller_action" and isinstance(action, str) and action in actions.SUBMISSIONS:
        # The normal async admission and content checks must precede the writer transaction.
        # Recheck all rights, including expiry, after the await in perform().
        try:
            project = s.project_key(name)
            member = authorize(s, user, project)
            seat, bound = current(s, project, s.now())
            if not seat["enabled"]:
                raise error(409, "CONTROLLER_DISABLED")
            verify(s, user, seat, bound, member, body)
            action, args = actions.arguments(body, user.get("auto_controller"))
            entry_access.task_call(append=action == "append_task")
            await settlement_admission.before_submission(s.db)
            if action in ("submit_task", "append_task"):
                if await s.safety_policy.task(s, user, args["prompt"], source="mcp"):
                    raise error(403, "CONTROLLER_ACTION_FAILED")
        except HTTPException as exc:
            failure = safe_error(exc)
    return await asyncio.to_thread(perform, s, user, name, op, body, failure)


def mount(s):
    async def auth(request: Request):
        try:
            user = await s.api_auth(request, request.headers.get("authorization"))
        except HTTPException as exc:
            raise error(exc.status_code, "CONTROLLER_FORBIDDEN") from None
        if user.get("via") == "session":
            user = user | dict(controller_session=s.token_hash("web:" + request.cookies[s.SESSION_COOKIE]))
        return user

    def handler(op):
        async def endpoint(name: str, request: Request, user=Depends(auth)):
            body = {}
            if request.method != "GET":
                try:
                    body = await request.json()
                except (ValueError, RecursionError):
                    body = None
            return await invoke(s, user, name, op, body)
        return endpoint

    for op, (method, path) in ROUTES.items():
        s.app.add_api_route("/v1/projects/{name}" + path, handler(op), methods=[method], name="controller_" + op)
