"""One bounded history per task, independent of events and lease renewal."""
import hashlib
import json
import secrets

from fastapi import HTTPException

from common import progress_notes as policy

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_progress(
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    proof TEXT, notes TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS remove_task_progress AFTER DELETE ON tasks
BEGIN DELETE FROM task_progress WHERE task_id=OLD.id; END;
"""


def _digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def offer(db, task, enabled, executor_lease=None):
    # Rotate even for a pinned retry with unchanged attempt. Never include the
    # proof in task records, worker events, prompts or subprocess environments.
    if not enabled and not executor_lease:
        db.run("UPDATE task_progress SET proof=NULL,executor_lease=NULL,executor_notes=NULL WHERE task_id=?", task["id"])
        return
    proof = secrets.token_hex(32) if enabled else None
    db.run("""INSERT INTO task_progress(task_id,proof,notes,executor_lease) VALUES(?,?,'[]',?)
              ON CONFLICT(task_id) DO UPDATE SET proof=excluded.proof,executor_lease=excluded.executor_lease,
              executor_notes=NULL""",
           task["id"], _digest(proof) if proof else None, executor_lease)
    if executor_lease:
        task["executor_lease"] = executor_lease
    if proof:
        task["progress_proof"] = proof


def recent(db, task_id):
    row = db.one("SELECT notes FROM task_progress WHERE task_id=?", task_id)
    return json.loads(row["notes"]) if row else []


def record(db, task, data, now):
    # Called inside the same write transaction as owned_task.
    proof = data.get("progress_proof")
    if (not task or task["status"] != "running" or (task["lease_expires_at"] or "") <= now()
            or type(data.get("attempt")) is not int or not data.get("leased_at")
            or not isinstance(proof, str) or len(proof) != 64 or not proof.isascii()):
        raise HTTPException(409, {"error_code": "INVALID_PROGRESS_LEASE"})
    row = db.one("SELECT proof,notes,executor_lease,executor_notes FROM task_progress WHERE task_id=?", task["id"])
    if not row or not row["proof"] or not secrets.compare_digest(row["proof"], _digest(proof)):
        raise HTTPException(409, {"error_code": "INVALID_PROGRESS_LEASE"})
    text = data.get("text")
    if not policy.valid(text) or set(data) != {"worker_id", "attempt", "leased_at", "progress_proof", "text"}:
        raise HTTPException(400, {"error_code": "INVALID_PROGRESS_NOTE"})
    notes = json.loads(row["notes"])
    current = [n for n in notes if n["leased_at"] == task["leased_at"] and n["attempt"] == task["attempt"]]
    if any(n["text"] == text for n in current):
        return {"accepted": False}
    if current and current[-1]["at"] > now(-policy.INTERVAL):
        raise HTTPException(429, {"error_code": "PROGRESS_RATE_LIMIT"})
    notes.append(dict(at=now(), text=text, attempt=task["attempt"], leased_at=task["leased_at"]))
    # Keep the public five-note API intact. Rotate the detail tail on every offer,
    # including a pinned retry with an identical attempt and lease timestamp.
    tail = None
    if row["executor_lease"]:
        from server.executor_view import LIMIT
        history = json.loads(row["executor_notes"] or "[]")
        history.append([notes[-1]["at"], text])
        tail = json.dumps(history[-LIMIT:], ensure_ascii=False)
    db.run("UPDATE task_progress SET notes=?,executor_notes=? WHERE task_id=?",
           json.dumps(notes[-policy.LIMIT:]), tail, task["id"])
    return {"accepted": True}
