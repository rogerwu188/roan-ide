"""Versioned skill packages, with anonymous access limited to the shared version."""
import asyncio
import hashlib
import json
import re
import secrets
from html import escape

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from server import i18n, ide_sharing as sh
from server.ide_sharing import require
from server.ide_skill_archive import MAX_ARCHIVE, inspect_archive

VERSIONS = """SELECT v.*,f.size,f.sha256 FROM ide_versions v JOIN attachments f ON v.aid=f.id
              WHERE f.status='ready' AND f.role='ide' AND f.expires_at>?"""
SHARES = """SELECT l.id,l.pinned,l.expires_at,l.created_at shared_at,v.*,f.size,f.sha256
            FROM ide_links l JOIN ide_versions v ON v.aid=l.aid JOIN attachments f ON v.aid=f.id
            JOIN members m ON m.instance_id=l.owner WHERE l.kind='skill' AND l.revoked_at IS NULL
            AND l.expires_at>? AND f.status='ready' AND f.expires_at>?"""


def version(row):
    m = json.loads(row["manifest"])
    return dict(packageId=row["package"], versionId=row["version"], name=row["name"], description=m["description"],
                packageDigest=m.get("bundleDigest") or m["packageDigest"], archiveSha256=row["sha256"],
                compressedBytes=row["size"], createdAt=row["created_at"], releaseNotes=row["notes"], manifest=m)


def share(base, row):
    return dict(id=row["id"], url=base + "/skills/share/" + row["id"])


def details(base, row):
    data = share(base, row) | {"createdAt": row["shared_at"]}
    if row["expires_at"] != sh.FOREVER:
        data["expiresAt"] = row["expires_at"]
    return data


def policy(base, row):
    url = base + "/v1/skill-packages/uploads/" + row["id"] + "/file"
    return dict(upload=dict(id=row["id"], policy=dict(url=url, fields=dict(token=row["token"]),
                                                      expiresAt=row["expires_at"])))


def pending(s, uid, owner=None):
    row = s.db.one("SELECT * FROM ide_uploads WHERE id=?", uid)
    require(row and (owner is None or row["owner"] == owner), 404, "upload_not_found")
    require(row["expires_at"] > s.now(), 410, "upload_expired")
    return row


async def receive(request, row):
    require(request.headers.get("content-type", "").split(";")[0] == "multipart/form-data",
            415, "unsupported_media_type")
    limit = row["size"] + 16384

    async def bounded():
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            require(received <= limit, 413, "request_too_large")
            yield chunk
    try:
        form = await MultiPartParser(request.headers, bounded(), max_files=1, max_fields=1, max_part_size=1024).parse()
    except (MultiPartException, ValueError):
        require(False)
    try:
        value = form.get("token")
        require(isinstance(value, str) and secrets.compare_digest(value.encode(), row["token"].encode()),
                403, "forbidden")
        file = form.get("file")
        require(isinstance(file, UploadFile) and file.content_type == sh.SKILL_TYPE, 415, "unsupported_media_type")
        require(file.size <= row["size"], 413, "skill_package_compressed_size_limit")
        require(file.size == row["size"], 422, "archive_mismatch")
        return await file.read()
    finally:
        await form.close()


def accept(s, row, data):
    require(hashlib.sha256(data).hexdigest() == row["sha"], 422, "archive_mismatch")
    if row["aid"]:
        return  # same size and digest, a lost acknowledgement
    manifest = inspect_archive(data)
    with sh.stored(s, row["owner"], data, skill=True) as aid:
        current = pending(s, row["id"])
        if current["aid"]:
            sh.retire(s, aid)
            return
        s.db.run("UPDATE ide_uploads SET aid=?,manifest=? WHERE id=?", aid, manifest, row["id"])
        s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", row["expires_at"], aid)


