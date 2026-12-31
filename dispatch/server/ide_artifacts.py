"""Private artifact library and revocable public previews."""
import base64
import hashlib
import json
import re
import secrets
from html import escape

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse

from server import i18n, ide_sharing as sh
from server.ide_sharing import require

PAGE = 50
SELECT = """SELECT a.*, f.size, f.expires_at, l.id link, l.expires_at deadline
            FROM ide_artifacts a JOIN attachments f ON f.id=a.aid
            LEFT JOIN ide_links l ON l.aid=a.aid AND l.revoked_at IS NULL AND l.expires_at>?
            WHERE f.role='ide' AND f.status='ready' AND f.expires_at>? AND a.owner=?"""
CSP = ("sandbox; default-src 'none'; frame-src data:; img-src data:; style-src 'unsafe-inline'; "
       "connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'")


def item(base, row):
    meta = dict(version=1, slug=row["slug"], title=row["title"], originalFileName=row["filename"],
                sourceContentType=row["mime"], renderedContentType="text/html", byteSize=row["size"],
                createdAt=row["created_at"], updatedAt=row["updated_at"], deletedAt=None,
                expiresAt=row["deadline"] or row["expires_at"])
    return dict(artifact=meta, shareUrl=base + "/a/" + row["link"] if row["link"] else "")


def title(data):
    value = data.get("title")
    require(value is None or isinstance(value, str) and len(value) <= 512 and not re.search(r"[\x00-\x1f]", value))
    return (value or "").strip() or None


def validate(data, create=False):
    allowed = {"content", "contentType", "fileName", "title"}
    if create:
        allowed.update(("public", "expiresAt"))
    require(data.keys() <= allowed)
    name = data.get("fileName")
    require(isinstance(name, str) and 0 < len(name.encode()) <= 255 and name.strip() and
            name not in (".", "..") and not re.search(r"[/\\\x00-\x1f]", name))
    require(data.get("contentType") in ("text/html", "text/markdown"), 415, "unsupported_media_type")
    content = data.get("content")
    require(isinstance(content, str) and "\0" not in content)
    raw = content.encode()
    require(len(raw) <= 10 * sh.MIB, 413, "artifact_too_large")
    return raw, title(data)


def public_options(s, data):
    require(isinstance(data.get("public", False), bool))
    require("expiresAt" not in data or data.get("public"))
    return sh.expiry(s, data)


def markdown(source):
    """Static headings, paragraphs, lists and fenced code. Never interpret embedded HTML."""
    lines = ['<style>body{font:16px/1.65 system-ui;margin:2rem auto;padding:0 1rem;max-width:54rem;'
             'overflow-wrap:anywhere}pre{white-space:pre-wrap;background:#f3f5f7;padding:1rem}</style>']
    code = False
    for line in source.splitlines():
        if line.startswith("```"):
            lines.append("</pre>" if code else "<pre>")
            code = not code
        elif code:
            lines.append(escape(line))
        elif heading := re.match(r"^(#{1,6}) (.*)", line):
            n = len(heading[1])
            lines.append(f"<h{n}>{escape(heading[2])}</h{n}>")
        elif line.startswith(("- ", "* ")):
            lines.append(f"<li>{escape(line[2:])}</li>")
        elif line:
            lines.append(f"<p>{escape(line)}</p>")
    return "\n".join(lines).encode()


def preview(request, row, raw):
    language = sh.lang(request)
    label = escape(i18n.tr(language, "此内容由用户发布。"))
    name = escape(row["title"] or row["filename"])
    if row["mime"] == "text/markdown":
        raw = markdown(raw.decode())
    # A data document has an opaque origin. Both the response policy and the empty
    # iframe sandbox prohibit scripts, forms, popups and navigating the top window.
    encoded = base64.b64encode(raw).decode("ascii")
    return HTMLResponse(f"""<!doctype html><html lang="{language}"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{name}</title>
<style>body{{margin:0;display:flex;flex-direction:column;height:100vh;font:14px system-ui}}
header{{background:#f4f6fa;color:#253754;padding:12px 18px;border-bottom:1px solid #dde2eb}}
iframe{{border:0;width:100%;flex:1}}</style><header>{label}</header>
<iframe sandbox referrerpolicy="no-referrer" title="{name}"
src="data:text/html;charset=utf-8;base64,{encoded}"></iframe></html>""",
                        headers={"Content-Security-Policy": CSP, "X-Frame-Options": "DENY",
                                 "Cross-Origin-Opener-Policy": "same-origin"})


