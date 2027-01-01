"""Project-scoped, version-pinned robot packages. A recipient can review a copy, never run the publisher's bot."""
import asyncio
import json
from html import escape

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from server import ide_bot_archive, ide_cloud as api, ide_sharing as sharing, i18n

SCHEMA = """
CREATE TABLE IF NOT EXISTS ide_bot_versions(
 owner TEXT, project TEXT, package TEXT, version TEXT, name TEXT, sha TEXT, size INTEGER,
 manifest TEXT, created TEXT, aid TEXT UNIQUE, PRIMARY KEY(owner,package,version));
CREATE INDEX IF NOT EXISTS ide_bot_names ON ide_bot_versions(owner,name);
CREATE TABLE IF NOT EXISTS ide_bot_recipients(
 link TEXT PRIMARY KEY, recipient TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ide_bot_downloads(
 digest TEXT PRIMARY KEY, share TEXT, version TEXT, member TEXT, expires TEXT);
CREATE INDEX IF NOT EXISTS ide_bot_expiry ON ide_bot_downloads(expires);
CREATE TABLE IF NOT EXISTS ide_bot_operations(
 owner TEXT, key TEXT, request TEXT, link TEXT, response TEXT, PRIMARY KEY(owner,key));
CREATE INDEX IF NOT EXISTS ide_bot_ops_link ON ide_bot_operations(link);
CREATE INDEX IF NOT EXISTS ide_bot_download_link ON ide_bot_downloads(share);
CREATE TRIGGER IF NOT EXISTS ide_bot_unlink AFTER DELETE ON ide_links WHEN OLD.kind='bot' BEGIN
 DELETE FROM ide_bot_recipients WHERE link=OLD.id;
 DELETE FROM ide_bot_downloads WHERE share=OLD.id;
 DELETE FROM ide_bot_operations WHERE link=OLD.id;
END;
"""

VERSIONS = """SELECT v.* FROM ide_bot_versions v JOIN attachments a ON v.aid=a.id
              WHERE a.role='ide' AND a.status='ready' AND a.expires_at>?"""
SHARES = """SELECT v.*,l.id,l.created_at AS published,l.expires_at AS expires,b.recipient
            FROM ide_links l JOIN ide_bot_recipients b ON l.id=b.link
            JOIN ide_bot_versions v ON l.aid=v.aid AND l.owner=v.owner
            JOIN attachments a ON v.aid=a.id
            WHERE l.kind='bot' AND l.revoked_at IS NULL AND l.expires_at>?
            AND a.role='ide' AND a.status='ready' AND a.expires_at>?"""


