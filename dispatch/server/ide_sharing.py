"""ROAN IDE sharing. A link addresses one live attachment, never a storage URL."""
import hashlib
import json
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from common import config
from common.object_store import StorageError
from server import attachment_relay, attachment_store, cloud_space, i18n, local_store, mirror_storage, site_migration

MIB = 1024 * 1024
FOREVER = "9999-12-31T23:59:59.000000Z"
IDENTIFIER = re.compile("[A-Za-z0-9_-]{1,128}")
SKILL_TYPE = "application/vnd.roan.skill+tar+gzip"

SITE_DB = "ide-site-db"
SCHEMA = """
CREATE TABLE IF NOT EXISTS ide_site_files(aid TEXT PRIMARY KEY, data BLOB NOT NULL);
CREATE TRIGGER IF NOT EXISTS ide_site_file_deleted AFTER DELETE ON attachments
 WHEN OLD.store='ide-site-db' BEGIN DELETE FROM ide_site_files WHERE aid=OLD.id; END;
CREATE TABLE IF NOT EXISTS ide_artifacts(
 slug TEXT PRIMARY KEY, owner TEXT NOT NULL, aid TEXT NOT NULL UNIQUE, edit_token TEXT NOT NULL,
 title TEXT, filename TEXT NOT NULL, mime TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 request_key TEXT, fingerprint TEXT NOT NULL, UNIQUE(owner,request_key));
CREATE INDEX IF NOT EXISTS ide_artifacts_owner ON ide_artifacts(owner,created_at,slug);
CREATE TABLE IF NOT EXISTS ide_uploads(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT, token TEXT NOT NULL, sha TEXT NOT NULL,
 size INTEGER NOT NULL, expires_at TEXT NOT NULL, aid TEXT, manifest TEXT, finalized INTEGER NOT NULL DEFAULT 0,
 UNIQUE(owner,request_key));
CREATE INDEX IF NOT EXISTS ide_uploads_expiry ON ide_uploads(expires_at);
CREATE TABLE IF NOT EXISTS ide_versions(
 owner TEXT NOT NULL, package TEXT NOT NULL, version TEXT NOT NULL, name TEXT NOT NULL,
 aid TEXT NOT NULL UNIQUE, manifest TEXT NOT NULL, notes TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(owner,package,version));
CREATE INDEX IF NOT EXISTS ide_package_names ON ide_versions(owner,name);
CREATE TABLE IF NOT EXISTS ide_links(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT NOT NULL, target TEXT NOT NULL,
 aid TEXT NOT NULL, pinned TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
 request_key TEXT, revoked_at TEXT, UNIQUE(owner,kind,request_key));
CREATE INDEX IF NOT EXISTS ide_links_owner ON ide_links(owner,kind,target) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS ide_links_aid ON ide_links(aid) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS ide_links_expiry ON ide_links(expires_at) WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS ide_grants(
 token TEXT PRIMARY KEY, aid TEXT NOT NULL, link TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ide_grants_expiry ON ide_grants(expires_at);
CREATE INDEX IF NOT EXISTS ide_grants_file ON ide_grants(aid,link);
CREATE INDEX IF NOT EXISTS ide_storage ON attachments(status,size) WHERE role='ide';
"""


def token():
    return secrets.token_urlsafe(32)


def require(ok, status=400, code="invalid_request"):
    if not ok:
        raise HTTPException(status, {"code": code})


def lang(request):
    return i18n.known(request.headers.get("x-ar-lang")) or i18n.of_browser(request.headers.get("accept-language"))


MESSAGES = {
    400: "请检查填写的内容。",
    401: "请重新登录 ROAN OS。",
    403: "你没有权限执行此操作。",
    404: "内容不存在或链接已失效。",
    409: "内容已变更，请刷新后重试。",
    410: "上传已过期，请重新上传。",
    413: "文件超过大小上限。",
    415: "不支持此文件类型。",
    422: "技能包校验失败，请重新打包。",
    503: "附件存储暂时不可用，请稍后重试。",
    507: "存储空间不足，请清理文件后重试。",
}


