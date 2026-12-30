"""A closed list of checked outputs, frozen when the original active lease finishes."""
import base64
import hashlib
import json
import re
import threading
import uuid

from fastapi import HTTPException
from pydantic import BaseModel

from common import local_snapshot, output_note
from server import attach, attachment_relay, attachment_store, late_results, mirror_storage, snapshot_attachments

SCHEMA = """
CREATE INDEX IF NOT EXISTS events_delivery ON events(task_id,ts) WHERE kind='attachment';
CREATE TABLE IF NOT EXISTS delivery_runs(
 tid TEXT PRIMARY KEY, run TEXT UNIQUE, worker TEXT, host TEXT, enrollment INTEGER, enrolled TEXT,
 attempt INTEGER, leased TEXT, site TEXT, expires TEXT, missing INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS delivery_files(
 item TEXT PRIMARY KEY, run TEXT, name TEXT, size INTEGER, sha TEXT, stamp TEXT, aid TEXT, done INTEGER DEFAULT 0,
 UNIQUE(run,name));
"""
LIMIT = 512 * 1024
MAX_MISSING = 21   # the files sent one by one and the zip of the rest
# How an order may have ended with files still to come: succeeded, or failed for one of these.
RECOVERABLE = ("OUTPUT_UPLOAD", "DELIVERY_EVIDENCE_MISSING", "DELIVERY_NO_CHANGES", "DELIVERY_PUSH_FAILED")
HEX = re.compile("[0-9a-f]{64}")
writer = threading.Lock()


class Retry(BaseModel, extra="forbid"):
    worker_id: str
    item: str
    stamp: str
    content: str | None = None


def site(app):
    c = app.storage_conf()
    return json.dumps([app.config.get("AGENT_RUNTIME_PUBLIC_HOST"), c["endpoint"], c["bucket"],
                       mirror_storage.scope(c)])


def offer(app, task, w, principal):
    if not principal or not principal[1] or "attachments" not in task:
        return
    try:
        scope = site(app)
    except attach.StorageError:
        return
    run = uuid.uuid4().hex
    app.db.run("""INSERT OR REPLACE INTO delivery_runs
        (tid,run,worker,host,enrollment,enrolled,attempt,leased,site) VALUES(?,?,?,?,?,?,?,?,?)""",
               task["id"], run, w["id"], w["host"], *principal, task["attempt"], task["leased_at"], scope)
    task["recovery_run"] = run


def approve(app, task, body, principal, previous=None):
    # /complete already verified the live owner or the original signed lease.
    grant = previous or app.db.one("SELECT * FROM delivery_runs WHERE tid=?", task["id"])
    if (not grant or not principal or (not previous and (task.get("lease_expires_at") or "") <= app.now())
            or principal != (grant["enrollment"], grant["enrolled"])
            or (body.worker_id, body.attempt, body.leased_at) != (grant["worker"], grant["attempt"], grant["leased"])
            or not 0 < len(body.recovery) <= body.missing <= MAX_MISSING or grant["expires"]):
        return
    run = grant["run"]
    lease = app.db.one("SELECT lease FROM completion_leases WHERE run=?", run)
    limit = attach.PART_SIZE if lease else LIMIT
    if task.get("local_snapshot"):
        limit = min(limit, local_snapshot.MAX_BYTES)
    for f in body.recovery:
        if not isinstance(f, dict):
            continue
        name, size, sha, stamp = (f.get(k) for k in ("name", "size", "sha256", "stamp"))
        if task.get("local_snapshot") and (name != local_snapshot.OUTPUT or body.missing != 1):
            continue
        if (not isinstance(name, str) or name != attach.safe_name(name) or not name.strip(" .")
                or type(size) is not int or not 0 < size <= min(app.attach_settings()["max_bytes"], limit)
                or not all(isinstance(v, str) and HEX.fullmatch(v) for v in (sha, stamp))):
            continue
        item = hashlib.sha256((run + "\0" + name + "\0" + sha).encode()).hexdigest()
        if f.get("item") != item:
            continue
        rows = app.db.all("""SELECT * FROM attachments WHERE task_id=? AND role='output' AND name=?
                           AND status!='deleted'""", task["id"], name)
        if lease:
            rows = [r for r in rows if app.db.one("SELECT 1 FROM completion_outputs WHERE aid=? AND lease=?",
                                                  r["id"], lease["lease"])]
        if rows and (len(rows) != 1 or rows[0]["status"] not in ("uploading", "ready") or rows[0]["upload_id"]
                     or rows[0]["created_at"] < grant["leased"] or rows[0]["created_by"] != grant["worker"]
                     or rows[0]["size"] != size or rows[0]["sha256"] != sha):
            continue
        aid = rows[0]["id"] if rows else "a_" + uuid.uuid4().hex[:16]
        app.db.run("INSERT OR IGNORE INTO delivery_files(item,run,name,size,sha,stamp,aid) VALUES(?,?,?,?,?,?,?)",
                   item, run, name, size, sha, stamp, aid)
        if lease:
            app.db.run("INSERT OR IGNORE INTO completion_outputs VALUES(?,?)", aid, lease["lease"])
    table = "completion_leases" if previous else "delivery_runs"
    app.db.run(f"UPDATE {table} SET expires=?, missing=? WHERE run=?", app.now(86400), body.missing, run)


