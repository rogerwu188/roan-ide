"""Legacy folder backfill and retry of outputs kept separately by the cleanup worker."""
import json
import re
import uuid
from pathlib import PurePath

from fastapi import HTTPException
from pydantic import BaseModel, Field

from common import output_note
from common.sessions import session_dir_name
from server import attach, output_recovery

SCHEMA = """
CREATE TABLE IF NOT EXISTS folder_backfills(
 tid TEXT PRIMARY KEY, ticket TEXT UNIQUE, worker TEXT, leased TEXT, attempt INTEGER,
 enrollment INTEGER, enrolled TEXT, site TEXT, started TEXT, done TEXT, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS kept_origins(
 tid TEXT PRIMARY KEY, ticket TEXT NOT NULL, lease INTEGER NOT NULL, workdir TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kept_transfers(
 aid TEXT PRIMARY KEY, tid TEXT NOT NULL, lease INTEGER NOT NULL, original TEXT NOT NULL,
 chunk_bytes INTEGER, parts TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS kept_transfers_task ON kept_transfers(tid,lease,original);
"""
PAGE = 50
WINDOW = 3 * 86400


class Search(BaseModel):
    worker_id: str
    after: str = ""


class KeptRequest(BaseModel):
    worker_id: str
    workdir: str = Field(max_length=4096)
    # Outputs copied out when this very lease ended: they are this task's own even from a session's directory.
    leased_at: str | None = Field(None, max_length=64)
    attempt: int | None = None


class Received(BaseModel):
    worker_id: str
    n: int = Field(ge=1, le=attach.MAX_PARTS)
    etag: str = Field(pattern=r'^["a-zA-Z0-9._+/=-]{1,256}$')


class Report(BaseModel):
    more: bool = False
    worker_id: str
    missing: int = Field(ge=0, le=100000)
    reasons: list[str] = Field(default_factory=list, max_length=3)
    folder_hashes: dict[str, str] = Field(default_factory=dict, max_length=21)
    uploaded_ids: list[str] = Field(default_factory=list, max_length=21)


def denied(reason):
    # Keep the wire error code for older clients. No paths, identities or storage details.
    raise HTTPException(409, {"error_code": "DELIVERY_NOT_AVAILABLE", "reason_code": reason})


def binding(row, t, principal, site):
    """Only a superseded lease on this same enrollment and storage may be ignored."""
    if row["site"] != site:
        denied("KEPT_SITE_CHANGED")
    if ((row["worker"], row["enrollment"], row["enrolled"]) != (t["worker_id"], *principal)
            or row.get("host", t["worker_host"]) != t["worker_host"]):
        denied("KEPT_BINDING_CHANGED")
    if (row["leased"], row["attempt"]) != (t["leased_at"], t["attempt"]):
        if not row["leased"] or row["leased"] >= t["leased_at"]:
            denied("KEPT_BINDING_CHANGED")


