"""2026-12-23 (示例工位): unpushed work with no remote to go to. Before the worker deletes such a task directory it sends the
work as a git bundle, an output file of that finished task, over the ordinary output storage. The order's state, its
result and its receipts stay as they are; until the file has been read back whole it is no output (role "rescue")."""
import re
from typing import Optional

from fastapi import HTTPException

import httpx

from common import workspace
from server import attach, output_refs, task_status, worker_access

MAX_BYTES = 200 << 20
ROLE = "rescue"      # an upload under way: neither an output (which would hold the directory) nor an input


def owned(app, tid: str, worker_id: str) -> dict:
    """A finished run with a lease for this worker, including an earlier attempt."""
    worker = app.require_worker(worker_id)
    t = app.db.one("SELECT * FROM tasks WHERE id=?", tid)
    if not t or t["kind"] != "run" or t["status"] not in app.TERMINAL:
        raise HTTPException(409, {"error_code": "NOT_YOUR_TASK"})
    if tid not in task_status.leased_tasks(app.db, worker_id, [tid]):
        if (not worker_access.auditing() or tid not in task_status.legacy_tasks(app.db, worker["host"], [tid])
                or not worker_access.observe("M8", 409, "NOT_YOUR_TASK", task=t)):
            raise HTTPException(409, {"error_code": "NOT_YOUR_TASK"})
    return t


def named(tid: str, name: str) -> bool:
    return bool(re.fullmatch(rf"未推送改动-{re.escape(tid)}(?:-retry-[0-9]{{1,6}})?"
                             rf"(?:(?:-[0-9]{{1,2}})?\.bundle|-r[0-9a-f]{{16}}(?:-p[0-9]{{6}})?\.(?:bundle|tar))", name))


def checked_view(app, row):
    """Only a streamed GET can attest to the digest. HEAD and the submitted checksum are insufficient."""
    view = app.attach_view(row)
    if not re.search(r"-r[0-9a-f]{16}(?:-p[0-9]{6})?\.", row["name"]):
        return view  # legacy clients use the original size-only protocol
    app.check_object(row)
    try:
        for _ in output_refs.chunks(output_refs.source(app, row), row):
            pass  # verifies both length and SHA-256 at EOF, also for relay storage
    except (HTTPException, OSError, httpx.HTTPError, attach.StorageError):
        raise HTTPException(409, {"error_code": "RESCUE_READBACK_FAILED"}) from None
    return dict(view, readback=True)


def begin(app, tid: str, body) -> dict:
    """-> the file's view with how to upload it, or without "upload" when the server has these very bytes."""
    owned(app, tid, body.worker_id)
    if not named(tid, body.name):
        raise HTTPException(400, {"error_code": "BAD_NAME"})
    if not 0 < body.size <= MAX_BYTES:
        raise HTTPException(413, {"error_code": "TOO_LARGE", "error_msg": f"max {MAX_BYTES >> 20} MB"})
    same = app.db.one("""SELECT * FROM attachments WHERE task_id=? AND role IN ('output','workspace_out') AND status='ready' AND name=?
                         AND size=? AND sha256=? AND expires_at>? ORDER BY ready_at DESC LIMIT 1""", tid, body.name, body.size,
                      (body.sha256 or "").lower(), app.now(86400))
    if same:
        try:
            return checked_view(app, same)
        except HTTPException as exc:
            # A stale receipt must not make every subsequent retry reuse a broken object.
            if exc.detail != {"error_code": "RESCUE_READBACK_FAILED"}:
                raise
    for old in app.db.all("""SELECT * FROM attachments WHERE task_id=? AND role=? AND name=? AND status IN ('uploading','ready')
                             AND created_by=?""", tid, ROLE, body.name, body.worker_id):
        app.drop_attachment(old)
    return app.new_attachment(tid, ROLE, body, body.worker_id)


def upload(app, tid: str, aid: str, worker_id: str) -> Optional[dict]:
    task = owned(app, tid, worker_id)
    row = app.db.one("SELECT * FROM attachments WHERE id=? AND task_id=?", aid, tid)
    if (not row or row["role"] not in (ROLE, "output", workspace.OUT_ROLE) or not named(tid, row["name"])
            or (row["created_by"] != worker_id and not worker_access.observe("M8", 404, "NOT_FOUND", task=task))):
        raise HTTPException(404, {"error_code": "NOT_FOUND"})
    return row


def complete(app, tid: str, aid: str, body) -> dict:
    """The stored size is read back (finish_upload); only then is the file one of the task's outputs."""
    row = upload(app, tid, aid, body.worker_id)
    if row["status"] != "ready":
        app.finish_upload(app.uploading(aid, tid), body.parts)
    row = app.db.one("SELECT * FROM attachments WHERE id=?", aid)
    view = checked_view(app, row)
    # A ROAN IDE local project is its submitter's alone: kept as long, but no output the other members see.
    private = app.db.one("SELECT 1 FROM tasks WHERE id=? AND workspace_spec IS NOT NULL", tid)
    changed = app.db.run("UPDATE attachments SET role=? WHERE id=? AND role=? AND status='ready'",
                         workspace.OUT_ROLE if private else "output", aid, ROLE)
    if changed.rowcount:
        app.db.event(tid, "attachment", {"rescued": row["name"], "size": row["size"]})
    return dict(app.attach_view(app.db.one("SELECT * FROM attachments WHERE id=?", aid)),
                readback=view.get("readback", False))
