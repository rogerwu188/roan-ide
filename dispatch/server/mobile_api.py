"""ROAN IDE mobile. Personal keys, owner-only task views and a durable push queue."""
import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from string import Template
from typing import Literal
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StrictBool

from common import config
from server import site_reset
from server import continuation, dispatch_policy, executor_view, fail_reasons, local_projects, progress_notes, task_append
from server.i18n import tr

CALLBACK = "life.roan.ide.mobile://auth"
APP = "ROAN IDE 手机版"
PAGE = Path(__file__).with_name("static") / "connect-mobile.html"
# Keep the existing key alphabet for log redaction. This namespace plus 32 bytes
# of randomness is longer than a desktop key, even one beginning with "mobile_".
MOBILE_PREFIX = "ark_c_mobile_"
MOBILE_KEY = re.compile(MOBILE_PREFIX.encode() + rb"[A-Za-z0-9_-]{43}")
NO_STORE = {"Cache-Control": "no-store"}
EXPO_URL = "https://exp.host/--/api/v2/push/send"
MAX_ATTEMPTS = 3
log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS mobile_codes(
  id TEXT PRIMARY KEY, code_hash TEXT UNIQUE NOT NULL, challenge TEXT NOT NULL,
  member_id TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT);
CREATE INDEX IF NOT EXISTS mobile_expiry ON mobile_codes(expires_at);
CREATE INDEX IF NOT EXISTS mobile_tasks ON tasks(submitter_member_id,created_at,id);
CREATE INDEX IF NOT EXISTS mobile_key_owner ON client_keys(owner_member_id,id);
CREATE TABLE IF NOT EXISTS mobile_devices(
  device_id TEXT PRIMARY KEY, member_id TEXT NOT NULL, client_id TEXT NOT NULL,
  provider TEXT NOT NULL, token TEXT NOT NULL, UNIQUE(provider,token));
CREATE INDEX IF NOT EXISTS mobile_owner ON mobile_devices(member_id);
CREATE TABLE IF NOT EXISTS mobile_outbox(
  task_id TEXT NOT NULL, device_id TEXT NOT NULL, member_id TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, due_at TEXT, PRIMARY KEY(task_id,device_id));
CREATE INDEX IF NOT EXISTS mobile_due ON mobile_outbox(due_at) WHERE due_at IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS mobile_revoke AFTER UPDATE OF revoked_at ON client_keys
WHEN NEW.revoked_at IS NOT NULL
BEGIN DELETE FROM mobile_devices WHERE client_id=OLD.id; END;
CREATE TRIGGER IF NOT EXISTS mobile_delete_key AFTER DELETE ON client_keys
BEGIN DELETE FROM mobile_devices WHERE client_id=OLD.id; END;
CREATE TRIGGER IF NOT EXISTS mobile_remove_member AFTER DELETE ON members
BEGIN
  DELETE FROM mobile_codes WHERE member_id=OLD.instance_id;
  DELETE FROM mobile_devices WHERE member_id=OLD.instance_id;
END;
CREATE TRIGGER IF NOT EXISTS mobile_unbind AFTER DELETE ON mobile_devices
BEGIN UPDATE mobile_outbox SET due_at=NULL WHERE due_at IS NOT NULL AND device_id=OLD.device_id; END;

-- Capture recipients in the finishing transaction. No remote I/O, no scan or replay of historical tasks.
CREATE TRIGGER IF NOT EXISTS mobile_finished AFTER UPDATE OF status ON tasks
WHEN NEW.status IN ('succeeded','failed','cancelled') AND OLD.status IS NOT NEW.status
  AND (SELECT value FROM meta WHERE key='mobile_push')='1'
BEGIN
  INSERT INTO mobile_outbox(task_id,device_id,member_id,due_at)
    SELECT NEW.id,device_id,member_id,'' FROM mobile_devices
    WHERE member_id=COALESCE(NEW.submitter_member_id,
          (SELECT owner_member_id FROM client_keys WHERE id=NEW.client_key_id))
    ON CONFLICT(task_id,device_id) DO NOTHING;
