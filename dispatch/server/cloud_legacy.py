"""Read-only evidence for a missing or still unpublished predecessor snapshot.

Only the assigned, live successor can request a local check. The signed completion
lease and the worker's pre-completion inventory are independent requirements.
An explicitly published empty set is authoritative, never a local recovery grant.
"""
import hashlib
import json

from server import continuation, session_slim, task_append, task_times, workbench


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def unstarted(db, prior):
    # started_at is set at lease time. Absence of an event (or an error code
    # alone) is not positive evidence that the executor never ran.
    if (prior["status"] != "failed" or prior.get("error_code") != "CLOUD_RESTORE_FAILED"
            or not prior.get("leased_at") or not prior.get("finished_at")
            or prior.get("executor_launched_at") or prior.get("first_reply_at") or prior.get("result")
            or prior.get("last_agent_output_at") or prior.get("last_commit_at") or prior.get("last_artifact_at")):
        return False
    events = db.all("""SELECT kind,ts,payload FROM events WHERE task_id=? AND kind IN
                     ('leased','prep_timing','started','native_session','commit','push','progress','failed')
                     ORDER BY id""", prior["id"])
    if [e["kind"] for e in events] != ["leased", "prep_timing", "failed"]:
        return False
    owner, timing, failure = (continuation.result({"result": e["payload"]}) for e in events)
    return (all(e["ts"] for e in events)
            and prior["leased_at"] <= events[0]["ts"] <= events[1]["ts"] <= prior["finished_at"] <= events[2]["ts"]
            and owner.get("worker_id") == prior["worker_id"] and timing.get("launched") is False
            and failure.get("error_code") == prior["error_code"])


def _files(s, prior, lease, result):
    """Only the frozen input selection and this lease's complete output receipts."""
    db, tid = s.db, prior["id"]
    chosen = s.chosen_inputs(tid)
    if (chosen is None or s.carried_inputs(tid) or db.one("SELECT 1 FROM task_additions WHERE task_id=?", tid)
            or result.get("outputs_incomplete") or result.get("history_unavailable")
            or result.get("outputs_delivery") in ("missing", "pending")):
        return
    # Without either a frozen selection or the original submission count,
    # even zero remaining rows cannot prove that there were zero inputs.
    if not db.one("SELECT 1 FROM meta WHERE key=?", "wb-sel:" + tid) and s.submitted_count(tid) != len(chosen):
        return
    inputs = db.all(f"""SELECT * FROM attachments WHERE task_id=? AND role='input'
                       AND {s.CHOSEN_SQL} ORDER BY created_at,id""", tid)
    outputs = db.all("""SELECT a.* FROM attachments a JOIN completion_outputs f ON f.aid=a.id
                        WHERE a.task_id=? AND a.role='output' AND f.lease=? ORDER BY name""", tid, lease)
    receipts = session_slim.output_receipts(db, tid, result)
    if ({a["id"] for a in inputs} != chosen or receipts is None or len(receipts) != len(outputs)
            or any(a["created_at"] < prior["leased_at"] or a["ready_at"] > prior["finished_at"]
                   or not workbench.recorded(s, prior, a) for a in outputs)):
        return
    owner = ("client:" + prior["client_key_id"] if prior.get("client_key_id") else
             workbench.input_owner(s, prior["submitter_email"]) if prior.get("submitter_email") else "api")
    if any(a["created_by"] != owner or a["status"] != "ready" or not a["ready_at"]
           or a["ready_at"] > prior["leased_at"] or a["expires_at"] <= s.now()
           or not workbench.safe_name(s, a["name"]) for a in inputs):
        return
    return [{"category": "attachment" if a["role"] == "input" else "output",
             "name": a["name"], "size": a["size"], "sha256": a["sha256"]} for a in inputs + outputs]