class SharingRoute(APIRoute):
    """The IDE reads code/message directly, including on dependency failures."""
    messages = MESSAGES

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def respond(request):
            try:
                if request.method in ("GET", "DELETE"):
                    await limited(request, 65536)
                response = await handle(request)
            except (HTTPException, StorageError, httpx.HTTPError, OSError) as exc:
                status, code = 503, "storage_unavailable"
                if isinstance(exc, HTTPException) and exc.status_code < 500:
                    status = exc.status_code
                    code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
                    code = code or {401: "unauthorized", 403: "forbidden"}.get(status, "invalid_request")
                elif getattr(exc, "code", "") == local_store.LOW or getattr(exc, "status_code", 0) == 507:
                    status, code = 507, quota_code(request.url.path.startswith(("/v1/skill-", "/v1/bot-")))
                message = i18n.tr(lang(request), self.messages.get(status, self.messages[400]))
                response = JSONResponse(dict(code=code, message=message), status_code=status)
            response.headers.update({"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                                     "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex, nofollow"})
            return response
        return respond


def member_auth(s):
    def member(request: Request, user=Depends(s.api_auth)):
        require(user.get("via") == "client" and request.headers.get("authorization", "").startswith("Bearer "),
                403, "forbidden")
        row = s.db.one("""SELECT m.instance_id FROM members m JOIN client_keys k
                          ON k.owner_member_id=m.instance_id AND k.owner_email=m.email
                          WHERE k.id=? AND k.revoked_at IS NULL AND m.project=?""", user["client_id"], s.project())
        require(row and row["instance_id"], 403, "forbidden")
        return row["instance_id"]
    return member


def origin(s, request):
    # An untrusted Host must not redirect a credential, a policy or a grant.
    if config.get("AGENT_RUNTIME_PUBLIC_HOST"):
        return s.public_base(request)  # selects only a configured host, always HTTPS
    if s.primary_site() and not config.explicit("AGENT_RUNTIME_SERVER_URL"):
        return "https://" + s.PRIMARY_HOST
    return local_store.origin()


def key(request):
    value = request.headers.get("idempotency-key")
    require(value is None or re.fullmatch(r"[!-~]{1,200}", value))
    return value


def expiry(s, body):
    if "expiresAt" not in body:
        return FOREVER
    value = body["expiresAt"]
    require(isinstance(value, str) and len(value) <= 40)
    try:
        stamp = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        require(stamp.tzinfo)
        result = s.utc_text(stamp.astimezone(timezone.utc))
    except (ValueError, OverflowError):
        raise HTTPException(400, {"code": "invalid_request"}) from None
    require(s.now() < result <= FOREVER)
    return result


async def limited(request, limit):
    length = request.headers.get("content-length")
    if length is not None:
        require(length.isascii() and length.isdecimal() and len(length) <= 16)
        require(int(length) <= limit, 413, "request_too_large")
    data = bytearray()
    async for chunk in request.stream():
        require(len(data) + len(chunk) <= limit, 413, "request_too_large")
        data.extend(chunk)
    return data


async def body(request: Request):
    require(request.headers.get("content-type", "").split(";")[0].strip() == "application/json",
            415, "unsupported_media_type")
    limit = 11 * MIB if request.url.path.startswith("/v1/artifacts") and request.method in ("POST", "PUT") else 65536
    data = await limited(request, limit)
    try:
        value = json.loads(data.decode())
        require(isinstance(value, dict))
        for item in value.values():
            if isinstance(item, str):
                item.encode()
    except (ValueError, RecursionError):
        raise HTTPException(400, {"code": "invalid_request"}) from None
    return value


def quota_code(skill):
    return ("skill_package_" if skill else "") + "storage_quota_exceeded"


def check_capacity(s, size, skill):
    space = s.db.one("SELECT * FROM cloud_space WHERE site=?", cloud_space.site_id())
    if space and space["state"] != "off":
        capacity = cloud_space._capacity(s.db, space, s.now)
        require(space["state"] == "active" and capacity["available_bytes"] >= size, 507, quota_code(skill))


def recalc(s):
    site = cloud_space.site_id()
    if s.db.one("SELECT 1 FROM cloud_space WHERE site=?", site):
        cloud_space.recalc(s.db, site, s.now)


def private_until(s):
    return s.now(s.attach_settings()["ttl_days"] * 86400)


def retire(s, aid):
    retire_files(s, [aid])


def retire_files(s, ids):
    # Physical removal uses the normal reaper and its retries. Lose access immediately.
    with s.db.conn.transaction():
        s.db.run("""UPDATE attachments SET status='retired',expires_at=? WHERE role='ide'
                    AND status IN ('ready','uploading') AND id IN (SELECT value FROM json_each(?))""",
                 s.now(-1), json.dumps(ids))
        recalc(s)


def relay_request(s, method, url, data=None):
    require(s.trusted_storage_url(url), 503, "storage_unavailable")
    response = httpx.request(method, url, content=data, timeout=30, follow_redirects=False, trust_env=False,
                             headers={"Content-Type": "application/octet-stream", "Accept-Encoding": "identity"})
    require(response.is_success, 503, "storage_unavailable")
    return response


def mirror(s):
    return not config.self_managed() and (not s.primary_site() or bool(mirror_storage.identity()))


@contextmanager
def stored(s, owner, data, *, skill=False, site_only=False):
    """Reserve before I/O. Publish the verified attachment and its owner record in one commit."""
    size = len(data)
    require(size <= s.attach_settings()["max_bytes"], 413,
            "skill_package_compressed_size_limit" if skill else "artifact_too_large")
    # Hosted mirrors normally relay attachments through the primary. Keep private
    # bot bytes in the mirror's HA database, with the same quota and link lifetime.
    inline = site_only and mirror(s)
    client = None if inline else s.storage()
    if site_only:
        require(not isinstance(client, attachment_relay.Client), 503, "storage_unavailable")
    sha = hashlib.sha256(data).hexdigest()
    aid, task = "a_" + secrets.token_hex(8), "t_" + secrets.token_hex(8)
    name = "ide-bot.bin" if site_only else "ide-skill.bin" if skill else "ide-artifact.bin"
    path = s.attachment_key(task, aid, name)
    mime = "application/octet-stream"
    with s.db.conn.transaction():
        check_capacity(s, size, skill)
        if inline:
            now = s.now()
            s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,
                        created_at,ready_at,expires_at,store) VALUES(?,?,'ide',?,?,?,?,?,'ready',?,?,?,?,?)""",
                     aid, task, name, size, mime, sha, path, owner, now, now, private_until(s), SITE_DB)
            s.db.run("INSERT INTO ide_site_files VALUES(?,?)", aid, data)
            recalc(s)
            yield aid
            return
        s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,
                    created_at,expires_at,store) VALUES(?,?,'ide',?,?,?,?,?,'uploading',?,?,?,?)""",
                 aid, task, name, size, mime, sha, path, owner, s.now(), s.now(3600), attachment_store.place(client))
    try:
        if isinstance(client, attachment_relay.Client):
            row = dict(id=aid, task_id=task, name=name)
            plan = client.call("ide_begin", row, size=size, sha=sha, mime=mime)
            relay_request(s, "PUT", plan["url"], data)
            received = client.call("finish", row, parts=[])["size"]
        else:
            client.request("PUT", path, body=data, content_type=mime)
            received = client.head_size(path)
        require(received == size, 503, "storage_unavailable")
        with s.db.conn.transaction():
            changed = s.db.run("""UPDATE attachments SET status='ready',ready_at=?,expires_at=?
                                  WHERE id=? AND status='uploading' AND expires_at>?""",
                               s.now(), private_until(s), aid, s.now())
            require(changed.rowcount, 503, "storage_unavailable")
            recalc(s)
            yield aid
    except BaseException:
        retire(s, aid)
        raise