def eligible(app, t, wid, principal, *, started=None, kept=False, handoff=False):
    def reject(reason):
        if kept:
            denied(reason)

    db, tid = app.db, t["id"]
    if t.get("local_snapshot") or t["kind"] != "run":
        return reject("KEPT_TASK_TYPE")
    if t["status"] not in app.TERMINAL or not t["finished_at"]:
        return reject("KEPT_NOT_FINISHED")
    if t["worker_id"] != wid:
        return reject("NOT_YOUR_TASK")
    if not t["leased_at"]:
        return reject("KEPT_LEASE_UNVERIFIED")
    if not principal or not db.one("""SELECT 1 FROM workers w JOIN worker_tokens k ON k.worker_id=w.id
                WHERE w.id=? AND w.host=? AND k.rowid=? AND k.created_at=? AND k.revoked_at IS NULL
                AND k.created_at<=? AND NOT EXISTS(SELECT 1 FROM removed_workers WHERE worker_id=w.id)""",
                wid, t["worker_host"], *principal, t["leased_at"]):
        return reject("KEPT_ENROLLMENT")
    if kept:
        # Pausing new leases must not block saving files from an existing, verified lease.
        explicit = bool(t.get("pin_worker") or t.get("psession") or t.get("prefer_worker") == wid)
        if (app.site_plan.block(db, t["worker_host"]) or not app.pool_allowed(
                app.pool_policy(t["worker_host"]), t.get("pool_actor"), explicit)):
            denied("KEPT_POOL_ACCESS")
    elif (not started and not app.now(-WINDOW) <= t["finished_at"] <= app.now()
          or not app.pool_candidate(t, {"id": wid, "host": t["worker_host"]})
          or db.one("SELECT 1 FROM attachments WHERE task_id=? AND role='output' AND ready_at IS NOT NULL", tid)):
        return
    lease = db.one("""SELECT e.id,e.payload,l.host FROM events e LEFT JOIN token_leases l ON l.event_id=e.id
                      WHERE e.task_id=? AND e.kind='leased' ORDER BY e.id DESC LIMIT 1""", tid)
    if not lease or not lease["host"] or lease["host"] != t["worker_host"]:
        return reject("KEPT_LEASE_UNVERIFIED")
    proof = app._json_obj(lease["payload"]) or {}
    if (proof.get("worker_id"), proof.get("attempt")) != (wid, t["attempt"]):
        return reject("KEPT_LEASE_UNVERIFIED")
    prior = db.one("SELECT * FROM delivery_runs WHERE tid=?", tid)
    if kept:
        t["_kept_lease"] = lease["id"]
        if prior:
            binding(prior, t, principal, output_recovery.site(app))
        current = db.one("SELECT * FROM completion_leases WHERE lease=?", lease["id"])
        if current and ((current["worker"], current["host"], current["leased"], current["attempt"],
                         current["enrollment"], current["enrolled"]) != (
                wid, t["worker_host"], t["leased_at"], t["attempt"], *principal)
                or current["site"] and current["site"] != output_recovery.site(app)):
            denied("KEPT_BINDING_CHANGED")
    elif prior and (prior["expires"] or prior["site"] != output_recovery.site(app)
                    or (prior["worker"], prior["leased"], prior["attempt"], prior["enrollment"], prior["enrolled"])
                    != (wid, t["leased_at"], t["attempt"], *principal)):
        return
    event = db.one("""SELECT payload FROM events WHERE task_id=? AND kind='started' AND ts>=?
                      AND id>? ORDER BY id LIMIT 1""", tid, t["leased_at"], lease["id"])
    data = (app._json_obj(event["payload"]) or {}) if event else {}
    if data.get("worker_id") != wid or (not kept and data.get("folder_outputs")):
        return reject("KEPT_START_UNVERIFIED")
    work = data.get("workdir")
    if not isinstance(work, str) or not work:
        return reject("KEPT_SOURCE_MISMATCH")
    # A shared session directory may now hold a different turn's outputs.
    if not re.fullmatch(re.escape(tid) + r"(?:-retry-[0-9]{1,6})?", PurePath(work).name):
        if handoff:
            return work
        if (kept or not t["session_key"] or PurePath(work).name not in (t["psession"], session_dir_name(t["session_key"]))
                or db.one("SELECT 1 FROM tasks WHERE session_key=? AND id!=? AND leased_at>=?",
                          t["session_key"], tid, t["leased_at"])):
            return reject("KEPT_SOURCE_MISMATCH")
    return work


def candidates(app, body, principal):
    if not principal:
        output_recovery.denied()
    rows = app.db.all("""SELECT * FROM tasks t WHERE kind='run' AND worker_id=? AND id>? AND id NOT IN local_snapshot_tasks
                       AND finished_at>=? AND status IN ('succeeded','failed','cancelled')
                       AND NOT EXISTS(SELECT 1 FROM folder_backfills b WHERE b.tid=t.id)
                       ORDER BY id LIMIT ?""", body.worker_id, body.after, app.now(-WINDOW), PAGE)
    return {"candidates": [dict(id=t["id"], workdir=path, leased_at=t["leased_at"], attempt=t["attempt"])
                           for t in rows if (path := eligible(app, t, body.worker_id, principal))],
            "after": rows[-1]["id"] if len(rows) == PAGE else ""}


