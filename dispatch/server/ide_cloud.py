"""Common boundaries for the IDE endpoints on the member's own scheduler."""
import hashlib
import json
import re
import secrets
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request
from fastapi.routing import APIRoute

from server import ide_sharing

MIB = 1024 * 1024
ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
FOREVER = "9999-12-31T23:59:59.000000Z"


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private(request):
            response = await handler(request)
            response.headers.update({"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                                     "X-Content-Type-Options": "nosniff"})
            return response
        return private


def check(ok, status=400, code="invalid_request"):
    if not ok:
        raise HTTPException(status, {"code": code, "error_code": code, "error": code},
                            headers={"Cache-Control": "no-store"})


def member(s):
    def identity(user=Depends(s.api_auth)):
        if user["via"] == "session":
            row = s.db.one("SELECT instance_id FROM members WHERE project=? AND email=?", s.project(), user["email"])
        elif user["via"] == "client" and user.get("kind") == "submitter":
            row = s.db.one("""SELECT m.instance_id FROM members m JOIN client_keys k
                ON k.owner_member_id=m.instance_id AND k.owner_email=m.email
                WHERE k.id=? AND k.revoked_at IS NULL AND m.project=?""", user["client_id"], s.project())
        else:
            row = None
        check(row and row["instance_id"], 403, "member_required")
        return dict(user, uid=row["instance_id"])
    return identity


def access(s, who, project):
    scope = s.allowed_projects(who)
    return (scope is None or project in scope) and participant(s, who["uid"], project)


def participant(s, uid, project):
    return s.db.one("""SELECT m.instance_id,m.name FROM members m JOIN projects p ON p.name=?
        WHERE p.archived_at IS NULL AND m.project=? AND m.instance_id=? AND (m.role='admin' OR EXISTS
        (SELECT 1 FROM member_projects mp WHERE mp.project=m.project AND mp.email=m.email AND mp.pname=p.name))""",
                    project, s.project(), uid)


def origin(s, request):
    # Preserve the signed-in alias only when it belongs to this deployment.
    return ide_sharing.origin(s, request)


def token():
    return secrets.token_urlsafe(32)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def field(obj, name, limit=128):
    value = obj.get(name)
    check(isinstance(value, str) and value.strip() and len(value) <= limit and "\0" not in value)
    return value


def identifier(obj, name):
    value = field(obj, name)
    check(ID.fullmatch(value))
    return value


def deadline(s, body):
    if "expiresAt" not in body:
        return FOREVER
    value = field(body, "expiresAt", 40)
    try:
        stamp = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        check(stamp.tzinfo)
        result = s.utc_text(stamp.astimezone(timezone.utc))
    except (ValueError, OverflowError):
        check(False)
    check(s.now() < result <= FOREVER)
    return result


async def bounded(request, limit):
    length = request.headers.get("content-length")
    if length is not None:
        check(re.fullmatch("[0-9]{1,16}", length))
        check(int(length) <= limit, 413, "request_too_large")
    data = bytearray()
    async for chunk in request.stream():
        check(len(data) + len(chunk) <= limit, 413, "request_too_large")
        data.extend(chunk)
    return bytes(data)


def parse(raw):
    try:
        obj = json.loads(raw.decode())
        check(isinstance(obj, dict))
        json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
        return obj
    except (RecursionError, ValueError):
        check(False)


async def body(request: Request):
    return parse(await bounded(request, 65536))
