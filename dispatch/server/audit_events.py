"""The scheduler's audit allow-list. No request, event payload or settings dump goes into the chain.

TEMP triggers belong only to the scheduler writer, like the Python functions they call.
They execute within the original statement, including autocommit, savepoints and rollbacks.
Maintenance readers and standalone tools need no Python functions in their SQLite schema.
"""
import contextvars
import json
import re

from starlette.requests import Request

from common import audit_log as log
from server import entry_access

route = contextvars.ContextVar("audit_route", default="")
LOGIN = entry_access.LOGIN | {"/v1/auth/code"}
SECRET = re.compile(r"(?:ark_[a-z]_|roan-oe-|ecc_)\S+|sk-[\w-]{8,}|bearer\s+\S+|(?:password|token|secret|api_key)=[^&\s]+", re.I)


def identifier(value):
    return SECRET.sub("[redacted]", str(value or "")[:320])


def identify(user, app=None):
    actor = (user.get("email") or user.get("agent_owner") or user.get("key_owner")
             or user.get("worker_id") or user.get("client_id") or user.get("name") or "anonymous")
    _, _, ip, method = log.principal.get()
    if user.get("via") == "session":
        method = "web"
    elif user.get("via") == "worker" or user.get("dispatch_parent"):
        method = "terminal"
    elif user.get("_automation"):
        method = "system"
    elif method == "api":
        method = channel(app or user.get("app"))
    log.principal.set((identifier(actor), user.get("stored_role") or user.get("role") or "member", ip, method))


def channel(label):
    label = str(label or "").lower()
    if "roan ide" in label or "roan-ide" in label or "cursor" in label:
        return "ide"
    if "claude" in label:
        return "claude"
    if "codex" in label:
        return "codex"
    return "api"


def record(db, *args, **kwargs):
    with db.conn.transaction():
        return log.append(db.conn, *args, **kwargs)


class Context:
    """Capture identity in request scope, including FastAPI's sync endpoint threads."""
    def __init__(self, app, scheduler):
        self.app, self.s = app, scheduler

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or path == "/w/heartbeat"
                or not path.startswith(("/v1/", "/w/", "/mcp", "/openai/", "/anthropic/"))):
            return await self.app(scope, receive, send)
        request = Request(scope)
        ip = entry_access.client_ip(request, self.s, receive) or ""
        method = ("terminal" if path.startswith("/w/") else "web" if path in LOGIN or path == "/v1/auth/logout"
                  else "ide" if path.startswith("/v1/connect/ide/") else channel(request.headers.get("user-agent", "")[:256]))
        token = log.principal.set(("anonymous", "anonymous", ip, method))
        original = route.set(path)
        export = (path.endswith(("/export", "/receivables.csv", "/_migration/report"))
                  and path != "/v1/admin/audit/export")
        download = path.endswith("/download") and "/outputs/" in path

        async def observed(message):
            if message["type"] == "http.response.start":
                status = message["status"]
                if path in LOGIN and status >= 400:
                    record(self.s.db, "login", "session", result="failure")
                elif status < 300 and (export or download):
                    target = (scope.get("path_params", {}).get("attachment_id") if download
                              else getattr(scope.get("route"), "path", None))
                    if target:
                        record(self.s.db, "file.download" if download else "data.export", identifier(target))
            await send(message)

        try:
            await self.app(scope, receive, observed if export or download or path in LOGIN else send)
        finally:
            route.reset(original)
            log.principal.reset(token)


def field(data, key):
    if not data:
        return None
    try:
        obj = json.loads(data)
        return obj.get(key) if isinstance(obj, dict) else None
    except (ValueError, TypeError, RecursionError):
        return None


