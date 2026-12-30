"""Rescue area: files a worker still holds that the task's formal outputs no longer accept.

The task may have moved to another machine, been retried, continued under another id or deleted. As long as the
machine itself is genuine, its copy is stored beside the task, one batch per task, machine and moment. Nothing here
touches the task: not its status, result, receipts, billing or formal outputs. A file counts as saved only after the
stored bytes were read back and hashed; the worker deletes its own copy on that receipt alone."""
import hashlib
import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as Pending
from datetime import datetime, timezone
from pathlib import PurePath
from typing import Optional

from fastapi import HTTPException
from pydantic import Field

from server import attach, attachment_relay, attachment_store, folder_backfill, project_roles, task_deletion, task_status

SCHEMA = """
CREATE TABLE IF NOT EXISTS rescue_batches(
 id TEXT PRIMARY KEY, ticket TEXT UNIQUE, task_id TEXT NOT NULL, project TEXT, deleted INTEGER NOT NULL DEFAULT 0,
 worker TEXT NOT NULL, machine TEXT NOT NULL, enrollment INTEGER, enrolled TEXT, workdir TEXT NOT NULL,
 started TEXT NOT NULL, renewed TEXT NOT NULL, done TEXT);
CREATE INDEX IF NOT EXISTS rescue_batches_task ON rescue_batches(task_id,worker);
CREATE TABLE IF NOT EXISTS rescue_files(
 id TEXT PRIMARY KEY, batch TEXT NOT NULL, task_id TEXT NOT NULL, worker TEXT NOT NULL, original TEXT NOT NULL,
 name TEXT NOT NULL, size INTEGER NOT NULL, mime TEXT NOT NULL, sha256 TEXT NOT NULL, key TEXT NOT NULL,
 store TEXT NOT NULL DEFAULT 'origin', upload_id TEXT, chunk_bytes INTEGER, parts TEXT NOT NULL DEFAULT '{}',
 tree TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL, ready_at TEXT, expires_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS rescue_files_task ON rescue_files(task_id,worker,status);
CREATE INDEX IF NOT EXISTS rescue_files_batch ON rescue_files(batch);
CREATE INDEX IF NOT EXISTS rescue_files_expiry ON rescue_files(expires_at);
"""
TICKET = 3 * 86400          # one authorization; a renewal checks everything again
BATCH = 1 << 30             # bytes per receipt; more than this goes in several batches
READBACK = 25               # seconds a request waits for the hash. The worker's own read timeout is 40
_checking, _lock = {}, threading.Lock()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rescue-check")


class Claim(folder_backfill.KeptRequest):
    project: Optional[str] = Field(None, max_length=200)    # the project the worker recorded for this copy


def denied(reason):
    raise HTTPException(409, {"error_code": "DELIVERY_NOT_AVAILABLE", "reason_code": reason})


def _declared(body):
    """The project this copy belongs to, by the worker's own record and by its directory."""
    parts = PurePath(body.workdir).parts
    place = parts[-2] if len(parts) >= 3 and parts[-3] == "projects" else None
    return {p.casefold() for p in (body.project, place) if p}


def _genuine(db, wid, principal):
    """The worker row behind a current, unrevoked enrollment."""
    row = principal and db.one("""SELECT w.id,w.host FROM workers w JOIN worker_tokens k ON k.worker_id=w.id
        WHERE w.id=? AND k.rowid=? AND k.created_at=? AND k.revoked_at IS NULL
        AND NOT EXISTS(SELECT 1 FROM removed_workers WHERE worker_id=w.id)""", wid, *principal)
    if not row:
        denied("RESCUE_MACHINE")
    return row


