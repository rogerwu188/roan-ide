"""One durable answer per worker poll across a lost response or a server restart."""
import json

from fastapi import HTTPException

from common import dispatch_tools
from server import key_vault, model_gateway, workspace


SCHEMA = """
CREATE TABLE IF NOT EXISTS lease_replies(
    worker_id TEXT, request_id TEXT, task_id TEXT, event_id INTEGER,
    enrollment TEXT, reply TEXT, created_at TEXT, replayed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(worker_id,request_id));
CREATE INDEX IF NOT EXISTS lease_replies_task ON lease_replies(task_id) WHERE reply IS NOT NULL;
CREATE INDEX IF NOT EXISTS lease_replies_age ON lease_replies(created_at);
CREATE TRIGGER IF NOT EXISTS forget_lease_reply AFTER UPDATE OF status ON tasks
    WHEN OLD.status='leased' AND NEW.status IS NOT 'leased'
    BEGIN
        UPDATE lease_replies SET reply=NULL WHERE task_id=OLD.id AND reply IS NOT NULL;
    END;
"""


def remember(db, poll, task, event_id, now):
    # Inside the lease transaction. Never put presigned URLs into the database.
    reply = task.copy()
    if model_gateway.FEATURE in reply:
        # The gateway normally persists only a digest. Replay must return the
        # original bearer without putting a plaintext credential in a backup.
        grant = reply[model_gateway.FEATURE].copy()
        try:
            nonce, secret = key_vault.encrypt(db.path, "gateway-replay", poll["id"], poll["_request_id"],
                                              grant.pop("token"))
        except key_vault.KeyVaultUnavailable:
            raise HTTPException(503, "gateway replay unavailable") from None
        reply[model_gateway.FEATURE] = dict(grant, sealed=[nonce.hex(), secret.hex()])
    if "attachments" in reply:
        reply["attachments"] = [{k: v for k, v in a.items() if k != "url"} for a in reply["attachments"]]
    if "workspace" in reply:
        reply["workspace"] = workspace.unsigned(reply["workspace"])
    db.run("INSERT INTO lease_replies VALUES(?,?,?,?,?,?,?,0)", poll["id"], poll["_request_id"], task["id"],
           event_id, json.dumps(poll["_enrollment"]), json.dumps(reply), now)


def lookup(s, worker_id, request_id, enrollment, *, snapshot_capable=False, dispatch_capable=False,
           controller_capable=False, workspace_capable=False, live_capable=False, merge_start=False,
           local_capable=True, gateway_capable=True, trial_capable=False):
    row = s.db.one("SELECT * FROM lease_replies WHERE worker_id=? AND request_id=?", worker_id, request_id)
    if not row:
        return None
    empty = {"task": None}
    if not row["reply"] or row["enrollment"] != json.dumps(enrollment):
        return empty
    task = json.loads(row["reply"])
    if task.get(s.trial_isolation.FEATURE) and not trial_capable:
        return empty
    if not task.get(s.trial_isolation.FEATURE) and s.auto_open.trial_task(s, {"id": task["id"]}):
        return empty
    # A stale poll cannot get the prompt or a newly signed URL by reusing a capable poll's ID.
    if not (gateway_capable if task.get(model_gateway.FEATURE) else local_capable):
        return empty
    if (task.get("merge_job") or {}).get(s.merge_retry.START) and not merge_start:
        return empty
    if task.get(dispatch_tools.CONTROLLER) and not controller_capable:
        return empty
    if task.get(dispatch_tools.FEATURE) and not dispatch_capable:
        return empty
    if task.get("ide_live_v1") and not live_capable:
        return empty
    if task.get("local_snapshot") and not snapshot_capable:
        return empty
    if task.get("workspace") and not workspace_capable:
        return empty
    args = (task["id"], worker_id, task["leased_at"], task["attempt"], row["event_id"])

    def current():
        return s.db.one("""SELECT lease_expires_at FROM tasks WHERE id=? AND worker_id=?
            AND status='leased' AND leased_at=? AND attempt=?
            AND (SELECT max(id) FROM events WHERE task_id=tasks.id AND kind='leased')=?
            AND lease_expires_at>?""", *args, s.now())

    if not current():
        return empty
    grant = task.get(model_gateway.FEATURE)
    if grant and "sealed" in grant:
        try:
            nonce, secret = grant.pop("sealed")
            grant["token"] = key_vault.decrypt(s.db.path, "gateway-replay", worker_id, request_id,
                                               key_vault.ALG, bytes.fromhex(nonce), bytes.fromhex(secret))
        except (key_vault.KeyVaultUnavailable, ValueError, TypeError):
            raise HTTPException(503, "gateway replay unavailable") from None
    for item in [*task.get("attachments", []), *(workspace.files_of(task["workspace"]) if task.get("workspace") else [])]:
        a = s.db.one("SELECT * FROM attachments WHERE id=? AND status='ready' AND sha256 IS ? AND size=?",
                     item["id"], item["sha256"], item["size"])
        url = a and s.attach_view(a, s.LEASE_URL_TTL).get("url")
        if not url:
            raise HTTPException(503, "lease input unavailable")
        item["url"] = url
    # A retry can beat the original handler's final disconnect check.
    # Once replayed, that handler can no longer hand this lease back.
    with s.db.conn.transaction():
        live = current()
        if not live:
            return empty
        s.db.run("UPDATE lease_replies SET replayed=1 WHERE worker_id=? AND request_id=?", worker_id, request_id)
    task.update(live)
    return {"task": task}