class BotRoute(sharing.SharingRoute):
    messages = sharing.MESSAGES | {422: "附件校验失败"}

    def get_route_handler(self):
        handle = super().get_route_handler()
        if not self.path.endswith("/bots/share/{link}"):
            return handle

        async def landing(request):
            response = await handle(request)
            if response.status_code != 401 or "text/html" not in request.headers.get("accept", ""):
                return response
            # Show the same instructions for all links until the site authenticates the visitor.
            lang = sharing.lang(request)
            login = escape(i18n.tr(lang, self.messages[401]))
            refresh = escape(i18n.tr(lang, "刷新"))
            return HTMLResponse('<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">'
                                '<title>ROAN IDE</title><h1>ROAN IDE</h1>'
                                f'<p><a href="/admin" target="_blank" rel="noreferrer">{login}</a></p>'
                                f'<p><a href="">{refresh}</a></p>', status_code=401,
                                headers={"Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
                                         "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                                         "X-Robots-Tag": "noindex, nofollow"})
        return landing


def version(row):
    m = json.loads(row["manifest"])
    return dict(packageId=row["package"], versionId=row["version"], name=row["name"], description=m["description"],
                archiveSha256=row["sha"], packageDigest=m["botDigest"], compressedBytes=row["size"],
                createdAt=row["created"], manifest=m)


def publish(s, who, project, data):
    m = ide_bot_archive.manifest(data)
    uid, package, ver, name = who["uid"], m["packageId"], m["versionId"], m["name"]
    sha = api.sha(data)

    def existing():
        api.check(api.access(s, who, project), 403, "forbidden")
        for row in s.db.all("""SELECT * FROM ide_bot_versions WHERE owner=? AND (package=? OR name=?)""",
                            uid, package, name):
            api.check((row["package"], row["name"], row["project"]) == (package, name, project),
                      409, "bot_package_name_taken")
            if row["version"] == ver:
                api.check(row["sha"] == sha, 409, "bot_version_conflict")
                return row

    if row := existing():
        return version(row)
    with sharing.stored(s, uid, data, skill=True, site_only=True) as aid:
        # Serialize the final ownership check with the insert, after any object store I/O.
        api.check(not existing(), 409, "bot_version_conflict")
        s.db.run("INSERT INTO ide_bot_versions VALUES(?,?,?,?,?,?,?,?,?,?)",
                 uid, project, package, ver, name, sha, len(data), json.dumps(m), s.now(), aid)
        return version(existing())


def router(s):
    r = APIRouter(route_class=BotRoute)
    auth = Depends(api.member(s))

    def owned(who, package, ver=None):
        rows = s.db.all(VERSIONS + """ AND v.owner=? AND v.package=?
                           AND (? IS NULL OR version=?) ORDER BY created DESC""", s.now(), who["uid"], package, ver, ver)
        api.check(rows and api.access(s, who, rows[0]["project"]), 404, "bot_package_not_found")
        return rows

    def resolve(who, link, ver=None, manage=False):
        row = s.db.one(SHARES + " AND l.id=?", s.now(), s.now(), link)
        api.check(row and api.access(s, who, row["project"]) and
                  (row["owner"] == who["uid"] or
                   (not manage and row["recipient"] in ("", who["uid"]))), 404, "bot_share_not_found")
        api.check(row["owner"] == who["uid"] or not s.trial_caller(who), 404, "bot_share_not_found")
        publisher = api.participant(s, row["owner"], row["project"])
        api.check(publisher, 404, "bot_share_not_found")
        api.check(ver is None or row["version"] == ver, 409, "bot_version_mismatch")
        return row, version(row) | dict(publisher={"displayName": publisher["name"]}, publishedAt=row["published"])

    def view(base, row):
        return dict(id=row["id"], url=base + "/v1/bots/share/" + row["id"], pinnedVersionId=row["version"],
                    packageId=row["package"], createdAt=row["published"], expiresAt=row["expires"],
                    memberId=row["recipient"] or None, canonical=True, project=row["project"])

    def operation(request, who, data, action):
        key = sharing.key(request)
        fingerprint = api.sha(json.dumps([request.url.path, data], sort_keys=True).encode())
        with s.db.conn.transaction():
            if key:
                prior = s.db.one("SELECT * FROM ide_bot_operations WHERE owner=? AND key=?", who["uid"], key)
                if prior:
                    api.check(prior["request"] == fingerprint, 409, "idempotency_conflict")
                    result = json.loads(prior["response"])
                    resolve(who, result["id"], result["pinnedVersionId"], True)
                    return {"share": result}
            result = action()
            if key:
                s.db.run("INSERT INTO ide_bot_operations VALUES(?,?,?,?,?)", who["uid"], key, fingerprint,
                         result["id"], json.dumps(result))
            return {"share": result}

    def move(row, target):
        if row["version"] != target["version"]:
            s.db.run("UPDATE ide_links SET aid=?,pinned=? WHERE id=?", target["aid"], target["version"], row["id"])
            sharing.protect(s, row["aid"])
            sharing.protect(s, target["aid"])
            s.db.run("DELETE FROM ide_bot_downloads WHERE share=?", row["id"])
        return dict(row, version=target["version"])

    @r.get("/v1/bot-packages/members")
    def members(project: str, who=auth):
        api.check(api.access(s, who, project), 403, "forbidden")
        if s.trial_caller(who):
            return {"members": []}
        people = s.db.all("""SELECT m.instance_id AS id,m.name FROM members m JOIN member_projects p
              ON m.project=p.project AND m.email=p.email WHERE m.project=? AND p.pname=? AND m.instance_id<>?""",
                          s.project(), project, who["uid"])
        return {"members": people}

    @r.post("/v1/bot-packages")
    async def upload(request: Request, project: str, who=auth):
        api.check(api.access(s, who, project), 403, "forbidden")
        data = await api.bounded(request, 40 * api.MIB)
        api.check(api.sha(data) == request.headers.get("x-archive-sha256"), 422, "archive_mismatch")
        return {"version": await asyncio.to_thread(publish, s, who, project, data)}

    @r.get("/v1/bot-packages")
    def packages(who=auth):
        rows = s.db.all(f"SELECT DISTINCT package AS id,name,project FROM ({VERSIONS}) WHERE owner=?",
                        s.now(), who["uid"])
        return {"packages": [x for x in rows if api.access(s, who, x["project"])]}

    @r.get("/v1/bot-packages/by-name/{name}")
    def lookup(name: str, who=auth):
        row = s.db.one(f"SELECT package AS id,project FROM ({VERSIONS}) WHERE owner=? AND name=?",
                       s.now(), who["uid"], name)
        api.check(row and api.access(s, who, row["project"]), 404, "bot_package_not_found")
        return {"package": row}

    @r.get("/v1/bot-packages/{package}")
    def details(package: str, who=auth):
        rows = owned(who, package)
        return {"package": dict(id=package, name=rows[0]["name"], versions=list(map(version, rows)))}

    @r.post("/v1/bot-packages/{package}/shares")
    def create(request: Request, package: str, who=auth, data=Depends(api.body)):
        base = api.origin(s, request)

        def action():
            target = owned(who, package, api.identifier(data, "pinnedVersionId"))[0]
            project, uid = target["project"], who["uid"]
            recipient = api.field(data, "memberId") if data.get("memberId") is not None else ""
            api.check(not recipient or (not s.trial_caller(who) and api.participant(s, recipient, project)),
                      403, "forbidden")
            until = api.deadline(s, data)
            previous = s.db.one(SHARES + " AND l.owner=? AND l.target=? AND b.recipient=?",
                                s.now(), s.now(), uid, package, recipient)
            if previous:
                api.check("expiresAt" not in data or until == previous["expires"], 409, "expiry_conflict")
                return view(base, move(previous, target)) | {"created": False}
            link = sharing.create_link(s, "bot", uid, package, target["aid"], until, target["version"])
            s.db.run("INSERT INTO ide_bot_recipients VALUES(?,?)", link, recipient)
            return view(base, resolve(who, link)[0]) | {"created": True}

        return operation(request, who, data, action)

    @r.get("/v1/bot-shares")
    def links(request: Request, who=auth):
        base = api.origin(s, request)
        rows = s.db.all(SHARES + " AND l.owner=?", s.now(), s.now(), who["uid"])
        return {"shares": [view(base, x) | {"name": x["name"]} for x in rows
                           if api.access(s, who, x["project"])]}

    @r.patch("/v1/bot-shares/{link}")
    def update(request: Request, link: str, who=auth, data=Depends(api.body)):
        base = api.origin(s, request)

        def action():
            row = resolve(who, link, api.identifier(data, "expectedVersionId"), True)[0]
            return view(base, move(row, owned(who, row["package"], api.identifier(data, "pinnedVersionId"))[0]))

        return operation(request, who, data, action)

    @r.delete("/v1/bot-shares/{link}")
    def revoke(link: str, who=auth):
        with s.db.conn.transaction():
            row, _ = resolve(who, link, manage=True)
            sharing.revoke(s, row)
            s.db.run("DELETE FROM ide_bot_downloads WHERE share=?", link)
        return Response(status_code=204)

    @r.get("/v1/bot-shares/{link}")
    def preview(link: str, versionId: str = None, who=auth):
        return {"share": {"id": link, "version": resolve(who, link, versionId)[1]}}

    @r.post("/v1/bot-shares/{link}/download-grants")
    def grant(request: Request, link: str, who=auth, data=Depends(api.body)):
        base = api.origin(s, request)
        with s.db.conn.transaction():
            row, v = resolve(who, link, api.identifier(data, "versionId"))
            until, key = min(row["expires"], s.now(300)), api.token()
            s.db.run("DELETE FROM ide_bot_downloads WHERE expires<=?", s.now())
            s.db.run("INSERT INTO ide_bot_downloads VALUES(?,?,?,?,?)",
                     api.sha(key.encode()), link, row["version"], who["uid"], until)
        return dict(grant=dict(url=base + "/v1/bot-downloads/" + key, expiresAt=until), version=v)

    @r.get("/v1/bot-downloads/{key}")
    def download(key: str, who=auth):
        row = s.db.one("SELECT * FROM ide_bot_downloads WHERE digest=? AND member=? AND expires>?",
                       api.sha(key.encode()), who["uid"], s.now())
        api.check(row, 404, "grant_not_found")
        item = resolve(who, row["share"], row["version"])[0]
        data = sharing.read(s, item["aid"], site_only=True)
        api.check(api.sha(data) == item["sha"], 503, "storage_unavailable")
        return Response(data, media_type="application/gzip", headers={"Content-Disposition": 'attachment; filename="bot.tgz"'})

    @r.get("/bots/share/{link}")
    @r.get("/v1/bots/share/{link}")
    def page(request: Request, link: str, who=auth):
        v = resolve(who, link)[1]
        label = i18n.tr(s.browser_language(request), "打开 ROAN IDE")
        return HTMLResponse('<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">'
                            f'<title>ROAN IDE</title><h1>{escape(v["manifest"]["displayName"])}</h1>'
                            f'<p>{escape(v["description"])}</p><a href="roan://bots/share/{escape(link)}">{label}</a>',
                            headers={"Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"})
    return r