def read(s, aid, *, site_only=False):
    row = s.db.one("SELECT * FROM attachments WHERE id=? AND role='ide' AND status='ready' AND expires_at>?",
                   aid, s.now())
    require(row, 404, "artifact_not_found")
    s.check_object(row)
    if row["store"] == SITE_DB:
        blob = s.db.one("SELECT data FROM ide_site_files WHERE aid=?", aid)
        require(blob, 503, "storage_unavailable")
        data = blob["data"]
    elif imported := site_migration.local_file(row):
        data = imported.read_bytes()
    else:
        require(not site_only or not mirror(s), 503, "storage_unavailable")
        client = s.stored_at(row)
        require(not site_only or not isinstance(client, attachment_relay.Client), 503, "storage_unavailable")
        if isinstance(client, attachment_relay.Client):
            response = relay_request(s, "GET", client.call("view", row)["url"])
        else:
            response = client.request("GET", row["key"], extra={"accept-encoding": "identity"})
        require(response.status_code == 200, 503, "storage_unavailable")
        data = response.content
    require(len(data) == row["size"] and hashlib.sha256(data).hexdigest() == row["sha256"], 503, "storage_unavailable")
    return data


def protect(s, aid):
    # Run in the same transaction as the link mutation. No expired private object can be re-pinned.
    active = s.db.one("SELECT 1 FROM ide_links WHERE aid=? AND revoked_at IS NULL AND expires_at>?", aid, s.now())
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=? AND role='ide' AND status='ready' AND expires_at>?",
             FOREVER if active else private_until(s), aid, s.now())


