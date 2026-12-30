"""One authenticated completion per issued run, independent of the current task owner."""
import hashlib
import json
import secrets

from fastapi import HTTPException

FEATURE = "completion_replay"
MESSAGE = "上一轮已完成，结果已恢复"
SCHEMA = """
CREATE TABLE IF NOT EXISTS completion_leases(
 lease INTEGER PRIMARY KEY, tid TEXT NOT NULL, worker TEXT NOT NULL, host TEXT, enrollment INTEGER, enrolled TEXT,
 attempt INTEGER, leased TEXT, adapter TEXT, digest TEXT UNIQUE, accepted TEXT, result TEXT, adopted INTEGER,
 run TEXT UNIQUE, site TEXT, expires TEXT, missing INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS completions_task ON completion_leases(tid,lease);
CREATE TABLE IF NOT EXISTS completion_outputs(aid TEXT PRIMARY KEY, lease INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS completion_files ON completion_outputs(lease);
"""


def issue(db, task, worker, lease, principal):
    # The lease reply can be replayed, but task views/events never contain
    # this capability. An attempt number or even a timestamp can be reused.
    key = task["completion_key"] = secrets.token_hex(32)
    grant = db.one("SELECT run,site FROM delivery_runs WHERE run=?", task.get("recovery_run")) or {}
    db.run("""INSERT INTO completion_leases
        (lease,tid,worker,host,enrollment,enrolled,attempt,leased,adapter,digest,run,site)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", lease, task["id"], worker["id"], worker["host"],
           *(principal or (None, None)), task["attempt"], task["leased_at"], task["adapter"],
           hashlib.sha256(key.encode()).hexdigest(), grant.get("run"), grant.get("site"))


def current(db, tid):
    row = db.one("SELECT max(id) AS lease FROM events WHERE task_id=? AND kind='leased'", tid)
    return row["lease"]


def verify(db, tid, body, principal):
    row = db.one("""SELECT * FROM completion_leases WHERE tid=? AND worker=? AND attempt=?
                    AND leased=? AND digest=?""", tid, body.worker_id, body.attempt, body.leased_at,
                 hashlib.sha256(body.completion_key.encode()).hexdigest())
    if (not row or (row["enrollment"], row["enrolled"]) != (principal or (None, None))
            or body.executor_lease is not None and (type(body.executor_lease) is not int
                                                    or body.executor_lease != row["lease"])):
        raise HTTPException(409, {"error_code": "COMPLETION_LEASE_MISMATCH"})
    return row


def receive(app, tid, body, principal):
    """Inside the same write transaction as lease assignment and terminal effects."""
    db = app.db
    if body.completion_key is None:
        # Never downgrade an opted-in lease to legacy ownership checks, even
        # if a re-lease reused the worker, timestamp and attempt number.
        if db.one("""SELECT 1 FROM completion_leases WHERE lease=(
                     SELECT max(id) FROM events WHERE task_id=? AND kind='leased')""", tid):
            raise HTTPException(409, {"error_code": "COMPLETION_LEASE_REQUIRED"})
        return app._complete(tid, body, principal)  # rolling upgrade: legacy live owners only
    row = verify(db, tid, body, principal)
    if row["accepted"]:
        return {"ok": True, "duplicate": True}
    if app.owned_task(tid, body) and current(db, tid) == row["lease"]:
        response = app._complete(tid, body, principal)
        if isinstance(response, dict) and response.get("ok") is True:
            db.run("UPDATE completion_leases SET accepted=? WHERE lease=?", app.now(), row["lease"])
        return response

    task = app.get_task(tid)
    if (body.status != "succeeded" or body.result is None or task["kind"] != "run"
            or task["status"] == "cancelled" or task.get("internal_job")):
        raise HTTPException(409, {"error_code": "NOT_YOUR_TASK"})

    ids = app.session_native_ids(task["session_key"]) + [body.completion_key]
    if body.native_session_id:
        ids.append(body.native_session_id)
    result = app.redact(json.dumps(body.result, ensure_ascii=False), ids)
    adopted = task["status"] == "queued"
    if adopted:
        # No competing lease. Use ordinary completion (including delivery
        # checks, receipts and session binding), never replay old usage batches
        # into a potentially different executor generation.
        db.run("""UPDATE tasks SET status='running',worker_id=?,adapter=?,attempt=?,leased_at=?,lease_expires_at=?
                  WHERE id=? AND status='queued'""", row["worker"], row["adapter"], row["attempt"],
               row["leased"], app.now(app.LEASE_SECONDS), tid)
        if row["run"]:
            db.run("""INSERT OR REPLACE INTO delivery_runs(tid,run,worker,host,enrollment,enrolled,attempt,leased,site)
                      SELECT tid,run,worker,host,enrollment,enrolled,attempt,leased,site FROM completion_leases
                      WHERE lease=?""", row["lease"])
        packet = app.CompleteIn(worker_id=row["worker"], attempt=row["attempt"], leased_at=row["leased"],
                                status="succeeded", result=json.loads(result), native_session_id=body.native_session_id,
                                recovery=body.recovery, missing=body.missing)
        response = app._complete(tid, packet, principal)
        if not isinstance(response, dict) or not response.get("ok"):
            raise HTTPException(409, {"error_code": "NOT_YOUR_TASK"})
        result = app.get_task(tid)["result"]
    elif body.recovery and row["run"]:
        app.output_recovery.approve(app, task, body, principal, previous=row)

    db.run("UPDATE completion_leases SET accepted=?,result=?,adopted=? WHERE lease=?",
           app.now(), result, int(adopted), row["lease"])
    facts = dict(message=MESSAGE, worker_id=row["worker"], attempt=row["attempt"],
                 leased_at=row["leased"], adopted=adopted)
    db.event(tid, "result_recovered", facts)
    app.receipts.write(db, task, app.now(), "result_recovered", facts)
    return {"ok": True, "recovered": True, "adopted": adopted}


def annotate(db, tasks):
    if not tasks:
        return
    ids = json.dumps([t["id"] for t in tasks])
    found = {r["tid"] for r in db.all("""SELECT DISTINCT tid FROM completion_leases
             WHERE tid IN (SELECT value FROM json_each(?)) AND result IS NOT NULL""", ids)}
    for task in tasks:
        if task["id"] in found:
            task["recovery_message"] = MESSAGE


def detail(db, task):
    if not task.get("recovery_message"):
        return
    tid = task["id"]
    files = {f["aid"]: f["lease"] for f in db.all("""SELECT f.* FROM completion_outputs f
             JOIN completion_leases c USING(lease) WHERE c.tid=? AND c.result IS NOT NULL""", tid)}
    recovered = []
    for r in db.all("""SELECT * FROM completion_leases WHERE tid=? AND result IS NOT NULL
                       ORDER BY lease DESC""", tid):
        outputs = [a for a in task.get("outputs", []) if files.get(a["id"]) == r["lease"]]
        for file in outputs:
            file["previous_attempt"] = r["attempt"]
        recovered.append(dict(worker_id=r["worker"], attempt=r["attempt"], leased_at=r["leased"],
                              recovered_at=r["accepted"], adopted=bool(r["adopted"]),
                              result=task["result"] if r["adopted"] else json.loads(r["result"]),
                              outputs=outputs))
    task["recovered_results"] = recovered