def _proof(s, task, prior, requested, enrollment):
    tid = prior["id"]
    if (task["status"] not in ("leased", "running") or not task["leased_at"]
            or type(requested.get("attempt")) is not int or requested["attempt"] != task["attempt"]
            or requested.get("leased_at") != task["leased_at"] or (task["lease_expires_at"] or "") <= s.now()
            or task["continued_from"] != tid or not task["session_key"] or not task.get("worker_host")
            or prior["kind"] != "run" or prior["status"] != "succeeded" or prior["error_code"]
            or not prior["finished_at"] or not prior["leased_at"] or prior.get("lease_expires_at")
            or not prior["leased_at"] < prior["finished_at"] <= task["leased_at"]
            or any(task.get(k) != prior.get(k) for k in (
                "session_key", "project", "repo", "worker_id", "worker_host", "adapter", "source_id"))
            or any(t.get(k) for t in (prior, task) for k in (
                "workdir", "psession", "branch_repair", "handoff_reason", "internal_job", "parallel_with"))
            or not task_append.still_authorized(s, task) or continuation.mixed_history(s, task)
            or not task_append.still_authorized(s, prior)):
        return
    wb = workbench.turn(s, task)
    previous = workbench.turn(s, prior)
    if wb or previous:
        if (not wb or not previous or previous["seq"] >= wb["seq"]
                or previous["scope"] != wb["scope"]
                or wb["scope"] != workbench.scope_for(s, task["submitter_email"], s.task_project(task))):
            return
    return _completion(s, task, prior, enrollment, workbench_turn=bool(wb))


def _binding(db, task, prior, run, start, session, workbench_turn):
    """Separate a completion-time write from the first promotion of task_resume."""
    if not session or not session["native_session_id"]:
        return False
    updated = session["updated_at"]
    tid, key = prior["id"], task["session_key"]
    direct = prior["finished_at"] <= updated <= run["accepted"]
    if run["adapter"] != "codex":
        return direct  # no independent historical thread receipt for a late transfer
    # Written by _complete for the live executor generation, never derived
    # from the mutable sessions row, the fetch request or a worker log.
    native = _digest(session["native_session_id"])
    if (not db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_codex_threads'")
            or not db.one("""SELECT 1 FROM usage_codex_threads
                             WHERE lease=? AND task_id=? AND worker=? AND fingerprint=?""",
                          run["lease"], tid, run["worker"], native)):
        return False
    if workbench_turn or prior["continued_from"] or key != "continue:" + tid or task["created_at"] < run["accepted"]:
        return direct
    # continue_task inserts the mapping and consumes task_resume in the same
    # transaction that creates the first successor. No later write qualifies.
    return (start.get("resumed") is False and run["accepted"] <= updated <= task["created_at"] <= task["leased_at"]
            and not db.one("SELECT 1 FROM task_resume WHERE task_id=?", tid)
            and not db.one("SELECT 1 FROM usage_codex_threads WHERE fingerprint=? AND lease!=?", native, run["lease"])
            and not db.one("""SELECT 1 FROM tasks WHERE session_key=? AND id NOT IN (?,?)
                              AND (leased_at IS NOT NULL OR rowid < (SELECT rowid FROM tasks WHERE id=?))""",
                           key, tid, task["id"], task["id"]))