def claim(app, tid, body, principal):
    with app.db.conn.transaction():
        t = app.get_task(tid)
        if ((body.attempt, body.leased_at) != (t["attempt"], t["leased_at"])
                or not eligible(app, t, body.worker_id, principal)):
            output_recovery.denied()
        ticket = uuid.uuid4().hex
        if not app.db.run("""INSERT OR IGNORE INTO folder_backfills
                (tid,ticket,worker,leased,attempt,enrollment,enrolled,site,started) VALUES(?,?,?,?,?,?,?,?,?)""",
                tid, ticket, body.worker_id, body.leased_at, body.attempt, *principal,
                output_recovery.site(app), app.now()).rowcount:
            output_recovery.denied()
        return dict(ticket=ticket, limit=app.attach_settings()["max_bytes"])


def source_lease(app, t, principal, work, requested):
    """A retry can leave both t_… and t_…-retry-N on the same worker. Never infer ownership
    from the suffix. Check the exact started event between two scheduler-issued leases.
    """
    if work == requested:
        return t["_kept_lease"]
    if not re.fullmatch(re.escape(t["id"]) + r"(?:-retry-[0-9]{1,6})?", PurePath(requested).name):
        denied("KEPT_SOURCE_MISMATCH")
    prior = app.db.one("""SELECT e.id,e.payload,c.enrollment,c.enrolled,c.site,c.lease,c.worker,c.host
        FROM events e JOIN token_leases l ON l.event_id=e.id
        JOIN events s ON s.task_id=e.task_id AND s.kind='started' AND s.id>e.id
        LEFT JOIN completion_leases c ON c.lease=e.id
        WHERE e.task_id=? AND e.kind='leased' AND e.id<? AND e.ts>=? AND l.host=?
        AND s.id<? AND json_valid(s.payload) AND json_extract(s.payload,'$.workdir')=?
        AND json_extract(s.payload,'$.worker_id')=?
        AND NOT EXISTS(SELECT 1 FROM events n WHERE n.task_id=e.task_id AND n.id>e.id AND n.id<s.id
                       AND n.kind IN ('leased','started','requeued','lease_returned'))
        ORDER BY e.id DESC LIMIT 1""", t["id"], t["_kept_lease"], principal[1], t["worker_host"],
        t["_kept_lease"], requested, t["worker_id"])
    if not prior or (app._json_obj(prior["payload"]) or {}).get("worker_id") != t["worker_id"]:
        denied("KEPT_SOURCE_MISMATCH")
    if prior["lease"] and ((prior["worker"], prior["host"], prior["enrollment"], prior["enrolled"]) != (
            t["worker_id"], t["worker_host"], *principal)
            or prior["site"] and prior["site"] != output_recovery.site(app)):
        denied("KEPT_BINDING_CHANGED")
    return prior["id"]


