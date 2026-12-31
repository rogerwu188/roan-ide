"""Keep reports out of the shared task feed, notification text, and audit events."""
import asyncio
import json
import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as FormError

from server import ide_cloud as api, i18n

SCHEMA = """
CREATE TABLE IF NOT EXISTS ide_feedback(
 id TEXT PRIMARY KEY, owner TEXT, request TEXT, digest TEXT, content TEXT, created TEXT, expires TEXT,
 UNIQUE(owner,request));
CREATE INDEX IF NOT EXISTS ide_feedback_created ON ide_feedback(owner,created);
CREATE INDEX IF NOT EXISTS ide_feedback_expiry ON ide_feedback(expires);
CREATE TABLE IF NOT EXISTS ide_feedback_files(
 report TEXT, number INTEGER, name TEXT, data BLOB NOT NULL, PRIMARY KEY(report,number));
CREATE TABLE IF NOT EXISTS ide_feedback_inbox(ticket TEXT PRIMARY KEY, report TEXT, recipient TEXT);
CREATE INDEX IF NOT EXISTS ide_feedback_recipient ON ide_feedback_inbox(recipient,report);
CREATE TRIGGER IF NOT EXISTS ide_feedback_expired AFTER DELETE ON ide_feedback BEGIN
 DELETE FROM ide_feedback_files WHERE report=OLD.id;
 DELETE FROM ide_feedback_inbox WHERE report=OLD.id;
END;
"""
IMAGES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
INFO = ("appVersion", "platform", "osRelease", "arch", "githubLogin", "githubEmail")


async def read(request):
    kind = request.headers.get("content-type", "").split(";")[0].lower().strip()
    if kind == "application/json":
        return api.parse(await api.bounded(request, 128 * 1024)), []
    api.check(kind == "multipart/form-data", 415, "unsupported_media_type")
    raw = await api.bounded(request, 9 * api.MIB)

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    files, data, size, count, diagnostics = [], {}, 0, 0, False
    try:
        async with Request(request.scope, receive).form(max_files=5, max_fields=16, max_part_size=128 * 1024) as form:
            for name, value in form.multi_items():
                if not isinstance(value, UploadFile):
                    api.check(name not in data)
                    data[name] = value
                    continue
                blob = await value.read()
                api.check(0 < len(blob) <= 4 * api.MIB, 413, "request_too_large")
                if name == "diagnosticBundleFile":
                    api.check(not diagnostics and value.content_type == "application/x-ndjson")
                    diagnostics = True
                    files.append(("diagnostics.ndjson", blob))
                else:
                    api.check(name == "feedbackImage" and value.content_type in IMAGES, 415, "unsupported_media_type")
                    size += len(blob)
                    count += 1
                    api.check(count <= 4 and size <= 4 * api.MIB, 413, "request_too_large")
                    files.append((f"image-{count}.{IMAGES[value.content_type]}", blob))
    except HTTPException:
        raise
    except (ValueError, FormError):
        api.check(False)
    if diagnostics and "diagnosticBundleBytes" in data:
        api.check(data["diagnosticBundleBytes"] == str(len(dict(files)["diagnostics.ndjson"])))
    return data, files