def revoke(s, link):
    s.db.run("UPDATE ide_links SET revoked_at=? WHERE id=? AND revoked_at IS NULL", s.now(), link["id"])
    protect(s, link["aid"])


def create_link(s, kind, owner, target, aid, deadline, pinned=None, request_key=None):
    link = token()
    s.db.run("""INSERT INTO ide_links(id,kind,owner,target,aid,pinned,created_at,expires_at,request_key)
                VALUES(?,?,?,?,?,?,?,?,?)""", link, kind, owner, target, aid, pinned, s.now(), deadline, request_key)
    protect(s, aid)
    return link


def reap(s):
    db = s.db
    if not db.one("""SELECT 1 WHERE EXISTS(SELECT 1 FROM attachments WHERE role='ide' AND status='ready')
                     OR EXISTS(SELECT 1 FROM ide_uploads) OR EXISTS(SELECT 1 FROM ide_links)
                     OR EXISTS(SELECT 1 FROM ide_grants)"""):
        return
    with db.conn.transaction():
        for link in db.all("""SELECT id,aid FROM ide_links WHERE revoked_at IS NULL AND
                              (expires_at<=? OR owner IN (SELECT member_id FROM removed_members)) LIMIT 200""", s.now()):
            revoke(s, link)
        db.run("DELETE FROM ide_grants WHERE expires_at<=?", s.now())
        db.run("DELETE FROM ide_uploads WHERE expires_at<=?", s.now())
        db.run("DELETE FROM ide_links WHERE revoked_at<?", s.now(-86400))
        # Refresh the guard before the ordinary attachment reaper sees a shortened deadline.
        db.run("""UPDATE attachments SET expires_at=? WHERE role='ide' AND status='ready' AND expires_at<=?
                  AND EXISTS (SELECT 1 FROM ide_links WHERE aid=attachments.id
                              AND revoked_at IS NULL AND expires_at>?)""", FOREVER, s.now(), s.now())
        expired = db.run("""UPDATE attachments SET status='retired' WHERE role='ide'
                            AND status='ready' AND expires_at<=?""", s.now())
        if expired.rowcount:
            for table in ("ide_artifacts", "ide_versions", "ide_bot_versions"):
                db.run(f"""DELETE FROM {table} WHERE aid IN
                           (SELECT id FROM attachments WHERE role='ide' AND status='retired')""")
            recalc(s)


def admin_router(s):
    from fastapi import APIRouter
    from server import audit_events

    router = APIRouter(prefix="/v1/admin/ide-shares", dependencies=[Depends(s.admin_auth)],
                       route_class=SharingRoute)

    @router.get("")
    def listing(request: Request):
        base, now = origin(s, request), s.now()
        rows = s.db.all("""SELECT l.id,l.kind,l.created_at,m.email,COALESCE(a.title,a.filename,v.name) name
                           FROM ide_links l JOIN attachments f ON f.id=l.aid JOIN members m ON m.instance_id=l.owner
                           LEFT JOIN ide_artifacts a ON a.aid=l.aid LEFT JOIN ide_versions v ON v.aid=l.aid
                           WHERE l.kind IN ('artifact','skill') AND l.revoked_at IS NULL
                           AND l.expires_at>? AND f.status='ready' AND f.expires_at>?
                           ORDER BY l.rowid DESC""", now, now)
        for row in rows:
            row["url"] = base + ("/a/" if row["kind"] == "artifact" else "/skills/share/") + row["id"]
        return dict(shares=rows)

    @router.delete("/{link}")
    def take_down(link: str):
        with s.db.conn.transaction():
            row = s.db.one("""SELECT * FROM ide_links WHERE id=? AND kind IN ('artifact','skill')
                              AND revoked_at IS NULL AND expires_at>?""", link, s.now())
            require(row, 404, "share_not_found")
            revoke(s, row)
            audit_events.record(s.db, "ide.unshare", hashlib.sha256(link.encode()).hexdigest()[:16])
        return dict(ok=True)

    return router