def kept_claim(app, tid, body, principal):
    """Separate opt-in from the old ZIP-only route. Bind every retry to the same host, lease, site
    and recorded task directory. A fresh ticket revokes the old one, keeping verified part receipts."""
    with app.db.conn.transaction():
        t = app.get_task(tid)
        work = eligible(app, t, body.worker_id, principal, kept=True,
                        handoff=body.leased_at is not None and (body.leased_at, body.attempt)
                        == (t["leased_at"], t["attempt"]))
        origin = source_lease(app, t, principal, work, body.workdir)
        old = app.db.one("SELECT * FROM folder_backfills WHERE tid=?", tid)
        site = output_recovery.site(app)
        if old:
            binding(old, t, principal, site)
        # The deadline limits each ticket, not the lifetime of the file. Recheck
        # the original enrollment, lease, site and workdir above on every renewal.
        started = app.now()
        ticket = "k" + uuid.uuid4().hex
        app.db.run("""INSERT OR REPLACE INTO folder_backfills
                   (tid,ticket,worker,leased,attempt,enrollment,enrolled,site,started) VALUES(?,?,?,?,?,?,?,?,?)""",
                   tid, ticket, body.worker_id, t["leased_at"], t["attempt"], *principal, site, started)
        app.db.run("INSERT OR REPLACE INTO kept_origins VALUES(?,?,?,?)", tid, ticket, origin, body.workdir)
        hashes, ready = {}, {}
        for row in app.db.all("""SELECT name,sha256,status,expires_at FROM attachments WHERE task_id=? AND role='output'
                                 AND status IN ('ready','deleted') AND ready_at IS NOT NULL""", tid):
            hashes.setdefault(row["name"], []).append(row["sha256"])
            if row["status"] == "ready" and row["expires_at"] > started:
                ready.setdefault(row["name"], []).append(row["sha256"])
        for row in app.db.all("""SELECT k.original,a.sha256 FROM kept_transfers k JOIN attachments a ON a.id=k.aid
                WHERE k.tid=? AND k.lease=? AND a.role='output' AND a.status='ready' AND a.expires_at>?
                AND k.original!=a.name""", tid, origin, started):
            ready.setdefault(row["original"], []).append(row["sha256"])
        known = {sha for values in hashes.values() for sha in values}
        trees = app.continuation.result(t).get("folder_hashes") or {}
        limit = min(app.attach_settings()["max_bytes"], attach.MAX_PARTS * attach.PART_SIZE)
        return dict(ticket=ticket, limit=app.attach_settings()["max_bytes"], uploaded_hashes=hashes,
                    ready_hashes=ready, batch_files=20, batch_bytes=limit, resume_parts=True,
                    folder_hashes={sha: tree for sha, tree in trees.items() if sha in known})


def check(app, tid, ticket, body, principal):
    grant = app.db.one("SELECT * FROM folder_backfills WHERE tid=? AND ticket=? AND done IS NULL", tid, ticket)
    t = app.get_task(tid)
    if ticket.startswith("k") and (not grant or grant["started"] < app.now(-WINDOW)):
        denied("KEPT_TICKET_EXPIRED")
    if (not grant or not principal or grant["site"] != output_recovery.site(app)
            or (grant["worker"], grant["leased"], grant["attempt"], grant["enrollment"], grant["enrolled"])
            != (body.worker_id, t["leased_at"], t["attempt"], *principal)):
        denied("KEPT_BINDING_CHANGED")
    kept = ticket.startswith("k")
    origin = app.db.one("SELECT * FROM kept_origins WHERE tid=? AND ticket=?", tid, ticket) if kept else None
    # The claim accepted this directory for the lease compared above.
    work = eligible(app, t, body.worker_id, principal, started=grant["started"], kept=kept, handoff=bool(origin))
    if not work:
        output_recovery.denied()
    if kept:
        if origin:
            if source_lease(app, t, principal, work, origin["workdir"]) != origin["lease"]:
                denied("KEPT_BINDING_CHANGED")
            t["_kept_lease"] = origin["lease"]
    return t


def distinct_name(db, tid, role, name):
    taken = {r["name"].casefold() for r in db.all("""SELECT name FROM attachments WHERE task_id=?
             AND role IN ('output',?) AND status!='deleted'""", tid, role)}
    stem, suffix = name, PurePath(name).suffix
    if suffix and len(suffix) < 40:
        stem = name[:-len(suffix)]
    else:
        suffix = ""
    candidate, index = name, 2
    while candidate.casefold() in taken:
        tail = f"-{index}{suffix}"
        candidate = stem[:120-len(tail)] + tail
        index += 1
    return candidate