def finalize(s, owner, row, notes):
    require(row["aid"], 409, "upload_incomplete")
    if row["finalized"]:
        result = s.db.one(VERSIONS + " AND v.aid=?", s.now(), row["aid"])
        require(result, 404, "skill_version_not_found")
        require(result["notes"] == notes, 409, "idempotency_conflict")
        return version(result)
    manifest = json.loads(row["manifest"])
    name = manifest.get("bundleName") or manifest["name"]
    package, vid = manifest["packageId"], manifest["versionId"]
    existing = s.db.one(VERSIONS + " AND v.owner=? AND v.package=? AND v.version=?", s.now(), owner, package, vid)
    if existing:
        require(existing["sha256"] == row["sha"] and existing["notes"] == notes, 409, "skill_version_conflict")
        sh.retire(s, row["aid"])
        s.db.run("UPDATE ide_uploads SET aid=?,finalized=1,manifest=NULL WHERE id=?", existing["aid"], row["id"])
        return version(existing)
    collision = s.db.one(VERSIONS + """ AND v.owner=? AND ((v.name=? AND v.package!=?)
                        OR (v.package=? AND v.name!=?))""", s.now(), owner, name, package, package, name)
    require(not collision, 409, "skill_package_name_taken")
    now = s.now()
    s.db.run("""DELETE FROM ide_versions WHERE owner=? AND package=? AND version=? AND aid IN
                (SELECT id FROM attachments WHERE expires_at<=?)""", owner, package, vid, now)
    s.db.run("""INSERT INTO ide_versions(owner,package,version,name,aid,manifest,notes,created_at)
                VALUES(?,?,?,?,?,?,?,?)""", owner, package, vid, name, row["aid"], row["manifest"], notes, now)
    s.db.run("UPDATE ide_uploads SET finalized=1,manifest=NULL WHERE id=?", row["id"])
    old = s.db.all("""SELECT DISTINCT aid FROM ide_links WHERE owner=? AND target=? AND kind='skill'
                      AND pinned IS NULL AND revoked_at IS NULL AND expires_at>?""", owner, package, now)
    if old:
        s.db.run("""UPDATE ide_links SET aid=? WHERE owner=? AND target=? AND kind='skill'
                    AND pinned IS NULL AND revoked_at IS NULL AND expires_at>?""", row["aid"], owner, package, now)
        for previous in old:
            sh.protect(s, previous["aid"])
    sh.protect(s, row["aid"])
    record = s.db.one(VERSIONS + " AND v.aid=?", s.now(), row["aid"])
    require(record, 410, "upload_expired")
    return version(record)


def grant(s, base, row, data, link=""):
    allowed = {"installTarget", "versionId"} if link else {"installTarget"}
    require(data.keys() <= allowed and data.get("installTarget", "local") in ("local", "remote"))
    require(data.get("versionId", row["version"]) == row["version"], 409, "skill_version_mismatch")
    # Reuse a live grant for this exact audience and file to bound unauthenticated writes.
    end = min(s.now(300), row.get("expires_at", sh.FOREVER))
    # Near link expiry even a fresh grant cannot buy another full minute.
    threshold = s.now() if end <= s.now(60) else s.now(60)
    ticket = s.db.one("SELECT * FROM ide_grants WHERE aid=? AND link=? AND expires_at>?", row["aid"], link, threshold)
    if not ticket:
        ticket = dict(token=sh.token(), expires_at=end)
        s.db.run("INSERT INTO ide_grants(token,aid,link,expires_at) VALUES(?,?,?,?)",
                 ticket["token"], row["aid"], link, end)
    url = base + "/v1/skill-downloads/" + ticket["token"]
    return dict(grant=dict(url=url, expiresAt=ticket["expires_at"]), version=version(row))


def install_page(request, row):
    language = sh.lang(request)
    label = escape(i18n.tr(language, "此内容由用户发布。"))
    caution = escape(i18n.tr(language, "技能可能包含脚本，请仅安装你信任的内容。"))
    action = escape(i18n.tr(language, "在 ROAN IDE 中安装"))
    name = escape(row["name"])
    description = escape(json.loads(row["manifest"])["description"])
    return HTMLResponse(f"""<!doctype html><html lang="{language}"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{name}</title>
<style>body{{font:16px/1.6 system-ui;color:#233246;margin:10vh auto;max-width:34rem;padding:1rem;
overflow-wrap:anywhere}}h1{{line-height:1.2}}small{{color:#52657a}}a{{display:inline-block;
padding:.7rem 1.1rem;color:white;background:#1859b2;text-decoration:none;border-radius:8px}}</style>
<small>{label}</small><h1>{name}</h1><p>{description}</p><p>{caution}</p>
<a href="roan://skills/share/{row['id']}">{action}</a></html>""", headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; "
                                   "base-uri 'none'; frame-ancestors 'none'"})


