"""Durable execution evidence for queued runs. Lease clocks only date the grant."""
import json

from server import task_times, token_usage


def event(kind, raw):
    """Recover execution evidence when a worker did not report launch timing."""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return False
    if kind == "prep_timing":
        return isinstance(payload, dict) and payload.get("launched") is True
    item = {"kind": kind, "payload": payload}
    if task_times.agent_output(item) or task_times.commit(item):
        return True
    if kind == "stdout" and isinstance(payload, dict):
        if payload.get("type") == "assistant":
            payload = payload.get("message")
            if not isinstance(payload, dict) or payload.get("model") == "<synthetic>":
                return False
            payload = {"type": "result", "usage": payload.get("usage")}
        elif payload.get("type") in ("response.completed", "turn.completed") and isinstance(payload.get("response"), dict):
            payload = {"type": "turn.completed", "usage": payload["response"].get("usage")}
        usage = token_usage.counts(payload, None)
        return bool(usage and usage[-1])
    return False


# Both the batch projection and the locked claim use this predicate. The worker
# sends 'started' (also stall_watch.started_at) when the directory is ready.
# Only launch_at from a live CLI's silent_seconds can prove launch via stall_watch.
# Its startup_output flag also covers stderr and keepalives.
STARTED = """CASE
    WHEN executor_launched_at IS NOT NULL OR first_reply_at IS NOT NULL OR last_agent_output_at IS NOT NULL
         OR last_commit_at IS NOT NULL OR last_artifact_at IS NOT NULL THEN 1
    WHEN EXISTS (SELECT 1 FROM stall_watch WHERE task_id=tasks.id AND launch_at IS NOT NULL) THEN 1
    WHEN EXISTS (SELECT 1 FROM attachments WHERE task_id=tasks.id AND role='output' AND ready_at IS NOT NULL) THEN 1
    WHEN EXISTS (SELECT 1 FROM task_tokens WHERE task_id=tasks.id AND tokens>0) THEN 1
    WHEN EXISTS (SELECT 1 FROM gateway_leases l JOIN gateway_requests r ON r.lease=l.lease
                 WHERE l.task_id=tasks.id) THEN 1
    ELSE EXISTS (SELECT 1 FROM events INDEXED BY events_kind WHERE task_id=tasks.id
                 AND kind IN ('prep_timing','commit','push','tool_call','tool_use','tool_result','stdout')
                 AND ar_execution_event(kind,payload)) END"""


def started_ids(db, runs):
    if getattr(db, "settlement_admission", None) is None:
        return set()
    ids = [t["id"] for t in runs if task_times.claimed(t)]
    if not ids:
        return set()
    return {r["id"] for r in db.all(f"""SELECT id FROM tasks
        WHERE id IN (SELECT value FROM json_each(?)) AND {STARTED}""", json.dumps(ids))}