def begin(app, tid, ticket, body, principal):
    db, role = app.db, "folder_" + ticket
    kept = ticket.startswith("k")
    previous = None
    with db.conn.transaction():
        t = check(app, tid, ticket, body, principal)
        if not kept and (not body.name.endswith(".zip") or body.mime != "application/zip" or body.size <= 0):
            raise HTTPException(400, {"error_code": "BAD_ARCHIVE"})
        if kept:
            original = attach.safe_name(body.name)
        if kept and body.resume_parts:
            # A lost create/complete response or a new ticket must not restart the same upload.
            previous = db.one("""SELECT a.*,k.parts,k.chunk_bytes FROM kept_transfers k JOIN attachments a ON a.id=k.aid
                WHERE k.tid=? AND k.lease=? AND k.original=? AND a.task_id=? AND a.created_by=?
                AND a.size=? AND a.sha256=? AND a.status IN ('uploading','ready') AND a.expires_at>?
                AND substr(a.role,1,8)='folder_k' ORDER BY a.created_at DESC LIMIT 1""",
                tid, t["_kept_lease"], original, tid, body.worker_id, body.size, body.sha256, app.now())
            if previous:
                db.run("UPDATE attachments SET role=? WHERE id=?", role, previous["id"])
                body.name = previous["name"]
        if kept and not previous:
            # What the finished run itself began and gave up. It would take the name of the real file; the
            # expiry sweep removes it. A row the small-file recovery still wants stays.
            db.run("""UPDATE attachments SET role='stale_output' WHERE task_id=? AND created_by=? AND role='output'
                      AND name=? AND status='uploading' AND NOT EXISTS (SELECT 1 FROM delivery_files f
                      WHERE f.aid=attachments.id AND f.done=0)""", tid, body.worker_id, original)
            body.name = distinct_name(db, tid, role, original)
        if (not previous or previous["role"] != role) and not db.run("""UPDATE folder_backfills
                SET sent=sent+1 WHERE tid=? AND ticket=? AND done IS NULL AND sent<21""", tid, ticket).rowcount:
            denied("KEPT_BATCH_FULL")
    if previous:
        previous["role"] = role
        if previous["status"] == "ready":
            try:
                view = app.attach_view(previous)
            except HTTPException:       # it did arrive, though it cannot be opened now
                view = {k: previous[k] for k in ("id", "name", "size", "status")}
            return view | {"upload": {"ready": True}}
        out = app.new_attachment(tid, role, body, body.worker_id, previous=previous)
        out["upload"].setdefault("received", json.loads(previous["parts"]))
        return out
    out = app.new_attachment(tid, role, body, body.worker_id)
    if kept:
        db.run("""INSERT INTO kept_transfers(aid,tid,lease,original,chunk_bytes)
                  SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM tasks WHERE id=?)""",
               out["id"], tid, t["_kept_lease"], original, out["upload"].get("part_size"), tid)
    return out


def received(app, tid, ticket, aid, body, principal):
    with app.db.conn.transaction():
        row = upload(app, tid, ticket, aid, body, principal)
        if not ticket.startswith("k") or not row["upload_id"] or body.n > row.get("part_count", 0):
            denied("KEPT_PART_MISMATCH")
        app.db.run("UPDATE kept_transfers SET parts=json_set(parts,?,?) WHERE aid=? AND tid=?",
                   f'$."{body.n}"', body.etag, aid, tid)
    return {"ok": True}