def install(conn):
    def event(action, target, before, after):
        # Keep only identifiers and enums even for repository grants imported from older sites.
        log.append(conn, action, identifier(target),
                   identifier(before) if isinstance(before, str) else before,
                   identifier(after) if isinstance(after, str) else after)

    def task(action, tid, sender, project, terminal, selected, start, finish, branch, commit, status):
        account = field(selected, "account_type")
        details = {"dispatcher": identifier(sender), "project": identifier(project or "default"), "terminal": identifier(terminal),
                   "account": account if account in ("api", "relay", "subscription") else None,
                   "start": start, "end": finish, "branch": None, "commit": None}
        if isinstance(branch, str) and re.fullmatch(r"[\w./-]{1,200}", branch):
            details["branch"] = identifier(branch)
        if isinstance(commit, str) and re.fullmatch("[a-fA-F0-9]{7,64}", commit):
            details["commit"] = commit
        log.append(conn, action, identifier(tid), after=details,
                   result="failure" if status == "failed" else "success")

    conn.create_function("audit_event", 4, event)
    conn.create_function("audit_task", 11, task)
    conn.create_function("audit_path", 0, route.get)

    def watch(table, change, action, target, old="NULL", new="NULL", when="1"):
        name = f"audit_{table}_{action.replace('.', '_')}_{change.split()[0]}"
        conn.execute(f"""CREATE TEMP TRIGGER {name} AFTER {change} ON main.{table} WHEN {when}
                         BEGIN SELECT audit_event('{action}',{target},{old},{new}); END""")

    def pair(table, action, target, value):
        watch(table, "INSERT", action, target.format("NEW"), new=value.format("NEW"))
        watch(table, "DELETE", action, target.format("OLD"), old=value.format("OLD"))

    watch("sessions_web", "DELETE", "logout", "OLD.email", when="audit_path()='/v1/auth/logout'")
    watch("invitations", "INSERT", "member.invite", "NEW.email", new="'member'")
    watch("members", "INSERT", "member.add", "NEW.email", new="NEW.role")
    watch("members", "DELETE", "member.remove", "OLD.email", old="OLD.role")
    watch("members", "UPDATE OF role", "member.role", "NEW.email", "OLD.role", "NEW.role", "OLD.role IS NOT NEW.role")
    watch("projects", "INSERT", "project.create", "NEW.name", new="NEW.trusted")
    watch("projects", "DELETE", "project.delete", "OLD.name", old="OLD.trusted", when="OLD.archived_at IS NULL")
    watch("projects", "UPDATE OF archived_at", "project.delete", "NEW.name", "1", "0",
          "OLD.archived_at IS NULL AND NEW.archived_at IS NOT NULL")
    watch("projects", "UPDATE OF archived_at", "project.restore", "NEW.name", "0", "1",
          "OLD.archived_at IS NOT NULL AND NEW.archived_at IS NULL")
    watch("projects", "UPDATE OF trusted", "project.trust", "NEW.name", "OLD.trusted", "NEW.trusted",
          "OLD.trusted IS NOT NEW.trusted")
    pair("member_projects", "project.member", "{}.pname", "{}.email")
    pair("project_leads", "project.lead", "{}.project", "{}.email")
    watch("project_leads", "UPDATE OF email", "project.lead", "NEW.project", "OLD.email", "NEW.email",
          "OLD.email IS NOT NEW.email")
    pair("dispatcher_projects", "project.dispatcher", "{}.pname", "{}.client_id")
    pair("dispatcher_scopes", "project.scope", "{}.client_id", "1")
    for table in ("project_repos", "project_repo_grants"):
        pair(table, "project.repository", "{}.project", "{}.repo_key")

    for table, column in (("client_keys", "revoked_at"), ("openai_entry_keys", "disabled_at")):
        watch(table, "INSERT", "key.create", "NEW.id", new="1")
        watch(table, "UPDATE OF " + column, "key.revoke", "NEW.id", "1", "0",
              f"OLD.{column} IS NULL AND NEW.{column} IS NOT NULL")
    watch("client_keys", "UPDATE OF key_hash", "key.reset", "NEW.id", new="'modified'",
          when="audit_path()='/v1/connect/claim' AND NEW.key_hash IS NOT OLD.key_hash")
    watch("openai_entry_keys", "UPDATE OF disabled_at", "key.enable", "NEW.id", "0", "1",
          "OLD.disabled_at IS NOT NULL AND NEW.disabled_at IS NULL")
    watch("client_keys", "UPDATE OF project", "project.key", "NEW.id", "OLD.project", "NEW.project",
          "OLD.project IS NOT NEW.project")
    watch("worker_tokens", "INSERT", "terminal.enroll", "NEW.worker_id", new="NEW.owner_email")
    watch("workers", "INSERT", "terminal.connect", "NEW.id", new="NEW.owner_email")
    watch("workers", "DELETE", "terminal.remove", "OLD.id", "1", "0",
          "NOT EXISTS (SELECT 1 FROM removed_workers WHERE worker_id=OLD.id)")
    watch("removed_workers", "INSERT", "terminal.remove", "NEW.worker_id", "1", "0")
    watch("removed_workers", "DELETE", "terminal.connect", "OLD.worker_id", "0", "1")
    watch("workers", "UPDATE OF owner_email", "terminal.owner", "NEW.id", "OLD.owner_email", "NEW.owner_email",
          "OLD.owner_email IS NOT NEW.owner_email")
    watch("own_terminal_audit", "INSERT", "terminal.owner", "NEW.host", "NEW.previous", "NEW.value",
          "NEW.action IN ('assign','release','defer')")
    watch("pool_audit", "INSERT", "terminal.pool", "NEW.host",
          "(SELECT state FROM pool_audit WHERE host=NEW.host AND id<NEW.id ORDER BY id DESC LIMIT 1)", "NEW.state")

    # Sensitive settings are never selected. Even names, notes, URLs and credential prefixes are excluded.
    watch("site_brand_audit", "INSERT", "settings.brand", "NEW.site", new="'modified'",
          when="NEW.fields NOT LIKE 'device_sales:%'")
    watch("site_brand_audit", "INSERT", "settings.device_sales", "NEW.site", new="substr(NEW.fields,14)",
          when="NEW.fields IN ('device_sales:all','device_sales:admin','device_sales:off')")
    for table, target, action in (
        ("cloud_audit", "coalesce(NEW.site,'storage')", "settings.storage"),
    ):
        watch(table, "INSERT", action, target, new="'modified'")
    for change, row in (("INSERT", "NEW"), ("UPDATE OF updated_at", "NEW"), ("DELETE", "OLD")):
        watch("media_providers", change, "settings.channel", row + ".id", new="'modified'")
    watch("dispatch_policies", "INSERT", "settings.dispatch", "'policy'",
          "(SELECT max(version) FROM dispatch_policies WHERE version<NEW.version)", "NEW.version")
    watch("model_policy_log", "INSERT", "settings.channel", "NEW.kind", new="'modified'",
          when="NEW.before IS NOT NULL")
    for change, row in (("INSERT", "NEW"), ("UPDATE OF value", "NEW"), ("DELETE", "OLD")):
        watch("meta", change, "settings.storage", row + ".key", new="'modified'",
              when=f"{row}.key IN ('attach_ttl_days','attach_max_mb','attachment-store')")
    for table in ("attachments", "cloud_objects"):
        watch(table, "UPDATE OF deleted_at,status", "file.delete", "NEW.id", "1", "0",
              "OLD.deleted_at IS NULL AND OLD.status IS NOT 'deleted' AND (NEW.deleted_at IS NOT NULL OR NEW.status='deleted')")
        watch(table, "DELETE", "file.delete", "OLD.id", "1", "0", "OLD.deleted_at IS NULL AND OLD.status IS NOT 'deleted'")
    watch("tasks", "DELETE", "task.delete", "OLD.id", "1", "0")
    for action in ("merge", "publish"):
        watch("merge_requests", "UPDATE OF approval_action,approved_at", action + ".approve", "NEW.task_id",
              "OLD.approval_action", "NEW.approval_action",
              f"NEW.approval_action='{action}' AND (OLD.approved_at IS NOT NEW.approved_at OR OLD.approval_action IS NOT NEW.approval_action)")
    for action, change, condition in (
        ("dispatch", "INSERT", "1"),
        ("lease", "UPDATE OF status", "OLD.status IS NOT NEW.status AND NEW.status='leased'"),
        ("finish", "UPDATE OF status", "OLD.status IS NOT NEW.status AND NEW.status IN ('succeeded','failed')"),
        ("cancel", "UPDATE OF status", "OLD.status IS NOT NEW.status AND NEW.status='cancelled'"),
    ):
        # Extract two scalar delivery fields in SQLite. No prompt, title, text or raw result crosses the boundary.
        conn.execute(f"""CREATE TEMP TRIGGER audit_task_{action} AFTER {change} ON main.tasks WHEN {condition}
            BEGIN SELECT audit_task('task.{action}',NEW.id,coalesce(NEW.submitter_email,NEW.submitter,NEW.created_by),
                NEW.project,coalesce(NEW.worker_id,NEW.pin_worker),NEW.policy_selected,NEW.started_at,NEW.finished_at,
                coalesce(CASE WHEN json_valid(NEW.result) THEN json_extract(NEW.result,'$.branch') END,
                         CASE WHEN NEW.push='1' THEN 'ar/'||NEW.id ELSE NEW.push END),
                CASE WHEN json_valid(NEW.result) THEN json_extract(NEW.result,'$.commit_sha') END,NEW.status); END""")