def _completion(s, task, prior, enrollment, *, workbench_turn):
    # A reused lease timestamp, a superseded completion or another enrollment
    # cannot identify the turn whose directory was staged.
    db, tid = s.db, prior["id"]
    worker, adapter = task["worker_id"], task["adapter"]
    runs = db.all("""SELECT c.lease,c.worker,c.host,c.adapter,c.attempt,c.leased,c.accepted,c.adopted,
                    c.enrollment,c.enrolled FROM completion_leases c WHERE c.tid=?""", tid)
    if len(runs) != 1:
        return
    run = runs[0]
    events = db.all("""SELECT id,ts,kind,payload FROM events WHERE task_id=? AND kind IN
                     ('leased','started','succeeded','failed','cancelled','requeued','lease_returned')
                     ORDER BY id""", tid)
    if [e["kind"] for e in events] != ["leased", "started", "succeeded"]:
        return
    lease, started, done = events
    owner, start = (json.loads(e["payload"]) for e in (lease, started))
    if (not run["accepted"] or run["adopted"] is not None or run["lease"] != lease["id"]
            or enrollment != (run["enrollment"], run["enrolled"])
            or run["worker"] != worker or run["host"] != task["worker_host"] or run["adapter"] != adapter
            or run["leased"] != prior["leased_at"] or run["attempt"] != prior["attempt"]
            or not run["leased"] <= lease["ts"] <= started["ts"] <= prior["finished_at"] <= done["ts"] <= run["accepted"]
            or owner["attempt"] != run["attempt"] or owner.get("leased_at", run["leased"]) != run["leased"]
            or any(e["worker_id"] != worker or e["adapter"] != adapter for e in (owner, start))
            # A returned poll and its replacement can share both attempt and
            # leased_at. restore_v1 cannot distinguish those two requests.
            or not db.one("""SELECT 1 FROM completion_leases WHERE tid=? AND worker=? AND host=? AND adapter=?
                         AND leased=? AND attempt=? AND accepted IS NULL AND enrollment IS ? AND enrolled IS ?
                         AND 1=(SELECT count(*) FROM events WHERE task_id=? AND kind='leased' AND ts>=?)
                         AND lease=(SELECT max(id) FROM events WHERE task_id=? AND kind='leased')""",
                          task["id"], worker, run["host"], adapter, task["leased_at"], task["attempt"],
                          run["enrollment"], run["enrolled"], task["id"], task["leased_at"], task["id"])):
        return
    session = db.one("SELECT * FROM sessions WHERE session_key=? AND worker_id=? AND adapter=?",
                     task["session_key"], worker, adapter)
    if not _binding(db, task, prior, run, start, session, workbench_turn):
        return
    result = continuation.result(prior)
    if not result or result.get("task_id", tid) != tid or result.get("repo", prior["repo"]) != prior["repo"]:
        return
    if prior["repo"]:
        checkout = start.get("repo")
        if (not isinstance(checkout, dict) or checkout.get("dir") != "repo" or not result.get("commit_sha")
                or not checkout.get("commit") or checkout["commit"] != result.get("base_commit")):
            return
    files = _files(s, prior, run["lease"], result)
    if files is None:
        return
    grant = dict(worker=worker, project=s.task_project(task), task=tid, generation=run["leased"],
                 successor=task["id"], leased_at=task["leased_at"], attempt=task["attempt"],
                 repo=_digest(task["repo"] or ""), head=result.get("commit_sha"), session=_digest(task["session_key"]),
                 native=_digest(session["native_session_id"]), directory=_digest(start["workdir"]),
                 finished=task_times.timestamp(prior["finished_at"]).timestamp(), files=files)
    # Older proofs only attested the source. Bind the scheduler's project
    # directory too before allowing a portable rollout on a different path.
    portable = workbench_turn and continuation.restore_mode(db, task["id"]) == "restore"
    if task["project"] and (not workbench_turn and adapter == "codex" or portable):
        grant["subdir"] = _digest(f"projects/{task['project']}/{task['id']}")
        if workbench_turn and adapter == "claude_code":
            grant["directory_bound"] = True
    return grant


def proof(s, db, task, prior, chain, requested, enrollment, *, pending_site=None):
    # Only the direct parent can still be tied to the server's session
    # binding. A shared token cannot attest the original enrollment.
    if (not enrollment or not all(enrollment) or not requested or getattr(s, "db", None) is not db
            or any(t["session_key"] != task["session_key"] for t in chain.values())
            or db.one("SELECT 1 FROM cloud_objects WHERE task=? LIMIT 1", prior["id"])):
        return
    try:
        rows = db.all("SELECT site,project,source_machine,generation,objects FROM cloud_snapshots WHERE task=?",
                      prior["id"])
        if pending_site is None:
            if rows:
                return
        else:
            # A second scope, a concurrent publication (including []) or any
            # loose upload invalidates the extra permission to check an old index.
            expected = dict(site=pending_site, project=s.task_project(task), source_machine=task["worker_id"],
                            generation=prior["leased_at"], objects=None)
            if len(rows) != 1 or dict(rows[0]) != expected:
                return
            result = continuation.result(prior)
            if (result.get("outputs") or not isinstance(result.get("final_text"), str)
                    or not result["final_text"].strip()):
                return
        grant = _proof(s, task, prior, requested, enrollment)
        if grant and pending_site is not None:
            grant["reply"] = _digest(result["final_text"].strip())
        return grant
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return  # An incomplete legacy receipt grants nothing.