def admit(app, tid, body, principal):
    """-> (project, deleted). Refuses unknown machines, unknown tasks and files of another project."""
    db, wid = app.db, body.worker_id
    worker = _genuine(db, wid, principal)
    if PurePath(body.workdir).name.split("-retry-")[0] != tid and body.leased_at is None:
        denied("RESCUE_PROJECT")        # a directory that is another task's
    t = db.one("SELECT * FROM tasks WHERE id=?", tid)
    explicit = False
    if t:
        if t["status"] not in app.TERMINAL and t["worker_id"] == wid:
            denied("RESCUE_NOT_YET")    # still this machine's own work: the formal outputs come first
        project = app.task_project(t)
        proven = (tid in task_status.leased_tasks(db, wid, [tid])
                  or tid in task_status.legacy_tasks(db, worker["host"], [tid]))
        explicit = bool(t["pin_worker"] or t["psession"] or t["prefer_worker"] == wid)
        actor = t["pool_actor"]
    elif task_deletion.deleted(db, tid):
        used = db.one("SELECT project,worker_id FROM deleted_usage WHERE id=?", tid)
        left = db.all("SELECT worker_id,manifest FROM task_worker_cleanup WHERE task_id=?", tid)
        project = app.task_project(used) if used else next(
            (p for r in left if (p := (app._json_obj(r["manifest"]) or {}).get("project"))), None)
        proven = wid in {r["worker_id"] for r in left} | ({used["worker_id"]} if used else set())
        actor = None
    else:
        denied("RESCUE_TASK_UNKNOWN")
    said = _declared(body)
    if said and (project is None or said != {project.casefold()}):
        denied("RESCUE_PROJECT")
    if not proven:
        # Nothing here says this machine ever ran the task: then its own record has to name the same project,
        # and the machine must be one this task could have run on.
        if not said or app.site_plan.block(db, worker["host"]) or not app.pool_allowed(
                app.pool_policy(worker["host"]), actor, explicit):
            denied("RESCUE_PROJECT")
    return project, not t


def _delivered(app, tid):
    """-> (hashes, folder digests) of what a succeeded task's formal outputs already hold. The same content needs no
    second copy, whatever its name. A task that failed or was cancelled has no result to rely on: all of it is stored."""
    t = app.db.one("SELECT * FROM tasks WHERE id=? AND status='succeeded'", tid)
    if not t:
        return [], []
    known = {row["sha256"] for row in app.db.all("""SELECT sha256 FROM attachments WHERE task_id=? AND role='output'
        AND status='ready' AND ready_at IS NOT NULL AND expires_at>?""", tid, app.now(86400))}
    trees = app.continuation.result(t).get("folder_hashes") or {}
    return sorted(known), sorted({tree for sha, tree in trees.items() if sha in known})