def router(s):
    r = APIRouter(route_class=sh.SharingRoute)
    member = Depends(sh.member_auth(s))

    def owned(owner, slug):
        now = s.now()
        row = s.db.one(SELECT + " AND a.slug=?", now, now, owner, slug)
        require(row, 404, "artifact_not_found")
        return row

    def edit(request, row, optional=False):
        value = request.headers.get("x-roan-edit-token")
        if value is not None or not optional:
            require(value and secrets.compare_digest(value.encode(), row["edit_token"].encode()),
                    403, "invalid_edit_token")

    @r.get("/v1/artifacts")
    def listing(request: Request, owner=member, cursor: str = ""):
        base, now = sh.origin(s, request), s.now()
        sql, args = SELECT, [now, now, owner]
        if cursor:
            last = s.db.one("SELECT created_at FROM ide_artifacts WHERE owner=? AND slug=?", owner, cursor)
            require(last, 400, "invalid_cursor")
            sql += " AND (a.created_at,a.slug)<(?,?)"
            args.extend((last["created_at"], cursor))
        rows = s.db.all(sql + " ORDER BY a.created_at DESC,a.slug DESC LIMIT ?", *args, PAGE + 1)
        result = dict(artifacts=[item(base, row) for row in rows[:PAGE]])
        if len(rows) > PAGE:
            result["nextCursor"] = rows[PAGE - 1]["slug"]
        return result

    @r.post("/v1/artifacts", status_code=201)
    def create(request: Request, owner=member, data=Depends(sh.body)):
        base, key = sh.origin(s, request), sh.key(request)
        raw, label = validate(data, create=True)
        deadline = public_options(s, data)
        fingerprint = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

        def replay():
            old = key and s.db.one("SELECT * FROM ide_artifacts WHERE owner=? AND request_key=?", owner, key)
            if old:
                require(old["fingerprint"] == fingerprint, 409, "idempotency_conflict")
                return item(base, owned(owner, old["slug"])) | {"editToken": old["edit_token"]}

        if previous := replay():
            return previous
        with sh.stored(s, owner, raw) as aid:
            if previous := replay():
                sh.retire(s, aid)
                return previous
            slug, secret, now = sh.token(), sh.token(), s.now()
            s.db.run("""INSERT INTO ide_artifacts(slug,owner,aid,edit_token,title,filename,mime,
                        created_at,updated_at,request_key,fingerprint) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                     slug, owner, aid, secret, label, data["fileName"], data["contentType"], now, now, key, fingerprint)
            if data.get("public"):
                sh.create_link(s, "artifact", owner, slug, aid, deadline)
            return item(base, owned(owner, slug)) | {"editToken": secret}

    @r.get("/v1/artifacts/{slug}")
    def get(request: Request, slug: str, owner=member):
        row = owned(owner, slug)
        return item(sh.origin(s, request), row) | {"content": sh.read(s, row["aid"]).decode()}

    @r.put("/v1/artifacts/{slug}")
    def update(request: Request, slug: str, owner=member, data=Depends(sh.body)):
        base = sh.origin(s, request)
        edit(request, owned(owner, slug))
        raw, label = validate(data)
        with sh.stored(s, owner, raw) as aid:
            row = owned(owner, slug)
            s.db.run("UPDATE ide_artifacts SET aid=?,title=?,filename=?,mime=?,updated_at=? WHERE slug=?",
                     aid, label if "title" in data else row["title"], data["fileName"], data["contentType"], s.now(), slug)
            if row["link"]:
                s.db.run("UPDATE ide_links SET aid=? WHERE id=?", aid, row["link"])
                sh.protect(s, aid)
            sh.retire(s, row["aid"])
            return item(base, owned(owner, slug))

    @r.patch("/v1/artifacts/{slug}")
    def patch(request: Request, slug: str, owner=member, data=Depends(sh.body)):
        base = sh.origin(s, request)
        require(data and data.keys() <= {"title", "public", "expiresAt"})
        deadline = public_options(s, data)
        with s.db.conn.transaction():
            row = owned(owner, slug)
            edit(request, row, optional=True)
            s.db.run("UPDATE ide_artifacts SET title=?,updated_at=? WHERE slug=?",
                     title(data) if "title" in data else row["title"], s.now(), slug)
            if data.get("public"):
                if not row["link"]:
                    sh.create_link(s, "artifact", owner, slug, row["aid"], deadline)
                elif "expiresAt" in data:
                    s.db.run("UPDATE ide_links SET expires_at=? WHERE id=?", deadline, row["link"])
            elif data.get("public") is False and row["link"]:
                sh.revoke(s, dict(id=row["link"], aid=row["aid"]))
            return item(base, owned(owner, slug))

    @r.delete("/v1/artifacts/{slug}")
    def delete(request: Request, slug: str, owner=member):
        with s.db.conn.transaction():
            row = owned(owner, slug)
            edit(request, row, optional=True)
            s.db.run("DELETE FROM ide_artifacts WHERE slug=?", slug)
            s.db.run("UPDATE ide_links SET revoked_at=? WHERE aid=? AND revoked_at IS NULL", s.now(), row["aid"])
            sh.retire(s, row["aid"])
        return Response(status_code=204)

    @r.get("/a/{link}")
    def view(request: Request, link: str):
        def find():
            row = s.db.one("""SELECT a.* FROM ide_links l JOIN ide_artifacts a ON a.aid=l.aid
                              JOIN members m ON m.instance_id=l.owner
                              WHERE l.kind='artifact' AND l.id=? AND l.revoked_at IS NULL AND l.expires_at>?""",
                           link, s.now())
            require(row, 404, "artifact_not_found")
            return row
        row = find()
        result = preview(request, row, sh.read(s, row["aid"]))
        require(find()["aid"] == row["aid"], 404, "artifact_not_found")
        return result

    return r
