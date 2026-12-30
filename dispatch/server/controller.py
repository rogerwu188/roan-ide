"""Project controller handover. The sequence fences writes, it is never a credential."""
import asyncio
import json
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException, Request

from server import controller_actions as actions, controller_brief as brief
from server import dispatch_tools, entry_access, project_roles, settlement_admission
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
    "get_controller": ("GET", "/controller"),
    "take_controller": ("POST", "/controller/take"),
    "renew_controller": ("POST", "/controller/renew"),
    "hand_over_controller": ("POST", "/controller/hand-over"),
    "get_project_brief": ("GET", "/brief"),
    "update_project_brief": ("PATCH", "/brief"),
    "controller_action": ("POST", "/controller/actions"),
}
TOOLS = frozenset(ROUTES) - {"settings"}
PROOF = {"sequence", "session_id"}
ALLOWED = {
    "settings": {"enabled", "timeout_minutes"},
    "get_controller": set(),
    "take_controller": {"client_type", "session_id", "model", "force", "expected_sequence"},
    "renew_controller": PROOF,
    "hand_over_controller": PROOF | {"version", "note", "abandon"},
    "get_project_brief": set(),
    "update_project_brief": PROOF | {"version", "changes"},
    "controller_action": PROOF | {"action", "arguments"},
}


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
    if not (user.get("dispatch_parent") or user.get("agent_owner")):
        return None
    return s.db.one("""SELECT a.project,a.member_id,a.sequence FROM controller_audit a
                     JOIN project_controllers c ON c.project=a.project WHERE c.enabled=1 AND a.connection=?
                     AND a.operation='take_controller' AND a.result='ok' ORDER BY a.id DESC LIMIT 1""",
                    connection(s, user))


def audit(s, project, member, user, sequence, op, result):
    s.db.run("""INSERT INTO controller_audit(at,project,member_id,connection,sequence,operation,result)
              VALUES(?,?,?,?,?,?,?)""", s.now(), project, member, connection(s, user), sequence, op, result)


def deny_tool(s, user, bound):
    audit(s, bound["project"], bound["member_id"], user, bound["sequence"], "outside_scope", "CONTROLLER_SCOPE")
    raise error(403, "CONTROLLER_SCOPE")


def current(s, project, now):
    row = s.db.one("SELECT * FROM project_controllers WHERE project=?", project)
    if not row:
        row = dict(enabled=False, timeout_minutes=45, sequence=0, state="vacant", holder=None, deadline=None)
    holder = row["holder"] and json.loads(row["holder"])
    state = row["state"]
    if holder:
        holder["deadline"] = row["deadline"]
        if row["deadline"] <= now:
            state = "expired"
    return dict(project=project, enabled=bool(row["enabled"]), timeout_minutes=row["timeout_minutes"],
                sequence=row["sequence"], state=state, controller=holder,
                brief_path=f"/v1/projects/{project}/brief"), row.get("connection")


def deadline(s, now, minutes):
    return s.utc_text(datetime.fromisoformat(now.replace("Z", "+00:00")) + timedelta(minutes=minutes))


def settings(s, user, seat, body, now):
    if user.get("via") != "session" or user.get("dispatch_parent"):
        raise error(403, "CONTROLLER_FORBIDDEN")
    enabled = body.get("enabled")
    minutes = body.get("timeout_minutes", seat["timeout_minutes"])
    require(type(enabled) is bool and type(minutes) is int and 15 <= minutes <= 180)
    project = seat["project"]
    s.db.run("""INSERT INTO project_controllers(project,enabled,timeout_minutes) VALUES(?,?,?)
              ON CONFLICT(project) DO UPDATE SET enabled=excluded.enabled,timeout_minutes=excluded.timeout_minutes""",
             project, enabled, minutes)
    if not enabled:
        release(s, project, "vacant")
    elif seat["state"] == "active":
        until = deadline(s, seat["controller"]["last_seen_at"], minutes)
        s.db.run("UPDATE project_controllers SET deadline=? WHERE project=?", until, project)
    return current(s, project, now)[0]


def release(s, project, state):
    s.db.run("""UPDATE project_controllers SET holder=NULL, connection=NULL, deadline=NULL, state=?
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
    s.db.run("""UPDATE project_controllers SET sequence=sequence+1, state='active', holder=?,
              connection=?,deadline=? WHERE project=?""", brief.encode(owner), connection(s, user),
             deadline(s, now, seat["timeout_minutes"]), project)
    info = brief.read(s, user, project, member["member_id"])
    previous = info["last_handover"] if seat["state"] == "handed_over" else None
    return current(s, project, now)[0] | dict(brief=info, previous_handover=previous,
        inbox=brief.pending(s, user, project, member["member_id"]), merge_requests=brief.merges(s, project))


def verify(s, user, seat, bound, member, body):
    owner = seat["controller"]
    if (seat["state"] != "active" or bound != connection(s, user)
            or member["member_id"] != owner["member"]["member_id"]
            or body.get("session_id") != owner["session_id"]
            or type(body.get("sequence")) is not int or body["sequence"] != seat["sequence"]):
        raise error(409, "CONTROLLER_STALE", current=seat)


def execute(s, user, op, seat, bound, member, body, now):
    project = seat["project"]
    require(isinstance(body, dict) and body.keys() <= ALLOWED[op])
    if op == "settings":
        return settings(s, user, seat, body, now)
    if op == "get_controller":
        return seat
    if not seat["enabled"]:
        raise error(409, "CONTROLLER_DISABLED")
    if op == "get_project_brief":
        return brief.read(s, user, project, member["member_id"])
    if op == "take_controller":
        return take(s, user, seat, member, body, now)
    verify(s, user, seat, bound, member, body)
    if op == "renew_controller":
        holder = seat["controller"]
        holder.pop("deadline")
        holder["last_seen_at"] = now
        s.db.run("UPDATE project_controllers SET holder=?, deadline=? WHERE project=?", brief.encode(holder),
                 deadline(s, now, seat["timeout_minutes"]), project)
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
        return brief.update(s, user, project, member, now, body.get("version"), body.get("changes"))
    elif op == "controller_action":
        scoped = user | dict(connector_projects=[project])
        token = s.CUR_USER.set(scoped)
        try:
            return actions.action(s, scoped, project, member["member_id"], body)
        finally:
            s.CUR_USER.reset(token)
    return current(s, project, now)[0]


def safe_error(exc):
    if isinstance(exc.detail, dict) and exc.detail.get("error_code") in brief.MESSAGES:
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
            action, args = actions.arguments(body)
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
