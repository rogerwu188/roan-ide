"""Opt-in cleanup of a private, published task checkout. No session or routing changes."""
import hashlib
import json
import re
from datetime import datetime
from pathlib import PurePosixPath

from fastapi import HTTPException

from common import checkout as checkout_spec
from server import code_delivery, continuation, task_status

PREFIX = "session-slim:v1:"


def _time(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")


def scope(t):
    fields = ("id", "session_key", "project", "repo", "worker_id", "worker_host", "leased_at", "attempt",
              "finished_at", "client_key_id", "submitter_email", "submitter_member_id")
    return hashlib.sha256(json.dumps([t[k] for k in fields]).encode()).hexdigest()


def checkout_record(started, task=None):
    """Taken at preparation, before any agent edits. An older start can attest only a full checkout."""
    repo = started["repo"]
    if "checkout" not in repo:
        if task and (task.get("checkout_only") or task.get("checkout_paths")):
            raise ValueError("missing checkout receipt")
        return {"sparse": False, "paths": []}
    record = repo["checkout"]
    keys = {"sparse", "paths", "source", "metadata", "mode", "trusted"}
    if (not isinstance(record, dict) or set(record) not in (keys, keys | {"only"})
            or type(record["sparse"]) is not bool or type(record["trusted"]) is not bool
            or record["mode"] != started["run_mode"] or record["mode"] not in ("internal", "sandbox")
            or (record["mode"] == "internal" and not record["trusted"])
            or not all(re.fullmatch("[a-f0-9]{64}", record[k]) for k in ("source", "metadata"))
            or list(checkout_spec.paths(record["paths"])) != record["paths"]
            or ("only" in record and (not record["sparse"] or not record["only"]
                or list(checkout_spec.paths(record["only"], only=True)) != record["only"]))):
        raise ValueError("invalid checkout receipt")
    if task:
        original = json.loads(task["checkout_only"]) if task.get("checkout_only") else None
        additions = json.loads(task["checkout_paths"]) if task.get("checkout_paths") else []
        if (record.get("only") != original or not set(additions).issubset(record["paths"])
                or (original and additions != record["paths"])):
            raise ValueError("checkout scope mismatch")
    return record


def output_receipts(db, tid, result):
    outputs = db.all("SELECT name,size,sha256 FROM attachments WHERE task_id=? AND role='output' ORDER BY name", tid)
    if (not isinstance(result.get("outputs", []), list) or len(outputs) > 20
            or sorted(result.get("outputs", [])) != [item["name"] for item in outputs]
            or any(not item["name"] or item["size"] < 0 or not re.fullmatch("[a-f0-9]{64}", item["sha256"])
                   for item in outputs)):
        return
    return outputs


class Missing(Exception):
    """Why no record is sent: a short fixed name for the worker's log."""


def same_worker(s, t, worker_id):
    """The worker that ran the task, or the one that took its place on the same machine (a reinstalled or renamed
    worker gets a new id and keeps the directories). The record also binds the directory's own full path."""
    if t["worker_id"] == worker_id:
        return True
    row = s.db.one("SELECT host FROM workers WHERE id=?", worker_id)
    host = ((row and row["host"]) or "").strip().lower()
    return bool(host and (t["worker_host"] or "").strip().lower() == host)


def finished(s, tid, worker_id, why=None):
    """Extra evidence for ordinary sparse tasks. This cannot override a retention decision. why: gets the reason when
    there is none (why["code"])."""
    try:
        return _finished(s, tid, worker_id)
    except Missing as exc:
        code = str(exc)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        code = "记录不完整"
    if why is not None:
        why["code"] = code
    return None


def _finished(s, tid, worker_id):
    def need(ok, code):
        if not ok:
            raise Missing(code)
    t = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    need(t, "没有这个任务")
    cp = task_status.local_checkpoint(t, worker_id)
    need(cp or same_worker(s, t, worker_id), "不是这台机器执行的")
    need(t["status"] in task_status.TERMINAL and t["lease_expires_at"] is None, "任务没有结束")
    need(t["kind"] == "run" and t["repo"] and not t["workdir"] and not t["psession"], "不是独立目录的任务")
    need(not s.session_keeps(t), "会话最新")
    need(not s.db.one("SELECT 1 FROM delivery_runs WHERE tid=?", tid), "交付流程的任务")
    # "deleted": it was uploaded and expired later; its size and hash are still on record
    need(not s.db.one("SELECT 1 FROM attachments WHERE task_id=? AND status IS NOT 'ready' AND status IS NOT 'deleted'",
                      tid), "附件没有传完")
    need(not s.db.one("SELECT 1 FROM wb_turns WHERE shared_directory=? OR (tid=? AND shared_directory IS NOT NULL)",
                      tid, tid), "共用目录")
    need(not s.db.one(f"SELECT 1 FROM tasks WHERE continued_from=? AND status NOT IN {s.TERMINAL}", tid), "有续单在等")
    runs = s._json_list(t["run_attempts"])
    branch = code_delivery.work_branch(t) if t["project"] else "ar/" + tid
    if cp:
        # Only this worker's original lease may attest the directory. A later lease's checkout,
        # upload manifest and HEAD belong to a different machine.
        lease = cp["source_lease"]
        need(cp["published_branch"] == branch and type(lease) is int, "检查点分支对不上")
        rows = code_delivery.checkpoint_events(s.db, tid, lease)
        need([r["kind"] for r in rows] == ["leased", "started", "push"], "缺少检查点凭据")
        owner, started, push = [json.loads(r["payload"]) for r in rows]
        sha, base = cp["commit_sha"], cp["base_commit"]
        ran, leased_at, attempt = worker_id, cp["leased_at"], cp["attempt"]
        need(owner["worker_id"] == ran and owner["attempt"] == attempt
             and code_delivery.valid_push(push, branch, sha), "检查点推送对不上")
        runs = [run for run in runs if run["worker_id"] == ran]
        starts, pushed, outputs = [started], True, []  # any local outputs veto removal
    else:
        sha, clean = s.cleanup_receipt(t["result"])
        result = continuation.result(t)
        need(sha, "回执里没有提交")
        need(clean, "有提交没推送")
        need("outputs_incomplete" not in result, "产物没有传完")
        starts = code_delivery.lease_events(s, t, "started")
        ran, leased_at, attempt = t["worker_id"], t["leased_at"], t["attempt"]
        base = result["base_commit"]
        need(result["branch"] == branch, "分支或起点对不上")
        pushed = code_delivery.valid_push(result.get("push"), branch, sha)
        need(pushed or sha == base, "有提交没推送")
        outputs = output_receipts(s.db, tid, result)
        need(outputs is not None, "产物清单对不上")
    need(len(starts) == 1 and len(runs) == 1, "执行过不止一次")
    need(runs[0]["worker_id"] == ran and runs[0]["leased_at"] == leased_at, "租约对不上")
    start = starts[0]
    record = checkout_record(start, t)
    need(record["sparse"], "登记的不是稀疏检出")
    need(start["worker_id"] == ran and start["branch"] == branch and start["repo"]["dir"] == "repo"
         and start["repo"]["commit"] == base and start["run_mode"] == runs[0]["run_mode"], "分支或起点对不上")
    return dict(task_id=tid, project=t["project"] or "default", repo=t["repo"], sha=sha, branch=branch,
                attempt=attempt, leased_at=leased_at, worker_id=worker_id, status=t["status"],
                directory=hashlib.sha256(start["workdir"].encode()).hexdigest(), checkout=record,
                outputs=outputs, pushed=pushed, **({"checkpoint": True} if cp else {}))


def _proof(s, t, worker):
    db, tid, key = s.db, t["id"], t["session_key"]
    if (not key or not task_status.TASK_ID.fullmatch(tid) or t["kind"] != "run"
            or t["status"] != "succeeded" or t["error_code"] or t["lease_expires_at"] is not None
            or t["worker_id"] != worker["id"] or not worker["host"] or t["worker_host"] != worker["host"]
            or type(t["attempt"]) is not int or t["attempt"] < 0 or not t["adapter"]
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", t["project"] or "")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}", t["repo"] or "")
            or ".." in t["repo"] or ".." in t["project"] or t["push"] != "1" or t["branch_repair"]
            or t["workdir"] or t["psession"] or not s.session_keeps(t)
            or (t["submitter_email"] and not t["submitter_member_id"])):
        return
    finished = _time(t["finished_at"])
    if not (_time(s.now(-s.SESSION_IDLE_DAYS * 86400)) <= finished < _time(s.now(-7200))
            and _time(t["created_at"]) <= _time(t["leased_at"]) <= finished):
        return
    root = continuation.session_root(s, key)
    if (not root or not (key == "continue:" + root["id"] or (
            re.fullmatch(r"std36-[0-9a-f]{32}", key)
            and db.one("SELECT 1 FROM meta WHERE key=?", "std36:first:" + root["id"])))
            or not (continuation.identity(t) or continuation.admin_run(s, t))
            or continuation.mixed_history(s, t)):
        return
    # Only independent projects/<project>/<tid> directories. A named session
    # may even be named like a task. A shared WB checkout can outlive its owner.
    session = s.session_row(t)
    if (not session or session["worker_id"] != worker["id"] or session["adapter"] != t["adapter"]
            or db.one("SELECT 1 FROM project_sessions WHERE project=? AND name=?", t["project"], tid)
            or db.one("SELECT 1 FROM wb_turns WHERE shared_directory=? OR (tid=? AND shared_directory IS NOT NULL)",
                      tid, tid)
            or db.one("SELECT 1 FROM tasks WHERE continued_from=?", tid)
            or db.one(f"""SELECT 1 FROM tasks WHERE session_key=? AND (kind IS NOT 'run' OR workdir IS NOT NULL
                         OR psession IS NOT NULL OR status IS NULL OR status NOT IN {s.TERMINAL}
                         OR rowid > (SELECT rowid FROM tasks WHERE id=?))""", key, tid)
            or db.one("SELECT 1 FROM delivery_runs WHERE tid=?", tid)
            or db.one("SELECT 1 FROM attachments WHERE task_id=? AND status IS NOT 'ready'", tid)):
        return
    result = continuation.result(t)
    pushed = continuation.published(s, t)
    branch = code_delivery.work_branch(t)
    if (not pushed or pushed["branch"] != branch or result.get("branch") != branch
            or not code_delivery.fixed_base(result.get("base_commit"))
            or not code_delivery.fixed_base(result.get("commit_sha"))
            or result.get("task_id", tid) != tid or result.get("repo", t["repo"]) != t["repo"]
            or "outputs_incomplete" in result or result.get("history_unavailable")
            or not code_delivery.valid_push(result.get("push"), branch, result["commit_sha"])):
        return
    outputs = output_receipts(db, tid, result)
    if outputs is None:
        return

    # Never infer a run generation from attempt=0. Even a free requeue can
    # reuse it. Legacy checkouts need one unambiguous lease/start/push chain.
    rows = db.all("""SELECT e.id,e.ts,e.kind,e.payload,l.host FROM events e LEFT JOIN token_leases l ON l.event_id=e.id
                     WHERE e.task_id=? AND e.kind IN ('leased','started','push','lease_returned','requeued',
                     'attachment','failed','cancelled','succeeded') ORDER BY +e.id""", tid)
    events = [r for r in rows if r["kind"] != "attachment"]
    if [r["kind"] for r in events] != ["leased", "started", "push", "succeeded"]:
        return
    lease, start, push, done = events
    info, started, sent = (json.loads(r["payload"]) for r in events[:3])
    gen = db.one("SELECT executor_lease FROM task_progress WHERE task_id=?", tid)
    runs = s._json_list(t["run_attempts"])
    if (len(runs) != 1 or runs[0]["worker_id"] != worker["id"] or runs[0]["leased_at"] != t["leased_at"]
            or lease["host"] != worker["host"] or info["worker_id"] != worker["id"]
            or type(info["attempt"]) is not int or info["attempt"] != t["attempt"]
            or info.get("leased_at", t["leased_at"]) != t["leased_at"] or info["adapter"] != t["adapter"]
            or (gen and gen["executor_lease"] is not None and gen["executor_lease"] != lease["id"])
            or not _time(t["leased_at"]) <= _time(lease["ts"]) <= _time(start["ts"]) <= _time(push["ts"]) <= finished
            or _time(done["ts"]) < finished or started["worker_id"] != worker["id"]
            or started["adapter"] != t["adapter"] or started["branch"] != branch
            or started["run_mode"] != runs[0]["run_mode"] or started["run_mode"] != t["run_mode"]
            or started["repo"]["dir"] != "repo" or started["repo"]["commit"] != result["base_commit"]
            or not code_delivery.valid_push(sent, branch, result["commit_sha"])):
        return
    for row in rows:
        if row["kind"] == "attachment":
            data = json.loads(row["payload"])
            if not isinstance(data, dict) or data.get("error") or data.get("skipped") or data.get("incomplete"):
                return
    relative = f"projects/{t['project']}/{tid}"
    path = PurePosixPath(started["workdir"])
    if (not path.is_absolute() or ".." in path.parts or str(path) != started["workdir"]
            or not str(path).endswith("/" + relative)
            or db.one(f"SELECT 1 FROM tasks WHERE workdir IN (?,?,?,?) AND status NOT IN {s.TERMINAL}",
                      relative, str(path), relative + "/repo", str(path / "repo"))):
        return
    return dict(version=1, task_id=tid, worker_id=worker["id"], attempt=t["attempt"], leased_at=t["leased_at"],
                generation=lease["id"], finished_at=t["finished_at"], project=t["project"], repo=t["repo"],
                directory=hashlib.sha256(str(path).encode()).hexdigest(), scope=scope(t), branch=branch,
                sha=result["commit_sha"], outputs=outputs, checkout=checkout_record(started, t))