END;
CREATE TRIGGER IF NOT EXISTS mobile_delete_task AFTER DELETE ON tasks
BEGIN DELETE FROM mobile_outbox WHERE task_id=OLD.id; END;
"""


def ensure_schema(s):
    # Also support embedders that supply an already-open DB without running the ASGI lifespan.
    db = s.db
    if not getattr(db, "mobile_ready", False):
        db.conn.executescript(SCHEMA)
        db.mobile_ready = True


def error(status, code):
    return HTTPException(status, {"error_code": code}, headers=NO_STORE)


class MobileRoute(APIRoute):
    """Validation errors must never echo a key, verifier or push token."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def mobile(request):
            try:
                response = await handle(request)
            except RequestValidationError:
                raise error(422, "BAD_MOBILE_INPUT") from None
            response.headers.update(NO_STORE)
            return response

        return mobile


class MobileAccess:
    """Only newly issued phone credentials use this narrower API.

    Ordinary project keys can read other people's project tasks, including through MCP.
    Keep those existing routes unchanged. Route phone submissions through the mobile
    adapter so the global idempotency lookup can't return someone else's submission.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and any(
                MOBILE_KEY.search(value) for name, value in scope["headers"]
                if name.lower() in (b"authorization", b"x-api-key")):
            path = scope["path"]
            if path in ("/v1/tasks", "/v1/projects") and scope["method"] == "POST":
                mobile_path = "/v1/mobile/" + path.rsplit("/", 1)[1]
                scope = dict(scope, path=mobile_path, raw_path=mobile_path.encode())
            elif (path == "/v1/task-deletions" or path.startswith("/v1/tasks/") and (
                    scope["method"] == "DELETE" or path.endswith("/deletion"))):
                return await JSONResponse({"error_code": "ADMIN_ONLY"}, 403, headers=NO_STORE)(scope, receive, send)
            elif not (path.startswith("/v1/mobile/") or (path == "/v1/me" and scope["method"] == "GET")):
                return await JSONResponse({"error_code": "NOT_FOUND"}, 404, headers=NO_STORE)(scope, receive, send)
        await self.app(scope, receive, send)


class Authorization(BaseModel, extra="forbid"):
    state: str
    code_challenge: str
    code_challenge_method: str = "S256"
    redirect: str = CALLBACK


class Exchange(BaseModel, extra="forbid"):
    code: str
    code_verifier: str


def check_params(s, params):
    if not re.fullmatch(s.IDE_STATE_RE, params.state):
        raise error(400, "BAD_STATE")
    if params.redirect != CALLBACK:
        raise error(400, "BAD_REDIRECT")
    if params.code_challenge_method != "S256" or not re.fullmatch("[A-Za-z0-9_-]{43}", params.code_challenge):
        raise error(400, "BAD_PKCE")


def login_routes(s, router):
    @router.get("/admin/connect/mobile")
    def page(request: Request, state: str = "", code_challenge: str = "",
             code_challenge_method: str = "S256", redirect: str = CALLBACK):
        params = Authorization(state=state, code_challenge=code_challenge,
                               code_challenge_method=code_challenge_method, redirect=redirect)
        check_params(s, params)
        user = s.session_user(request)
        if not user:
            here = "/admin/connect/mobile?" + urlencode(params.model_dump())
            return RedirectResponse("/admin?next=" + quote(here, safe=""), status_code=303, headers=NO_STORE)
        html = Template(PAGE.read_text(encoding="utf-8").replace("__I18N_VERSIONS__", s.language_versions(s.CODE_ROOT)))
        role = user.get("stored_role") or user["role"]
        body = html.safe_substitute(params=escape(params.model_dump_json()), email=escape(user["email"]),
                                    role=escape(role), role_label=escape(s.ROLES[role]))
        return s.ide_page(s.site_brand.runtime_page(body))

    @router.post("/v1/connect/mobile/authorize")
    def authorize(body: Authorization, request: Request, user: dict = Depends(s.web_member)):
        check_params(s, body)
        code = "ecm_" + secrets.token_urlsafe(32)
        cid = "mc_" + secrets.token_hex(12)
        with s.db.conn.transaction():
            # Recheck the session in the transaction that binds the code. A removed and
            # re-added address must not acquire a code from the previous user's session.
            live = s.session_user(request)
            if not live or live["email"] != user["email"]:
                raise error(403, "CONNECTOR_OWNER_REQUIRED")
            member = s.member_instance(live["email"])
            s.db.run("DELETE FROM mobile_codes WHERE expires_at<?", s.now(-86400))
            s.db.run("""INSERT INTO mobile_codes(id,code_hash,challenge,member_id,expires_at)
                        VALUES(?,?,?,?,?)""", cid, s.code_hash(code), body.code_challenge, member, s.now(s.IDE_CODE_TTL))
            s.ide_audit(request, user["email"], "authorize", "mobile", code_id=cid)
        return {"code": code, "expires_in": s.IDE_CODE_TTL, "state": body.state,
                "redirect_url": s.ide_return(CALLBACK, code=code, state=body.state)}

    @router.post("/v1/connect/mobile/exchange")
    def exchange(body: Exchange, request: Request):
        if not re.fullmatch(r"ecm_[A-Za-z0-9_-]{43}", body.code):
            raise error(401, "MOBILE_CODE_INVALID")
        if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", body.code_verifier):
            raise error(400, "BAD_PKCE")
        digest = hashlib.sha256(body.code_verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        with s.db.conn.transaction():
            c = s.db.one("""SELECT c.*,m.email FROM mobile_codes c JOIN members m ON m.instance_id=c.member_id
                            WHERE c.code_hash=? AND m.project=?""", s.code_hash(body.code), s.project())
            if not c:
                raise error(401, "MOBILE_CODE_INVALID")
            if c["used_at"]:
                raise error(401, "MOBILE_CODE_USED")
            if c["expires_at"] <= s.now():
                raise error(401, "MOBILE_CODE_EXPIRED")
            if not secrets.compare_digest(challenge, c["challenge"]):
                raise error(401, "PKCE_MISMATCH")
            base = s.public_base(request)
            email = c["email"]
            person = s.member_identity(email)
            stamp = s.now()
            if not s.db.run("""UPDATE mobile_codes SET used_at=? WHERE id=? AND used_at IS NULL
                               AND expires_at>?""", stamp, c["id"], stamp).rowcount:
                raise error(401, "MOBILE_CODE_EXPIRED")
            # Always labelled, even on first login. Independent of the user's unlabelled desktop key.
            label = APP + " · " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            s.audit_events.identify(person)
            row, secret = s.issue_client_key(person["name"], "submitter", "mobile", APP, email, "agent",
                                             c["id"], owner_email=email, client_label=label)
            key = MOBILE_PREFIX + secret.removeprefix(s.CLIENT_KEY_PREFIX)
            s.db.run("UPDATE client_keys SET key_hash=?,key_prefix=? WHERE id=?",
                     s.token_hash(key), key[:len(MOBILE_PREFIX) + 8], row["id"])
            s.ide_audit(request, email, "exchange", "mobile", code_id=c["id"], client_id=row["id"])
        s.entry_access.key(row["id"])
        return {"key": key, "base_url": base, **person}


class TextTask(BaseModel, extra="forbid"):
    prompt: str
    title: str | None = None
    project: str = Field(min_length=1)
    repo: str | None = None
    push: StrictBool | str | None = None
    task_type: dispatch_policy.TaskType | None = None
    adapter: Literal["codex", "claude_code", "gemini"] | None = None
    attachments: list[str] = Field(default_factory=list)
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9._~-]{1,128}$")


# Prefer the immutable member recorded on submission. Only older, unbound rows may
# fall back to the key's owner. Names and a re-used email never claim history.
MINE = """(submitter_member_id=? OR (submitter_member_id IS NULL AND client_key_id IN
          (SELECT id FROM client_keys WHERE owner_member_id=?)))"""
FIELDS = """id,title,COALESCE(project,'default') AS project,status,created_at,started_at,finished_at"""
HAS_OUTPUTS = """EXISTS(SELECT 1 FROM attachments a WHERE a.task_id=tasks.id AND a.role='output'
                 AND a.status='ready' AND a.expires_at>?) AS has_outputs"""


def person_for(s, user):
    if user.get("via") != "client" or not user.get("personal"):
        raise error(403, "PERSONAL_KEY_REQUIRED")
    row = s.db.one("""SELECT m.instance_id,m.email,m.name,m.role,k.id AS client_id,k.client
                      FROM client_keys k JOIN members m ON m.instance_id=k.owner_member_id
                      AND m.email=k.owner_email WHERE k.id=? AND k.revoked_at IS NULL AND m.project=?
                      AND k.client_type IN ('agent','personal') AND k.kind='submitter'""",
                   user["client_id"], s.project())
    if not row:
        raise error(401, "UNAUTHORIZED")
    row["projects"] = s.allowed_projects(user)
    if row["projects"] is None:
        row["projects"] = s.active_projects()
    return row


def task_scope(s, person, mine):
    where = s.p_sql(person["projects"])
    args = list(person["projects"])
    if mine:
        where += " AND " + MINE
        args.extend([person["instance_id"]] * 2)
    elif person["role"] != "admin":
        raise error(404, "NOT_FOUND")
    if s.ide_remote.enabled(s):
        # This API also returns messages and results. Even the all-project view needs personal ownership.
        where += " AND (ide_live IS NULL OR client_key_id IN (SELECT id FROM client_keys WHERE owner_member_id=?))"
        args.append(person["instance_id"])
    privacy, params = local_projects.list_filter(s, {"via": "client", "client_id": person["client_id"]})
    where += " AND " + privacy
    args.extend(params)
    return where, args


def visible_task(s, person, tid):
    where, args = task_scope(s, person, person["role"] != "admin")
    t = s.db.one(f"""SELECT {FIELDS},kind,task_type,execution_route,route_reason,result,error_code,
                     substr(error_msg,1,500) AS error_msg,adapter,stops,policy_overridden,task_model,
                     task_effort,pin_worker,psession,session_key FROM tasks
                     WHERE id=? AND {where}""", tid, *args)
    if not t:
        if s.task_deletion.deleted(s.db, tid):
            s.task_deletion.gone()
        raise error(404, "NOT_FOUND")
    return t


def recent(s, tid, limit, allow_append=False):
    # Bounded previews of authorized speech and safe tool labels only. Never
    # forward a raw payload or fall back to a command/diagnostic.
    events = s.db.all(f"""SELECT id,ts,kind,tool_status,append_seq,
                         substr(CASE
                           WHEN kind='progress' AND json_valid(payload) THEN json_extract(payload,'$.text')
                           WHEN append_seq>0 AND json_extract(payload,'$.item.type')='agent_message'
                             THEN json_extract(payload,'$.item.text')
                           WHEN append_seq>0 AND json_extract(payload,'$.type')='assistant'
                             AND json_extract(payload,'$.message.content[0].type')='text'
                             THEN json_extract(payload,'$.message.content[0].text')
                         END,1,240) AS text
                         FROM events WHERE task_id=? AND {task_append.event_filter(allow_append)}
                         AND (append_seq IS NULL OR tool_status IS NOT NULL OR text IS NOT NULL)
                         ORDER BY id DESC LIMIT ?""", tid, limit)
    for event in events:
        if seq := event.pop("append_seq"):
            event["append"] = seq
        labels = list(executor_view.unpack(event.pop("tool_status")))
        if labels:
            event["text"] = "、".join(labels[-3:])
        elif not event["text"]:
            del event["text"]
    events.reverse()
    events.extend({"kind": "progress", "text": n["text"], "ts": n["at"]}
                  for n in progress_notes.recent(s.db, tid))
    return sorted(events, key=lambda e: e["ts"])[-limit:]


def receipt(t):
    data = continuation.result(t)
    for key in ("final_text", "receipt", "output"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list) and all(isinstance(line, str) for line in value):
            return "\n".join(value)
    return None


def _wait_fields(fact):
    if fact.get("waiting_reason") == "member_quota" or (fact.get("queue_reason") or "").startswith("own_"):
        return {k: fact[k] for k in ("queue_reason", "queue_reason_text", "wait_reason", "wait_reason_text",
                                      "resets_at", "waiting_reason") if k in fact}
    return {}


def _wait_views(s, rows):
    if not s.own_dispatch.active(s.db) and not s.db.quota_enabled:
        return
    ids = [t["id"] for t in rows if t["status"] == "queued"]
    if ids:
        tasks = s.db.all("""SELECT *, id IN local_snapshot_tasks AS local_snapshot FROM tasks
                            WHERE id IN (SELECT value FROM json_each(?)) AND status='queued' AND kind='run'""",
                         json.dumps(ids))
        views = s.queue_view.views(s, tasks)
        for row in rows:
            row.update(_wait_fields(views.get(row["id"], {})))


def task_routes(s, router, auth):
    @router.get("/v1/mobile/me")
    def me(user: dict = Depends(s.api_auth), person: dict = Depends(auth)):
        projects = person["projects"]
        bound = s.key_project(user)
        default = bound if bound in projects else (
            s.DEFAULT_PROJECT if s.DEFAULT_PROJECT in projects else next(iter(projects), None))
        with s.db.conn.reading(display=True) as conn:
            usage = s.usage_display.snapshot(conn, s.now()[:10], 1, s.p_sql(projects), projects,
                                             member=person["instance_id"])
        return {"today_usage": usage["today"],
                "email": person["email"], "name": person["name"] or person["email"].split("@")[0],
                "role": "admin" if person["role"] == "admin" else "member", "default_project": default,
                "projects": [{"name": p, "display_name": s.project_display(p) or p} for p in projects]}

    @router.post("/v1/mobile/projects", status_code=201)
    def create_project(body: s.ProjectIn, user: dict = Depends(s.api_auth)):
        person_for(s, user)
        project = s.create_for_user(user, body)
        return {k: project[k] for k in ("name", "display_name", "trusted", "access_mode", "trust_pending")}

    @router.post("/v1/mobile/tasks")
    async def submit(body: TextTask, user: dict = Depends(s.api_auth)):
        person_for(s, user)
        if denied := await s.safety_policy.task(s, user, body.prompt, source="mobile"):
            return denied
        return await asyncio.to_thread(submit_checked, body, user)

    def submit_checked(body, user):
        # The shared submit path returns the previous task for any matching global idempotency key.
        # Scope retries to this member (including a re-login on another phone), never to a name.
        with s.db.conn.transaction():
            person = person_for(s, user)
            if body.project not in person["projects"]:
                raise error(404, "NOT_FOUND")
            idem = "mobile:" + s.token_hash(person["instance_id"] + ":" + body.idempotency_key)
            # Let the shared submitter resolve project defaults and enforce repo and push policy.
            order = s.TaskIn(prompt=body.prompt, title=body.title, project=body.project,
                             repo=body.repo, push=body.push, task_type=body.task_type, adapter=body.adapter,
                             attachments=body.attachments, idempotency_key=idem)
            result = s.op_submit(order, user)
            if result["created"] and person["client"] == "mobile":
                # client_of only knows the desktop-era channels.
                s.db.run("UPDATE tasks SET client='mobile' WHERE id=?", result["id"])
            if not result["created"]:
                title = (body.title or "").strip()[:200] or s.default_title(body.prompt)
                # Compare caller choices only. Project defaults can change between retries.
                repo = result["repo"] if result["repo_from"] == "explicit" else None
                if (result["submitter_member_id"], result["project"], result["prompt"], result["title"], repo) != (
                        person["instance_id"], body.project, body.prompt, title, body.repo or None):
                    raise error(409, "IDEMPOTENCY_KEY_TAKEN")
                if (body.task_type != (result["task_type"] if result["task_type_from"] == "given" else None)
                        or bool(body.adapter) != result["policy_overridden"]
                        or (body.adapter and result["kind"] == "run" and body.adapter != result["adapter"])
                        or s.chosen_inputs(result["id"]) != set(body.attachments)):
                    raise error(409, "IDEMPOTENCY_KEY_TAKEN")
                if (result["push_from"] == "explicit") != (body.push is not None):
                    raise error(409, "IDEMPOTENCY_KEY_TAKEN")
                if body.push is not None and result["push"] != s.check_push(
                        order.model_copy(update={"repo": result["repo"]}), "run", user):
                    raise error(409, "IDEMPOTENCY_KEY_TAKEN")
        s.entry_access.submitted(result)
        return JSONResponse({k: result[k] for k in ("id", "created", "project", "title", "status", "created_at",
                                                    "task_type", "execution_route", "route_reason", "error_code", "error_msg")} | _wait_fields(result),
                            status_code=201 if result["created"] else 200)

    @router.get("/v1/mobile/tasks")
    def tasks(person: dict = Depends(auth), scope: Literal["mine", "all"] = "mine",
              limit: int = Query(20, ge=1, le=50), cursor: str | None = Query(None, max_length=256)):
        with site_reset.display(s.db):
            where, args = task_scope(s, person, scope == "mine")
            if cursor is not None:
                # Resolve the cursor under the same scope, including if permissions have changed.
                before = s.db.one(f"SELECT created_at,id FROM tasks WHERE id=? AND {where}", cursor, *args)
                if not before:
                    raise error(404, "NOT_FOUND")
                where += " AND (created_at,id)<(?,?)"
                args.extend([before["created_at"], before["id"]])
            rows = s.db.all(f"""SELECT {FIELDS},{HAS_OUTPUTS} FROM tasks WHERE {where}
                                ORDER BY created_at DESC,id DESC LIMIT ?""", s.now(), *args, limit + 1)
        _wait_views(s, rows[:limit])
        for row in rows:
            row["has_outputs"] = bool(row["has_outputs"])
        return {"tasks": rows[:limit], "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}

    @router.get("/v1/mobile/tasks/{task_id}")
    def detail(task_id: str, person: dict = Depends(auth), limit: int = Query(15, ge=1, le=50)):
        with site_reset.display(s.db):
            t = visible_task(s, person, task_id)
        s.uplink.VIEW.seen(s.db, task_id, s.uplink.POLL_S)
        outputs = []
        if t["kind"] in s.OUTPUT_KINDS:
            views, _ = s._output_views_batch([t], s.now())[task_id]
            for view in views:
                item = {k: view[k] for k in ("id", "name", "size", "mime", "status", "expires_at")}
                if view.get("download_path"):
                    item["download_path"] = view["download_path"].replace("/v1/tasks/", "/v1/mobile/tasks/", 1)
                outputs.append(item)
        _wait_views(s, [t])
        if t["kind"] == "run":
            with s.db.conn.reading(display=True) as conn:
                t["token_usage"] = s.usage_display.task(conn, task_id, s.now()[:10])
        t["receipt"] = receipt(t)
        t["failure"] = fail_reasons.view(t)
        for key in ("result", "adapter", "stops", "policy_overridden", "task_model", "task_effort",
                    "pin_worker", "psession", "session_key"):
            t.pop(key, None)
        allow = person["role"] == "admin" or task_append.read_output(s, s.get_task(task_id), s.CUR_USER.get())
        return t | {"events": recent(s, task_id, limit, allow), "outputs": outputs}

    @router.get("/v1/mobile/tasks/{task_id}/outputs/{attachment_id}/download")
    def download(task_id: str, attachment_id: str, user: dict = Depends(s.api_auth), person: dict = Depends(auth)):
        visible_task(s, person, task_id)
        return s.download_task_output(task_id, attachment_id, user)


class Device(BaseModel, extra="forbid"):
    provider: Literal["expo"]
    token: str = Field(max_length=512, pattern=r"^(Expo|Exponent)PushToken\[[A-Za-z0-9_-]+\]$")


class PushSettings(BaseModel, extra="forbid"):
    enabled: StrictBool


def enabled(db):
    return bool(db.one("SELECT 1 FROM meta WHERE key='mobile_push' AND value='1'"))


def push_routes(s, router, auth):
    @router.put("/v1/mobile/devices/{device_id}")
    def register(device_id: str, body: Device, user: dict = Depends(s.api_auth)):
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", device_id):
            raise error(400, "BAD_DEVICE_ID")
        with s.db.conn.transaction():
            person = person_for(s, user)
            # A token may survive a reinstall or a change of account. Move it, never copy it.
            # DELETE cancels pending deliveries to the previous account. A token refresh for
            # this member and installation preserves pending work and uses the newest token.
            s.db.run("""DELETE FROM mobile_devices WHERE (provider=? AND token=? AND device_id<>?)
                        OR (device_id=? AND member_id<>?)""",
                     body.provider, body.token, device_id, device_id, person["instance_id"])
            s.db.run("""INSERT INTO mobile_devices(device_id,member_id,client_id,provider,token)
                        VALUES(?,?,?,?,?) ON CONFLICT(device_id) DO UPDATE SET
                        client_id=excluded.client_id,provider=excluded.provider,token=excluded.token""",
                     device_id, person["instance_id"], person["client_id"], body.provider, body.token)
        return {"ok": True}

    @router.delete("/v1/mobile/devices/{device_id}")
    def unregister(device_id: str, person: dict = Depends(auth)):
        s.db.run("DELETE FROM mobile_devices WHERE device_id=? AND member_id=?", device_id, person["instance_id"])
        return {"ok": True}

    @router.get("/v1/settings/mobile-push", dependencies=[Depends(s.admin_auth)])
    def settings():
        return {"enabled": enabled(s.db)}

    @router.put("/v1/settings/mobile-push", dependencies=[Depends(s.admin_auth)])
    def set_settings(body: PushSettings):
        with s.db.conn.transaction():
            s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES('mobile_push',?)", "1" if body.enabled else "0")
            if not body.enabled:
                s.db.run("UPDATE mobile_outbox SET due_at=NULL WHERE due_at IS NOT NULL")
        return {"enabled": body.enabled}


class ExpoSender:
    """One device per request. Never log tokens, request bodies or provider errors."""

    def __init__(self, client):
        self.client = client
        self.url = config.get("AGENT_RUNTIME_EXPO_PUSH_URL") or EXPO_URL

    async def send(self, token, message):
        try:
            response = await self.client.post(self.url, json=[{"to": token, **message}])
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return "retry"
        except httpx.HTTPError:
            # A lost response can mean an accepted notification. Do not submit it twice.
            return "unknown"
        if response.status_code == 429 or response.status_code >= 500:
            return "retry"
        if response.status_code != 200:
            return "failed"
        ticket = response.json()["data"][0]
        if ticket.get("status") == "ok":
            return "sent"
        reason = ticket.get("details", {}).get("error")
        if reason == "DeviceNotRegistered":
            return "unregistered"
        return "retry" if reason == "MessageRateExceeded" else "failed"


def notification(t, lang="zh"):
    if t["status"] == "failed":
        # Keep raw worker diagnostics (which can contain secrets) off lock screens.
        body = tr(lang, "失败：{0}", tr(lang, fail_reasons.text(t["error_code"], t.get("adapter")) or "请打开任务查看原因"))
    else:
        body = tr(lang, "已完成" if t["status"] == "succeeded" else "已取消")
    return {"title": t["title"] or tr(lang, "任务"), "body": body, "data": {"task_id": t["id"]}}


def claim(s):
    db = s.db
    row = db.one("""SELECT task_id,device_id,member_id,attempts FROM mobile_outbox
                    WHERE due_at<=? ORDER BY due_at,rowid LIMIT 1""", s.now())
    if not row:
        return None
    ids = row["task_id"], row["device_id"]
    with db.conn.transaction():
        # Claim before leaving SQLite. A crash after the network write must not replay a push.
        if not db.run("""UPDATE mobile_outbox SET due_at='sending', attempts=attempts+1
                         WHERE task_id=? AND device_id=? AND due_at<=?""", *ids, s.now()).rowcount:
            return None
        device = db.one("""SELECT d.token,d.provider,k.* FROM mobile_devices d
                           JOIN client_keys k ON k.id=d.client_id AND k.owner_member_id=d.member_id
                           JOIN members m ON m.instance_id=d.member_id AND m.email=k.owner_email
                           WHERE d.device_id=? AND d.member_id=? AND m.project=? AND k.revoked_at IS NULL""",
                        row["device_id"], row["member_id"], s.project())
        if ids[0].startswith("inbox:"):
            task, message = s.personal_inbox.mobile_message(ids[0][6:], row["member_id"])
        else:
            task = db.one(f"SELECT id,project,title,status,error_code,adapter FROM tasks WHERE id=? AND {MINE}",
                          row["task_id"], row["member_id"], row["member_id"])
            message = notification(task, s.mail_language(device["owner_email"] if device else "")) if task and task["status"] in s.TERMINAL else None
        if (not device or not message or not enabled(db)
                or s.task_project(task) not in s.effective_client_projects(device)):
            db.run("UPDATE mobile_outbox SET due_at=NULL WHERE task_id=? AND device_id=?", *ids)
            return None
        return ids, row["attempts"] + 1, device["provider"], device["token"], message


async def deliver_one(s, senders):
    job = claim(s)
    if not job:
        return False
    ids, attempt, provider, token, message = job
    try:
        outcome = await senders[provider].send(token, message)
    except Exception:
        log.warning("Mobile notification outcome unknown for task %s", ids[0])
        outcome = "unknown"
    retry = outcome == "retry" and attempt < MAX_ATTEMPTS
    with s.db.conn.transaction():
        if outcome == "unregistered":
            s.db.run("DELETE FROM mobile_devices WHERE device_id=? AND provider=? AND token=?", ids[1], provider, token)
        # Revocation, unbinding or a disabled switch during I/O cancels queued retries.
        s.db.run("""UPDATE mobile_outbox SET due_at=? WHERE task_id=? AND device_id=? AND due_at='sending'""",
                 s.now(2 ** attempt) if retry else None, *ids)
    return True


async def push_loop(s):
    async with AsyncExitStack() as stack:
        senders = None
        next_mail = 0
        wake = s.db.mobile_wakeup
        while True:
            generation = wake.snapshot()
            delay = 2
            try:
                clock = asyncio.get_running_loop().time()
                if clock >= next_mail:
                    next_mail = clock + 15
                    await asyncio.to_thread(s.personal_inbox.send_digest)
                # Completed tasks and new inbox deliveries wake us on commit.
                # Keep the old retry cadence while an unsent row is pending.
                pending = await asyncio.to_thread(s.db.one, "SELECT 1 FROM mobile_outbox WHERE due_at<'sending' LIMIT 1")
                if not pending:
                    delay = max(0, next_mail - asyncio.get_running_loop().time())
                else:
                    # The CA bundle and transport can take longer to load than
                    # the rest of lifespan startup on a throttled host.
                    if senders is None:
                        client = await asyncio.to_thread(httpx.AsyncClient, timeout=8, trust_env=False,
                                                         follow_redirects=False)
                        senders = {"expo": ExpoSender(await stack.enter_async_context(client))}
                    if await deliver_one(s, senders):
                        continue
            except Exception:
                log.exception("Mobile notification queue unavailable")
            await wake.wait(generation, delay)


def mount(s):
    @asynccontextmanager
    async def lifespan(app):
        from server import site_migration
        if site_migration.blocked() and (not s.db or site_migration.SOURCE):
            yield
            return
        ensure_schema(s)

        async def send_after_cutover():
            while getattr(s, "http_server", None) is not None and not s.http_server.started:
                await asyncio.sleep(0.02)
            while site_migration.TARGET_PENDING:
                await asyncio.sleep(0.5)
            await push_loop(s)

        sender = asyncio.create_task(send_after_cutover())
        try:
            yield
        finally:
            sender.cancel()
            with suppress(asyncio.CancelledError):
                await sender

    async def ready():
        ensure_schema(s)

    def auth(user: dict = Depends(s.api_auth)):
        return person_for(s, user)

    router = APIRouter(lifespan=lifespan, route_class=MobileRoute, dependencies=[Depends(ready)])
    login_routes(s, router)
    task_routes(s, router, auth)
    push_routes(s, router, auth)
    s.app.include_router(router)
    s.app.add_middleware(MobileAccess)