def denied():
    raise HTTPException(409, {"error_code": "DELIVERY_NOT_AVAILABLE"})


def check(app, body, principal):
    if not principal or not HEX.fullmatch(body.item) or not HEX.fullmatch(body.stamp):
        denied()
    row = app.db.one("""SELECT r.*,f.* FROM delivery_runs r JOIN delivery_files f ON f.run=r.run
        JOIN worker_tokens k ON k.rowid=r.enrollment AND k.worker_id=r.worker AND k.created_at=r.enrolled
        JOIN workers w ON w.id=r.worker AND w.host=r.host
        JOIN tasks t ON t.id=r.tid AND t.worker_id=r.worker AND t.attempt=r.attempt AND t.leased_at=r.leased
        WHERE f.item=? AND f.stamp=? AND r.worker=? AND r.enrollment=? AND r.enrolled=?
        AND k.revoked_at IS NULL AND r.expires>? AND t.kind='run'
        AND (t.status='succeeded' OR (t.status='failed' AND t.error_code IN (?,?,?,?)))
        AND NOT EXISTS(SELECT 1 FROM removed_workers WHERE worker_id=r.worker)""",
                     body.item, body.stamp, body.worker_id, *principal, app.now(), *RECOVERABLE)
    if not row:
        # A supplement is scoped to the archived run, never to its replacement.
        row = app.db.one("""SELECT r.*,f.* FROM completion_leases r JOIN delivery_files f ON f.run=r.run
            JOIN completion_outputs o ON o.aid=f.aid AND o.lease=r.lease
            JOIN worker_tokens k ON k.rowid=r.enrollment AND k.worker_id=r.worker AND k.created_at=r.enrolled
            JOIN workers w ON w.id=r.worker AND w.host=r.host
            WHERE f.item=? AND f.stamp=? AND r.worker=? AND r.enrollment=? AND r.enrolled=?
            AND k.revoked_at IS NULL AND r.expires>? AND r.result IS NOT NULL AND r.adopted=0
            AND NOT EXISTS(SELECT 1 FROM removed_workers WHERE worker_id=r.worker)""",
                         body.item, body.stamp, body.worker_id, *principal, app.now())
    if not row or not 0 < row["size"] <= max(LIMIT, attach.PART_SIZE):
        denied()
    if row["size"] > LIMIT and (body.content is not None or not app.db.one(
            """SELECT 1 FROM completion_leases c JOIN completion_outputs o USING(lease)
               WHERE c.run=? AND c.tid=? AND c.worker=? AND o.aid=? AND c.accepted IS NOT NULL""",
            row["run"], row["tid"], row["worker"], row["aid"])):
        denied()
    task = app.db.one("SELECT * FROM tasks WHERE id=?", row["tid"])
    if (not task or not app.pool_candidate(task, {"host": row["host"], "id": row["worker"]})
            or row["site"] != site(app) or row["size"] > app.attach_settings()["max_bytes"]):
        denied()
    return row


def recover(app, body, principal):
    # Never hold the shared SQLite lock during storage I/O. One in-flight recovery per server.
    if not writer.acquire(False):
        raise HTTPException(503, {"error_code": "DELIVERY_BUSY"})
    try:
        return transfer(app, body, principal)
    except attach.StorageError as exc:
        raise HTTPException(503, {"error_code": exc.code}) from None
    finally:
        writer.release()