def claim(app, tid, body, principal):
    db = app.db
    with db.conn.transaction():
        project, gone = admit(app, tid, body, principal)
        ticket, stamp = "r" + uuid.uuid4().hex, app.now()
        open_ = db.one("""SELECT id FROM rescue_batches WHERE task_id=? AND worker=? AND workdir=? AND done IS NULL
                          ORDER BY started DESC LIMIT 1""", tid, body.worker_id, body.workdir)
        if open_:       # an interrupted transfer goes on in the same batch
            db.run("UPDATE rescue_batches SET ticket=?,project=?,deleted=?,enrollment=?,enrolled=?,renewed=? WHERE id=?",
                   ticket, project, int(gone), *principal, stamp, open_["id"])
        else:
            db.run("""INSERT INTO rescue_batches(id,ticket,task_id,project,deleted,worker,machine,enrollment,enrolled,
                      workdir,started,renewed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", "b_" + uuid.uuid4().hex[:16], ticket,
                   tid, project, int(gone), body.worker_id, app.machine_label(body.worker_id), *principal,
                   body.workdir, stamp, stamp)
        ready, trees = {}, {}
        for row in db.all("""SELECT original,sha256,tree FROM rescue_files WHERE task_id=? AND worker=?
                             AND status='ready' AND expires_at>?""", tid, body.worker_id, app.now(86400)):
            ready.setdefault(row["original"], []).append(row["sha256"])
            if row["tree"]:
                trees[row["sha256"]] = row["tree"]
        formal, formal_trees = _delivered(app, tid)
    most = app.attach_settings()["max_bytes"]
    return dict(ticket=ticket, limit=most, ready_hashes=ready, folder_hashes=trees, formal_hashes=formal,
                formal_trees=formal_trees, batch_files=20, batch_bytes=min(most, BATCH), resume_parts=True)


def _batch(app, tid, ticket, body, principal):
    row = app.db.one("SELECT * FROM rescue_batches WHERE ticket=? AND task_id=? AND done IS NULL", ticket, tid)
    if not row or row["renewed"] < app.now(-TICKET):
        denied("KEPT_TICKET_EXPIRED")
    if not principal or (row["worker"], row["enrollment"], row["enrolled"]) != (body.worker_id, *principal):
        denied("RESCUE_MACHINE")
    _genuine(app.db, body.worker_id, principal)
    return row


def _file(app, tid, ticket, aid, body, principal):
    batch = _batch(app, tid, ticket, body, principal)
    row = app.db.one("SELECT * FROM rescue_files WHERE id=? AND batch=?", aid, batch["id"])
    if not row:
        denied("KEPT_ATTACHMENT_MISMATCH")
    if row["upload_id"] and row["chunk_bytes"]:
        row["part_count"] = max(1, -(-row["size"] // row["chunk_bytes"]))
    return row


def _view(row):
    return {k: row[k] for k in ("id", "name", "size", "mime", "sha256", "status", "created_at", "ready_at",
                                "expires_at")}


def begin(app, tid, ticket, body, principal):
    db, st = app.db, app.attach_settings()
    batch = _batch(app, tid, ticket, body, principal)
    sha = (body.sha256 or "").lower()
    if not re.fullmatch(app.SHA_RE, sha):
        raise HTTPException(400, {"error_code": "BAD_SHA256"})
    if not 0 <= body.size <= st["max_bytes"] or attach.parts_for(body.size) > attach.MAX_PARTS:
        raise HTTPException(413, {"error_code": "TOO_LARGE"})
    name = attach.safe_name(body.name)
    mime = (body.mime or "").strip()[:100]
    if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime):
        mime = "application/octet-stream"
    old = db.one("""SELECT * FROM rescue_files WHERE batch=? AND original=? AND size=? AND sha256=? AND expires_at>?
                    ORDER BY created_at DESC LIMIT 1""", batch["id"], body.name, body.size, sha, app.now(3600))
    if old and old["status"] != "uploading":
        return _view(_checked(app, old)) | {"upload": {"ready": True}}
    s3 = app.storage()
    relay = isinstance(s3, attachment_relay.Client)
    if old and not relay and attachment_store.home(old) != attachment_store.place(s3):
        # The parts sent so far are on the storage no longer in use; they never mix with new ones.
        with db.conn.transaction():
            attachment_store.leave(app, attachment_store.home(old), old["key"], old["upload_id"])
            db.run("DELETE FROM rescue_files WHERE id=?", old["id"])
        old = None
    ttl = app.remaining_ttl(old, app.UPLOAD_URL_TTL) if old else app.UPLOAD_URL_TTL
    if old:
        app.check_object(old)
        aid, key, step, upload_id = old["id"], old["key"], old["chunk_bytes"], old["upload_id"]
    else:
        aid = "a_" + uuid.uuid4().hex[:16]
        key = app.attachment_key(tid, aid, name)
        step = attach.PART_SIZE if relay else min(attach.PART_SIZE, max(8 << 20, -(-body.size // attach.MAX_PARTS)))
        upload_id = None
    count = max(1, -(-body.size // step))
    expiry, sent = app.now(st["ttl_days"] * 86400), json.loads(old["parts"]) if old else {}
    if relay:
        plan = app.relay_call(s3, "begin", dict(task_id=tid, id=aid, name=name), size=body.size, sha=sha, mime=mime)
        end = datetime.fromtimestamp(plan.pop("deadline"), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        expiry, upload_id = min(expiry, end), "relay" if plan.get("multipart") else None
        step = plan.get("part_size") or step
        if plan.pop("restarted", None) and old:
            db.run("UPDATE rescue_files SET parts='{}' WHERE id=?", aid)
            sent = {}
    elif count > 1:
        upload_id = upload_id or app.s3call(s3.start_multipart, key, mime)
        plan = {"multipart": True, "part_size": step, "parts": count, "expires_in": ttl}
    else:
        plan = {"method": "PUT", "url": s3.presign("PUT", key, ttl), "headers": {"Content-Type": mime},
                "expires_in": ttl}
    if not old:
        db.run("""INSERT INTO rescue_files(id,batch,task_id,worker,original,name,size,mime,sha256,key,store,upload_id,
                  chunk_bytes,status,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'uploading',?,?)""",
               aid, batch["id"], tid, body.worker_id, body.name, name, body.size, mime, sha, key,
               attachment_store.place(s3), upload_id, step, app.now(), expiry)
    row = db.one("SELECT * FROM rescue_files WHERE id=?", aid)
    return _view(row) | {"upload": plan | {"received": sent}}


def parts(app, tid, ticket, aid, body, principal):
    row = _file(app, tid, ticket, aid, body, principal)
    if row["status"] != "uploading":
        raise HTTPException(409, {"error_code": "NOT_UPLOADING", "status": row["status"]})
    return app.part_urls(row, body.numbers)


def received(app, tid, ticket, aid, body, principal):
    row = _file(app, tid, ticket, aid, body, principal)
    if not row["upload_id"] or body.n > row.get("part_count", 0):
        denied("KEPT_PART_MISMATCH")
    app.db.run("UPDATE rescue_files SET parts=json_set(parts,?,?) WHERE id=?", f'$."{body.n}"', body.etag, aid)
    return {"ok": True}


def complete(app, tid, ticket, aid, body, principal):
    row = _file(app, tid, ticket, aid, body, principal)
    if row["status"] == "uploading":
        _assemble(app, row, body.parts)
    return _view(_checked(app, app.db.one("SELECT * FROM rescue_files WHERE id=?", aid)))


def _assemble(app, row, sent):
    app.check_object(row)
    if attachment_store.unreachable(app, row):
        raise attachment_store.restart_error()
    s3, got = app.stored_at(row), []
    if row["upload_id"]:
        try:
            got = [(int(p["n"]), str(p["etag"])) for p in sent or []]
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, {"error_code": "BAD_PARTS"}) from None
        if sorted(n for n, _ in got) != list(range(1, row["part_count"] + 1)):
            raise HTTPException(400, {"error_code": "BAD_PARTS"})
    if isinstance(s3, attachment_relay.Client):
        size = app.relay_call(s3, "finish", row, parts=got)["size"]
    else:
        if row["upload_id"]:
            try:
                s3.complete_multipart(row["key"], row["upload_id"], got)
            except attach.StorageError as exc:
                # The answer to an earlier try may have been lost after the object was already put together.
                if app.s3call(s3.head_size, row["key"]) != row["size"]:
                    app.s3call(app._raise, exc)
        size = app.s3call(s3.head_size, row["key"])
    if size != row["size"]:
        raise HTTPException(409, {"error_code": "NOT_UPLOADED" if size is None else "SIZE_MISMATCH"})
    app.db.run("UPDATE rescue_files SET status='stored',upload_id=NULL,parts='{}' WHERE id=? AND status='uploading'",
               row["id"])


def _readback(app, row):
    """The whole object, as it can be downloaded later, against the hash the worker announced."""
    digest = hashlib.sha256()
    stream, response = app.open_stored(row)
    try:
        for chunk in response.iter_bytes(1 << 20):
            digest.update(chunk)
    finally:
        stream.__exit__(None, None, None)
    if digest.hexdigest() != row["sha256"]:
        _drop(app, row)
        raise HTTPException(409, {"error_code": "RESCUE_READBACK", "error_msg": "云端读回的内容与原文件不一致"})
    app.db.run("UPDATE rescue_files SET status='ready',ready_at=? WHERE id=? AND status='stored'", app.now(), row["id"])


def _checked(app, row):
    """The row once its bytes were read back. A big file takes longer than one request: 503 until then, and the
    worker asks again. The check runs once however often it asks."""
    if row and row["status"] == "stored":
        with _lock:
            job = _checking.get(row["id"])
            if job is None:
                job = _checking[row["id"]] = _pool.submit(_readback, app, row)
        try:
            job.result(READBACK)
        except Pending:
            if not job.done():
                raise HTTPException(503, {"error_code": "VERIFYING"}, headers={"Retry-After": "5"}) from None
            raise
        except app.OutputDownloadError as exc:
            raise HTTPException(503 if exc.status >= 500 else 409, exc.detail) from None
        except attach.StorageError as exc:
            raise HTTPException(503, {"error_code": exc.code}) from None
        finally:
            if job.done():
                with _lock:
                    if _checking.get(row["id"]) is job:
                        del _checking[row["id"]]
        row = app.db.one("SELECT * FROM rescue_files WHERE id=?", row["id"])
    if not row or row["status"] != "ready":     # the task was deleted, or the copy was not the same
        raise HTTPException(404, {"error_code": "NOT_FOUND"})
    return row


def finish(app, tid, ticket, body, principal):
    db = app.db
    with db.conn.transaction():
        batch = _batch(app, tid, ticket, body, principal)
        ready = {r["id"]: r["sha256"] for r in db.all(
            "SELECT id,sha256 FROM rescue_files WHERE batch=? AND status='ready' AND expires_at>?",
            batch["id"], app.now())}
        if not set(body.uploaded_ids) <= ready.keys():
            denied("KEPT_RECEIPT_MISMATCH")
        for aid in body.uploaded_ids:
            tree = body.folder_hashes.get(ready[aid], "")
            if re.fullmatch(app.SHA_RE, tree):
                db.run("UPDATE rescue_files SET tree=? WHERE id=?", tree, aid)
        if not body.more:
            if db.one("SELECT 1 FROM rescue_files WHERE batch=?", batch["id"]):
                db.run("UPDATE rescue_batches SET done=? WHERE id=?", app.now(), batch["id"])
            else:       # everything had arrived in an earlier batch
                db.run("DELETE FROM rescue_batches WHERE id=?", batch["id"])
    return {"ok": True, "complete": not (body.more or body.missing)}


# ---- reading: administrators and the project's lead

def _manages(app, user, project):
    if not user or user.get("via") == "worker":
        return False
    allow = app.allowed_projects(user)
    if allow is not None and project not in allow:
        return False
    return app._admin_role(user) or bool(user.get("via") == "session" and user.get("email")
                                         and project in project_roles.lead_projects(app.db, user["email"]))


def batches(app, tid):
    out = {}
    for r in app.db.all("""SELECT f.*,b.machine,b.started,b.deleted FROM rescue_files f JOIN rescue_batches b ON b.id=f.batch
                           WHERE f.task_id=? AND f.status='ready' AND f.expires_at>?
                           ORDER BY b.started DESC,f.name""", tid, app.now()):
        group = out.setdefault(r["batch"], dict(id=r["batch"], machine=r["machine"], saved_at=r["started"],
                                                deleted=bool(r["deleted"]), files=[]))
        group["files"].append({k: r[k] for k in ("id", "name", "size", "sha256", "ready_at", "expires_at")})
    return list(out.values())


def of_task(app, t, user):
    """For the task's detail: None when there is nothing, or nothing for this reader."""
    if t.get("redacted") or not app.db.one("SELECT 1 FROM rescue_files WHERE task_id=? LIMIT 1", t["id"]):
        return None
    return batches(app, t["id"]) or None if _manages(app, user, app.task_project(t)) else None


def authorize(app, tid, user):
    """The task's own visibility rule first; a deleted task is judged by the project its files were stored for."""
    t = app.db.one("SELECT 1 FROM tasks WHERE id=?", tid)
    if t:
        project = app.task_project(app.get_task(tid, user))
    else:
        row = app.db.one("SELECT project FROM rescue_batches WHERE task_id=? ORDER BY started DESC LIMIT 1", tid)
        if not row or not task_deletion.deleted(app.db, tid):
            raise HTTPException(404, {"error_code": "NOT_FOUND"})
        project = row["project"]
    if not _manages(app, user, project):
        raise HTTPException(404 if not t else 403, {"error_code": "NOT_FOUND" if not t else "ADMIN_ONLY",
                                                    "error_msg": "仅管理员或项目负责人可操作"})
    return not t


def listing(app, tid, user):
    gone = authorize(app, tid, user)
    return {"task_id": tid, "deleted": gone, "batches": batches(app, tid)}


def readable(app, tid, aid, user):
    authorize(app, tid, user)
    row = app.db.one("SELECT * FROM rescue_files WHERE id=? AND task_id=? AND status='ready'", aid, tid)
    if not row or row["expires_at"] <= app.now():
        raise HTTPException(404, {"error_code": "NOT_FOUND", "error_msg": "文件不存在或已过期"})
    return row


def orphans(app):
    """Saved files of tasks that no longer exist: there is no task detail to find them in."""
    return app.db.all("""SELECT f.task_id,b.project,COUNT(*) files,SUM(f.size) bytes,MAX(f.ready_at) saved_at
        FROM rescue_files f JOIN rescue_batches b ON b.id=f.batch JOIN task_deletions d ON d.task_id=f.task_id
        WHERE f.status='ready' AND f.expires_at>? GROUP BY f.task_id,b.project ORDER BY saved_at DESC LIMIT 200""", app.now())


# ---- removal

def _drop(app, row):
    app.check_object(row)
    s3 = app.storage()
    if isinstance(s3, attachment_relay.Client):
        app.relay_call(s3, "drop", row)
    elif attachment_store.home(row) != attachment_store.place(s3):
        attachment_store.leave(app, attachment_store.home(row), row["key"], row["upload_id"])
    else:
        if row["upload_id"]:
            app.s3call(s3.abort_multipart, row["key"], row["upload_id"])
        app.s3call(s3.delete, row["key"])
    app.db.run("DELETE FROM rescue_files WHERE id=?", row["id"])


def reap(app):
    for row in app.db.all("SELECT * FROM rescue_files WHERE expires_at<? LIMIT 200", app.now()):
        try:
            _drop(app, row)
        except HTTPException as exc:
            print(f"rescue reaper: {row['id']} not deleted ({(exc.detail or {}).get('error_code')})", flush=True)
            if exc.detail.get("error_code") != "STORAGE_SCOPE":
                break
    app.db.run("""DELETE FROM rescue_batches WHERE renewed<? AND NOT EXISTS(
                  SELECT 1 FROM rescue_files WHERE batch=rescue_batches.id)""", app.now(-TICKET))


def forget(db, tid, stamp):
    """The task is being deleted: its saved files go with it, through the same queue as its attachments."""
    db.run("""INSERT OR IGNORE INTO task_file_cleanup(id,task_id,name,key,upload_id,due,store)
              SELECT id,task_id,name,key,upload_id,?,store FROM rescue_files WHERE task_id=?""", stamp, tid)
    db.run("DELETE FROM rescue_files WHERE task_id=?", tid)
    db.run("DELETE FROM rescue_batches WHERE task_id=?", tid)