def upload(app, tid, ticket, aid, body, principal):
    check(app, tid, ticket, body, principal)
    row = app.uploading(aid, tid)
    if row["role"] != "folder_" + ticket or row["created_by"] != body.worker_id:
        denied("KEPT_ATTACHMENT_MISMATCH")
    if ticket.startswith("k") and row["upload_id"]:
        transfer = app.db.one("SELECT chunk_bytes FROM kept_transfers WHERE aid=?", aid)
        if transfer and transfer["chunk_bytes"]:
            row["part_count"] = -(-row["size"] // transfer["chunk_bytes"])
    return row


def finish(app, tid, ticket, body, principal):
    with app.db.conn.transaction():
        t = check(app, tid, ticket, body, principal)
        rows = app.db.all("""SELECT id,name,sha256,size FROM attachments WHERE task_id=? AND role=? AND created_by=?
                             AND status='ready' AND expires_at>?""", tid, "folder_" + ticket, body.worker_id, app.now())
        if ticket.startswith("k") and set(body.uploaded_ids) != {a["id"] for a in rows}:
            denied("KEPT_RECEIPT_MISMATCH")
        result = app.continuation.result(t)
        for a in rows:
            app.db.run("UPDATE attachments SET role='output' WHERE id=?", a["id"])
            app.db.run("UPDATE kept_transfers SET parts='{}' WHERE aid=?", a["id"])
            app.db.event(tid, "attachment", {"recovered": a["name"], "size": a["size"]})
        result["outputs"] = [a["name"] for a in app.db.all(
            "SELECT name FROM attachments WHERE task_id=? AND role='output' AND status='ready'", tid)]
        trees = result.get("folder_hashes") or {}
        result["folder_hashes"] = {**trees, **{a["sha256"]: body.folder_hashes[a["sha256"]] for a in rows
                                   if output_recovery.HEX.fullmatch(body.folder_hashes.get(a["sha256"], ""))}}
        missing = body.missing or int(not result["outputs"])
        if ticket.startswith("k"):
            # A legacy upload ledger may name a file now missing from disk. A different file
            # or an existing successful sibling cannot satisfy that receipt.
            app.db.run("""UPDATE delivery_files SET done=1 WHERE run IN (
                       SELECT run FROM delivery_runs WHERE tid=? AND leased=? AND attempt=?)
                       AND EXISTS (SELECT 1 FROM attachments a WHERE a.task_id=? AND a.role='output'
                       AND a.status='ready' AND a.expires_at>? AND a.sha256=delivery_files.sha
                       AND (a.name=delivery_files.name OR EXISTS (SELECT 1 FROM kept_transfers k
                            WHERE k.aid=a.id AND k.original=delivery_files.name)))""",
                       tid, t["leased_at"], t["attempt"], tid, app.now())
            pending = app.db.one("""SELECT 1 FROM delivery_files f JOIN delivery_runs r ON r.run=f.run
                                    WHERE r.tid=? AND r.leased=? AND r.attempt=? AND f.done=0""",
                                 tid, t["leased_at"], t["attempt"])
            missing = missing or int(bool(pending) or body.more)
            if not missing:
                result.pop("outputs_incomplete", None)
                app.db.run("UPDATE delivery_runs SET missing=0 WHERE tid=? AND leased=? AND attempt=?",
                           tid, t["leased_at"], t["attempt"])
        said = output_note.read(result.get("outputs_note")) if ticket.startswith("k") else None
        if said and said.get("uploading") and result.get("outputs_delivery") == "pending":
            # Handed over when the task ended. The files refused then stay refused, whatever still arrives.
            refused = said["not_uploaded"]
            left = max(1, said["uploading"] - len(rows)) if missing else 0
            note = output_note.explain(output_note.build(said["packed"], said["archive"], said["archive_uploaded"],
                                                         refused, left), said.get("reasons") or [], said.get("station"))
            result["outputs_delivery"] = "pending" if missing else "missing" if refused else "recovered"
            if not missing:
                app.db.run("""UPDATE attachments SET role='stale_output' WHERE task_id=? AND created_by=?
                              AND role='output' AND status='uploading' AND NOT EXISTS (SELECT 1 FROM delivery_files f
                              WHERE f.aid=attachments.id AND f.done=0)""", tid, body.worker_id)
        else:
            note = output_note.explain(output_note.build(not_uploaded=missing), body.reasons or ["文件夹补传未完成"],
                                       app.machine_label(body.worker_id))
            result["outputs_delivery"] = "missing" if missing else "recovered"
        result.pop("outputs_note", None)
        if note:
            result["outputs_note"] = note
        app.db.run("UPDATE tasks SET result=?,last_artifact_at=coalesce(?,last_artifact_at) WHERE id=?",
                   json.dumps(result, ensure_ascii=False), app.now() if rows else None, tid)
        app.db.run("UPDATE folder_backfills SET done=? WHERE tid=?", app.now(), tid)
        if ticket.startswith("k") and body.more:
            return {"ok": True, "complete": False}
        facts = dict(status=t["status"], outputs_delivery=result["outputs_delivery"], outputs_note=note,
                     outputs=result["outputs"], delivery=app.code_delivery.state(app, t))
        app.receipts.supplement(app.db, tid, "finished", **facts)
        app.receipts.write(app.db, t, app.now(), "finished", facts)
    return {"ok": True, "complete": not missing}