def offer(s, tid, worker):
    try:
        t = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
        return _proof(s, t, worker) if t else None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


def authorize(s, tid, worker, proof):
    # Serialize the last check and durable restore point with submission. A
    # continuation wins before this transaction, or inherits the exact SHA.
    with s.db.conn.transaction():
        current = offer(s, tid, s.require_worker(worker))
        if not current or json.dumps(current, sort_keys=True) != json.dumps(proof, sort_keys=True):
            return {}
        key = PREFIX + tid
        pin = json.dumps({k: current[k] for k in ("generation", "scope", "sha", "checkout")}, sort_keys=True)
        s.db.run("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", key, pin)
        if s.db.one("SELECT value FROM meta WHERE key=?", key)["value"] != pin:
            return {}
        return {"authorized": current}


def restore_point(s, parent):
    """Read pins only for direct descendants. Never guess a different base on an unreadable pin."""
    row = s.db.one("SELECT value FROM meta WHERE key=?", PREFIX + parent["id"])
    if row:
        pin = s._json_obj(row["value"]) or {}
        lease = s.db.one("SELECT max(id) generation FROM events WHERE task_id=? AND kind='leased'", parent["id"])
        published = continuation.published(s, parent)
        if (not published or parent["status"] != "succeeded" or pin.get("sha") != published["commit_sha"]
                or not code_delivery.fixed_base(pin["sha"]) or pin.get("scope") != scope(parent)
                or type(pin.get("generation")) is not int
                or pin["generation"] != lease["generation"]):
            raise HTTPException(409, {"error_code": "BAD_CHECKPOINT"})
        # Never infer a larger scope from an unreadable or modified restore point.
        rows = s.db.all("SELECT payload FROM events WHERE task_id=? AND kind='started'", parent["id"])
        try:
            if len(rows) != 1 or checkout_record(json.loads(rows[0]["payload"]), parent) != pin["checkout"]:
                raise ValueError()
        except (KeyError, TypeError, ValueError, AttributeError):
            raise HTTPException(409, {"error_code": "BAD_CHECKPOINT"}) from None
        return pin


def continuation_pin(s, parent, *, optional):
    """A bad archival receipt never supplies a checkout, scope or commit for a fresh turn."""
    try:
        pin = restore_point(s, parent)
    except HTTPException as exc:
        if not optional or not isinstance(exc.detail, dict) or exc.detail.get("error_code") != "BAD_CHECKPOINT":
            raise
        return None
    if optional and pin:
        delivery = s.start_point.delivered(s, parent)
        if not delivery or delivery["commit_sha"] != pin["sha"]:
            return None
    return pin


def restore(s, parent):
    pin = restore_point(s, parent)
    return pin["sha"] if pin else None