def router(s):
    r = APIRouter(route_class=sh.SharingRoute)
    member = Depends(sh.member_auth(s))

    def resolve(link):
        now = s.now()
        row = s.db.one(SHARES + " AND l.id=?", now, now, link)
        require(row, 404, "skill_share_not_found")
        return row

    def package_versions(owner, package):
        rows = s.db.all(VERSIONS + " AND v.owner=? AND v.package=? ORDER BY v.rowid DESC", s.now(), owner, package)
        require(rows, 404, "skill_package_not_found")
        return rows

    @r.post("/v1/skill-packages/uploads")
    def begin(request: Request, owner=member, data=Depends(sh.body)):
        base, key = sh.origin(s, request), sh.key(request)
        require(data.keys() == {"expectedArchiveSha256", "expectedCompressedBytes"})
        sha, size = data["expectedArchiveSha256"], data["expectedCompressedBytes"]
        require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha) and type(size) is int and size > 0)
        require(size <= min(MAX_ARCHIVE, s.attach_settings()["max_bytes"]), 413, "skill_package_compressed_size_limit")
        with s.db.conn.transaction():
            row = key and s.db.one("SELECT * FROM ide_uploads WHERE owner=? AND request_key=?", owner, key)
            if row and row["expires_at"] > s.now():
                require(row["sha"] == sha and row["size"] == size, 409, "idempotency_conflict")
                return policy(base, row)
            if row:
                s.db.run("DELETE FROM ide_uploads WHERE id=?", row["id"])
            sh.check_capacity(s, size, True)
            uid = sh.token()
            s.db.run("""INSERT INTO ide_uploads(id,owner,request_key,token,sha,size,expires_at)
                        VALUES(?,?,?,?,?,?,?)""", uid, owner, key, sh.token(), sha, size, s.now(900))
            return policy(base, pending(s, uid))

    @r.post("/v1/skill-packages/uploads/{uid}/file")
    async def file(request: Request, uid: str):
        row = pending(s, uid)
        data = await receive(request, row)
        await asyncio.to_thread(accept, s, row, data)
        return Response(status_code=204)

    @r.post("/v1/skill-packages/uploads/{uid}/finalize")
    def commit(request: Request, uid: str, owner=member, data=Depends(sh.body)):
        notes = data.get("releaseNotes", "")
        require(data.keys() <= {"releaseNotes"} and isinstance(notes, str) and len(notes) <= 8192)
        require(sh.key(request) in (None, uid), 409, "idempotency_conflict")
        with s.db.conn.transaction():
            return dict(version=finalize(s, owner, pending(s, uid, owner), notes))

    @r.get("/v1/skill-packages/by-name/{name}")
    def lookup(name: str, owner=member):
        row = s.db.one(VERSIONS + " AND v.owner=? AND v.name=?", s.now(), owner, name)
        require(row, 404, "skill_package_not_found")
        return dict(package={"id": row["package"]})

    @r.get("/v1/skill-packages/{package}")
    def get(request: Request, package: str, owner=member):
        base, now = sh.origin(s, request), s.now()
        rows = package_versions(owner, package)
        versions = [version(row) for row in rows]
        links = s.db.all(SHARES + " AND l.owner=? AND l.target=? ORDER BY l.rowid DESC", now, now, owner, package)
        shares = [details(base, row) | ({"pinnedVersionId": row["pinned"]} if row["pinned"] else {}) for row in links]
        return dict(package=dict(id=package, name=versions[0]["name"], description=versions[0]["description"],
                                 createdAt=versions[-1]["createdAt"], canManage=True, versions=versions,
                                 management=dict(shares=shares)))

    @r.post("/v1/skill-packages/{package}/shares")
    def publish(request: Request, package: str, owner=member, data=Depends(sh.body)):
        base, key = sh.origin(s, request), sh.key(request)
        require(data.keys() <= {"pinnedVersionId", "expiresAt"})
        pinned = data.get("pinnedVersionId")
        require(pinned is None or isinstance(pinned, str) and sh.IDENTIFIER.fullmatch(pinned))
        deadline = sh.expiry(s, data)
        with s.db.conn.transaction():
            old = key and s.db.one("SELECT * FROM ide_links WHERE owner=? AND kind='skill' AND request_key=?", owner, key)
            if old:
                require((old["target"], old["pinned"], old["expires_at"]) == (package, pinned, deadline),
                        409, "idempotency_conflict")
                return dict(share=share(base, resolve(old["id"])))
            rows = package_versions(owner, package)
            row = next((v for v in rows if pinned is None or v["version"] == pinned), None)
            require(row, 404, "skill_version_not_found")
            link = sh.create_link(s, "skill", owner, package, row["aid"], deadline, pinned, key)
            return dict(share=share(base, {"id": link}))

    @r.get("/v1/skill-shares")
    def listing(request: Request, owner=member):
        base, now = sh.origin(s, request), s.now()
        rows = s.db.all(SHARES + " AND l.owner=? ORDER BY l.rowid DESC", now, now, owner)
        return dict(shares=[details(base, row) | dict(packageId=row["package"], name=row["name"],
                          description=json.loads(row["manifest"])["description"]) for row in rows])

    @r.delete("/v1/skill-shares/{link}")
    def cancel(link: str, owner=member):
        with s.db.conn.transaction():
            row = resolve(link)
            require(row["owner"] == owner, 404, "skill_share_not_found")
            sh.revoke(s, row)
        return Response(status_code=204)

    @r.delete("/v1/skill-packages/{package}")
    def remove(package: str, owner=member):
        with s.db.conn.transaction():
            rows = package_versions(owner, package)
            s.db.run("""UPDATE ide_links SET revoked_at=? WHERE kind='skill' AND target=?
                        AND owner=? AND revoked_at IS NULL""", s.now(), package, owner)
            s.db.run("DELETE FROM ide_versions WHERE owner=? AND package=?", owner, package)
            sh.retire_files(s, [row["aid"] for row in rows])
        return Response(status_code=204)

    @r.get("/skills/share/{link}")
    def page(request: Request, link: str):
        return install_page(request, resolve(link))

    @r.get("/v1/skill-shares/{link}")
    def inspect(link: str):
        return dict(share=dict(id=link, version=version(resolve(link))))

    @r.post("/v1/skill-shares/{link}/download-grants")
    def public_grant(request: Request, link: str, data=Depends(sh.body)):
        with s.db.conn.transaction():
            return grant(s, sh.origin(s, request), resolve(link), data, link)

    @r.post("/v1/skill-packages/{package}/versions/{vid}/download-grants")
    def private_grant(request: Request, package: str, vid: str, owner=member, data=Depends(sh.body)):
        with s.db.conn.transaction():
            row = s.db.one(VERSIONS + " AND v.owner=? AND v.package=? AND v.version=?", s.now(), owner, package, vid)
            require(row, 404, "skill_version_not_found")
            return grant(s, sh.origin(s, request), row, data)

    @r.get("/v1/skill-downloads/{ticket}")
    def download(ticket: str):
        def authorized():
            now = s.now()
            row = s.db.one("""SELECT g.aid FROM ide_grants g JOIN ide_versions v ON v.aid=g.aid
                              JOIN members m ON m.instance_id=v.owner JOIN attachments f ON f.id=g.aid
                              WHERE g.token=? AND g.expires_at>? AND f.status='ready' AND f.expires_at>?
                              AND (g.link='' OR EXISTS(SELECT 1 FROM ide_links l WHERE l.id=g.link
                              AND l.aid=g.aid AND l.revoked_at IS NULL AND l.expires_at>?))""", ticket, now, now, now)
            require(row, 404, "grant_not_found")
            return row["aid"]
        data = sh.read(s, authorized())
        authorized()  # Recheck after blocking storage I/O.
        return Response(data, media_type=sh.SKILL_TYPE, headers={
            "Content-Disposition": 'attachment; filename="package.tar.gz"', "Content-Security-Policy": "sandbox"})

    return r