def submit(s, who, key, data, files):
    message = api.field(data, "feedback", 65536)
    kind = data.get("submissionType", "feedback")
    api.check(kind in ("feedback", "crash"))
    api.check(not data.get("images") and not data.get("diagnosticBundle"), 415, "multipart_required")
    api.check(kind != "crash" or all(name.endswith(".ndjson") for name, _ in files))
    info = {k: api.field(data, k, 320) for k in INFO if data.get(k)}
    digest = api.sha(json.dumps([message, kind, info, [(name, api.sha(b)) for name, b in files]]).encode())
    uid = who["uid"]
    key = key or data.get("diagnosticBundleSubmissionId")
    api.check(key is None or isinstance(key, str) and re.fullmatch(r"[!-~]{1,200}", key))
    with s.db.conn.transaction():
        if key:
            prior = s.db.one("SELECT id,digest FROM ide_feedback WHERE owner=? AND request=?", uid, key)
            api.check(not prior or prior["digest"] == digest, 409, "idempotency_conflict")
        else:
            prior = s.db.one("SELECT id FROM ide_feedback WHERE owner=? AND digest=? AND created>?",
                             uid, digest, s.now(-300))
        if prior:
            return prior["id"]
        api.check(s.db.one("SELECT count(*) n FROM ide_feedback WHERE owner=? AND created>?",
                           uid, s.now(-86400))["n"] < 20, 429, "feedback_limit")
        sender = s.db.one("SELECT email FROM members WHERE instance_id=? AND project=?", uid, s.project())
        api.check(sender, 403, "member_required")
        admins = s.db.all("SELECT instance_id,email FROM members WHERE project=? AND role='admin' AND instance_id IS NOT NULL",
                          s.project())
        projects = s.active_projects()
        api.check(admins and projects, 503, "inbox_unavailable")
        project = s.DEFAULT_PROJECT if s.DEFAULT_PROJECT in projects else projects[0]
        report = api.token()
        text = sender["email"] + "\n" + " · ".join(info.values()) + "\n\n" + message
        s.db.run("INSERT INTO ide_feedback VALUES(?,?,?,?,?,?,?)", report, uid, key, digest, text, s.now(),
                 s.now(30 * 86400))
        for number, (name, blob) in enumerate(files):
            s.db.run("INSERT INTO ide_feedback_files VALUES(?,?,?,?)", report, number, name, blob)
        for admin in admins:
            lang = s.mail_language(admin["email"])
            title = i18n.tr(lang, "ROAN IDE 崩溃报告" if kind == "crash" else "ROAN IDE 用户反馈")
            notice = i18n.tr(lang, "请在管理员收件箱查看反馈。")
            ticket = s.receipts.system_ticket(s.db, s.now(), project, admin["instance_id"], title, notice, "ROAN IDE")
            s.personal_inbox.address({"id": ticket, "project": project, "target": admin["instance_id"]})
            s.db.run("INSERT INTO ide_feedback_inbox VALUES(?,?,?)", ticket, report, admin["instance_id"])
        return report


def enrich(s, rows, mid):
    """Only invoked for an authenticated admin's own inbox. Keep the placeholder on every other surface."""
    reports = {r["ticket"]: r for r in s.db.all("""SELECT i.ticket,f.id,f.content FROM ide_feedback_inbox i
        JOIN ide_feedback f ON f.id=i.report WHERE i.recipient=? AND f.expires>?
        AND i.ticket IN (SELECT value FROM json_each(?))""", mid, s.now(), json.dumps([r["id"] for r in rows]))}
    for row in rows:
        report = reports.get(row["id"])
        if report:
            row["prompt"] = report["content"]
            row["feedback_files"] = s.db.all("""SELECT number,name FROM ide_feedback_files WHERE report=?
                                             ORDER BY number""", report["id"])


def router(s):
    r = APIRouter(route_class=api.PrivateRoute)

    @r.post("/v1/feedback")
    async def feedback(request: Request, who=Depends(api.member(s))):
        data, files = await read(request)
        report = await asyncio.to_thread(submit, s, who, request.headers.get("idempotency-key"), data, files)
        return dict(ok=True, id=report, imagesDelivered=any(name.startswith("image-") for name, _ in files))

    @r.get("/v1/feedback/{ticket}/files/{number}")
    def attachment(ticket: str, number: int, who=Depends(s.admin_auth)):
        api.check(who["via"] == "session", 403, "forbidden")
        file = s.db.one("""SELECT a.name,a.data FROM ide_feedback_files a JOIN ide_feedback f ON f.id=a.report
            JOIN ide_feedback_inbox i ON i.report=f.id JOIN inbox_delivery d ON d.ticket_id=i.ticket
            WHERE i.ticket=? AND a.number=? AND i.recipient=? AND d.member_id=i.recipient AND f.expires>?""",
                        ticket, number, s.member_instance(who["email"]), s.now())
        api.check(file, 404, "attachment_not_found")
        return Response(file["data"], media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{file["name"]}"',
                                 "Content-Security-Policy": "default-src 'none'; sandbox"})
    return r