def transfer(app, body, principal):
    row = check(app, body, principal)
    if row["done"]:
        return {"ready": True}
    large = row["size"] > LIMIT
    if not large:
        if body.content is None:
            app.storage()  # fail before requesting the worker bytes when misconfigured
            return {"size": row["size"], "sha256": row["sha"]}
        if len(body.content) != 4 * ((row["size"] + 2) // 3):
            denied()
        try:
            data = base64.b64decode(body.content, validate=True)
        except ValueError:
            denied()
        if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["sha"]:
            denied()
    tid, aid, name = row["tid"], row["aid"], row["name"]
    local = snapshot_attachments.local_task(app, tid)
    if local and not large:
        snapshot_attachments.parse(app, tid, "output", name, data)
    key = app.attachment_key(tid, aid, name)
    old = app.db.one("SELECT * FROM attachments WHERE id=?", aid)
    if old and (old["key"] != key or old["status"] not in ("uploading", "ready") or old["expires_at"] <= app.now()
                or old["sha256"] != row["sha"] or old["size"] != row["size"] or old["role"] != "output"):
        denied()
    s3 = app.storage()
    here, moving = attachment_store.place(s3), False
    if old and not isinstance(s3, attachment_relay.Client) and attachment_store.home(old) != here:
        # Not finished, or finished on a storage that is gone while the worker still has it: written again, here.
        moving = old["status"] == "uploading" or attachment_store.unreachable(app, old)
        if not moving:
            s3, here = attachment_store.of(app, old), attachment_store.home(old)
    if not old or moving:
        attachment_store.reuse(app.db, here, key)
    if large:
        check(app, body, principal)
        if isinstance(s3, attachment_relay.Client):
            plan = s3.call("recover", dict(task_id=tid, id=aid, name=name), sha=row["sha"], size=row["size"])
        else:
            plan = attachment_relay.recover_single(s3, key, row["size"], row["sha"],
                                                    not old or moving or old["status"] == "uploading")
        if plan.get("ready") is not True:
            if here == attachment_store.LOCAL:
                s3.check_space(row["size"])
                plan["upload_url"] = s3.presign("PUT", key, 900, {"recovery": body.item})
                if not old or moving:
                    # Lost confirmation: no attachment row yet, so schedule cleanup explicitly.
                    app.db.run("""INSERT OR REPLACE INTO storage_leftovers(store,key,due) VALUES(?,?,?)""",
                               here, key, row["expires"])
            return {"size": row["size"], "sha256": row["sha"], "upload_url": plan["upload_url"]}
        if local:
            # Direct PUTs have no inline content. Verify the actual stored bytes before marking ready.
            snapshot_attachments.check_size(row["size"])
            candidate = dict(id=aid, task_id=tid, key=key, size=row["size"], sha256=row["sha"],
                             role="output", name=name, expires_at=app.now(3600), store=here)
            snapshot_attachments.parse(app, tid, "output", name, snapshot_attachments.read(app, candidate))
    elif isinstance(s3, attachment_relay.Client):
        check(app, body, principal)
        s3.call("restore", dict(task_id=tid, id=aid, name=name), sha=row["sha"], data=body.content)
    else:
        # A previous PUT may have succeeded even if its response was lost.
        size = s3.head_size(key)
        if size is not None and size != row["size"]:
            denied()
        if size is None:
            if old and old["status"] == "ready" and not moving:
                denied()
            check(app, body, principal)
            s3.request("PUT", key, body=data, content_type="application/octet-stream")
        stored = s3.request("GET", key, extra={"accept-encoding": "identity"})
        if stored.status_code != 200 or stored.content != data:
            raise HTTPException(502, {"error_code": "DELIVERY_VERIFY"})
    with app.db.conn.transaction():
        check(app, body, principal)
        if moving:
            if not app.db.run("UPDATE attachments SET store=? WHERE id=? AND store=?",
                              here, aid, attachment_store.home(old)).rowcount:
                denied()
            attachment_store.leave(app, attachment_store.home(old), key, old["upload_id"])
        if old and old["status"] == "uploading":
            updated = app.db.run("""UPDATE attachments SET status='ready', ready_at=? WHERE id=?
                                 AND status='uploading' AND expires_at>?""", app.now(), aid, app.now())
            if updated.rowcount != 1:
                denied()
        elif not old:
            app.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,
                       created_at,ready_at,expires_at,store) VALUES(?,?,'output',?,?,'application/octet-stream',?,?,
                       'ready',?,?,?,?,?)""", aid, tid, name, row["size"], row["sha"], key, row["worker"],
                       app.now(), app.now(), app.now(app.attach_settings()["ttl_days"] * 86400), here)
        elif not app.db.one("SELECT 1 FROM attachments WHERE id=? AND status='ready' AND expires_at>?", aid, app.now()):
            denied()
        if here == attachment_store.LOCAL:
            attachment_store.reuse(app.db, here, key)
        app.db.run("UPDATE delivery_files SET done=1 WHERE item=?", body.item)
        previous = row.get("lease")
        if previous:
            result = json.loads(row["result"])
        else:
            if not old or old["status"] == "uploading":
                app.db.run("UPDATE tasks SET last_artifact_at=(SELECT ready_at FROM attachments WHERE id=?) WHERE id=?",
                           aid, tid)
            app.db.run("UPDATE delivery_runs SET missing=missing-1 WHERE run=?", row["run"])
            result = json.loads(app.db.one("SELECT result FROM tasks WHERE id=?", tid)["result"] or "{}")
        lease = app.db.one("SELECT lease FROM completion_leases WHERE run=?", row["run"])
        result["outputs"] = [a["name"] for a in app.db.all(
            """SELECT name FROM attachments WHERE task_id=? AND status='ready' AND role='output'
               AND (? IS NULL OR id IN (SELECT aid FROM completion_outputs WHERE lease=?))""",
            tid, lease and lease["lease"], lease and lease["lease"])]
        note = output_note.recovered(result.pop("outputs_note", None), name, row["missing"] == 1)
        if note:
            result["outputs_note"] = note
        if row["missing"] == 1:
            result["outputs_delivery"] = "recovered"
        if row["missing"] == 1 or (note and name == note["archive"] and not note["not_uploaded"]):
            result.pop("outputs_incomplete", None)
        if previous:
            app.db.run("UPDATE completion_leases SET result=?,missing=missing-1 WHERE lease=?",
                       json.dumps(result, ensure_ascii=False), previous)
            app.db.event(tid, "recovered_attachment", {"name": name, "size": row["size"]})
            return {"ready": True}
        app.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps(result, ensure_ascii=False), tid)
        app.db.event(tid, "attachment", {"recovered": name, "size": row["size"]})
        if row["missing"] == 1:
            t = app.get_task(tid)
            status, code, message = t["status"], t["error_code"], t["error_msg"]
            if code == "OUTPUT_UPLOAD":   # ended before the status stopped depending on the files
                failure = app.code_delivery.failure(app, t, result)
                status = "failed" if failure else "succeeded"
                code, message = failure or (None, None)
                app.db.run("UPDATE tasks SET status=?,error_code=?,error_msg=? WHERE id=?", status, code, message, tid)
            t = app.get_task(tid)
            facts = dict(outputs_delivery="recovered", delivery=app.code_delivery.state(app, t), status=status,
                         error_code=code, error_msg=message, outputs_note=note, outputs_incomplete=None)
            app.receipts.supplement(app.db, tid, "finished", **facts)
            # Readers may already have acknowledged the original finished sequence.
            app.receipts.write(app.db, t, app.now(), "finished", facts)
    return {"ready": True}


def upload_only(body):
    """OUTPUT_UPLOAD from an executor that had ended normally: the order itself was done."""
    code = (body.result or {}).get("exit_code")
    return body.status == "failed" and body.error_code == "OUTPUT_UPLOAD" and type(code) is int and code == 0


def lost(payload):
    """An event about one file of this order that did not go up (the per-run OUTPUT_LIMIT summary is not a file)."""
    return (isinstance(payload, dict) and payload.get("role") != "input"
            and bool(payload.get("skipped") or payload.get("error") not in (None, "", "OUTPUT_LIMIT")))


def note(db, task, body):
    """Check the worker's outputs_note, or write one from this lease's events for a worker that sent none."""
    if not isinstance(body.result, dict):
        return
    said = output_note.read(body.result.pop("outputs_note", None))
    if not said:
        rows = db.all("SELECT payload FROM events WHERE task_id=? AND kind='attachment' AND ts>=?",
                      task["id"], task["leased_at"] or "")
        said = output_note.build(not_uploaded=sum(lost(json.loads(r["payload"])) for r in rows))
    body.result.pop("outputs_delivery", None)
    if not said and output_note.mentioned(body.result.get("final_text")) and not db.one(
            """SELECT 1 FROM attachments WHERE task_id=? AND role='output' AND status='ready'
               AND created_by=? AND created_at>=?""", task["id"], task["worker_id"], task["leased_at"]):
        said = output_note.explain(output_note.build(not_uploaded=1),
                                   ["回复中引用了 outputs/ 路径，但未上传文件。"], task["worker_id"])
    if said:
        if said.get("uploading"):       # the worker goes on in the background (folder_backfill.kept_claim)
            body.result["outputs_delivery"] = "pending"
        elif said["not_uploaded"]:
            body.result["outputs_delivery"] = "missing"
        body.result["outputs_note"] = said


def annotate(app, tasks, now):
    """Read-only projection for old and new executions. Never infer a manifest from events.
    delivery: the code (code_delivery.state). outputs_delivery and outputs_note: the files, beside the status."""
    db = app.db
    late_results.annotate(db, tasks)
    app.code_delivery.annotate(app, tasks)
    selected = {t["id"]: t for t in tasks if t.get("kind") == "run"
                and t.get("status") in ("succeeded", "failed", "cancelled")}
    if not selected:
        return
    marks = ",".join("?" for _ in selected)
    for t in selected.values():
        if t.get("error_code") == "OUTPUT_UPLOAD":
            t["outputs_delivery"] = "missing"
    count, noted = {}, set()
    for e in db.all(f"""SELECT e.task_id,e.payload FROM events e JOIN tasks t ON t.id=e.task_id
                WHERE e.kind='attachment' AND e.task_id IN ({marks})
                AND e.ts>=coalesce(t.leased_at,t.started_at,t.created_at)""", *selected):
        p = json.loads(e["payload"])
        if lost(p):
            selected[e["task_id"]]["outputs_delivery"] = "missing"
            count[e["task_id"]] = count.get(e["task_id"], 0) + 1
        elif isinstance(p, dict) and p.get("packed"):
            noted.add(e["task_id"])
    for r in db.all(f"""SELECT r.tid,r.missing,r.expires,f.done FROM delivery_runs r
                  JOIN tasks t ON t.id=r.tid AND t.leased_at=r.leased AND t.attempt=r.attempt
                  JOIN delivery_files f ON f.run=r.run WHERE r.tid IN ({marks})""", *selected):
        if not r["missing"]:
            selected[r["tid"]]["outputs_delivery"] = "recovered"
        elif not r["done"]:
            selected[r["tid"]]["outputs_delivery"] = "pending" if r["expires"] > now else "expired"
    for r in db.all(f"""SELECT id,json_extract(result,'$.outputs_delivery') state FROM tasks
                     WHERE id IN ({marks}) AND json_valid(result)
                     AND json_extract(result,'$.outputs_delivery') IN ('missing','recovered','pending')""", *selected):
        t = selected[r["id"]]
        if t.get("outputs_delivery") in ("pending", "expired"):
            t["outputs_recovery"] = t["outputs_delivery"]
        t["outputs_delivery"] = r["state"]
    noted |= {tid for tid, t in selected.items() if t.get("outputs_delivery")}
    if not noted:
        return
    marks = ",".join("?" for _ in noted)
    for r in db.all(f"""SELECT id, CASE WHEN json_valid(result) THEN json_extract(result,'$.outputs_note') END note
                        FROM tasks WHERE id IN ({marks})""", *noted):
        t = selected[r["id"]]
        said = output_note.read(json.loads(r["note"])) if r["note"] else None
        if not said and t.get("outputs_delivery") != "recovered":   # from before the field
            said = output_note.build(not_uploaded=count.get(r["id"], 0))
        if said:
            t["outputs_note"] = said
