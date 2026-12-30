"""One private workspace per task. No attachment rows or dispatcher download URLs."""
import hashlib
import json
import re
import secrets

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Literal

from common.work_snapshot import FEATURE, MAX_BYTES
from server import attachment_relay, attachment_store, mirror_storage, quota_text, receipts

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_snapshots(
 id TEXT PRIMARY KEY, tid TEXT NOT NULL, generation INTEGER NOT NULL, scope TEXT NOT NULL,
 state TEXT NOT NULL, at TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
 tree TEXT NOT NULL, notes TEXT NOT NULL, dropped TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS snapshot_current ON work_snapshots(tid) WHERE state='current';
CREATE INDEX IF NOT EXISTS snapshots_task ON work_snapshots(tid,state);
"""
KEEP_SECONDS = 3 * 86400


class Request(BaseModel, extra="forbid"):
    worker_id: str
    leased_at: str
    attempt: int
    executor_lease: int
    progress_proof: str = Field(pattern="^[a-f0-9]{64}$")
    action: Literal["prepare", "commit", "clear", "notes", "download", "report"]
    id: str = Field(default="", pattern="^[a-f0-9]{32}$")
    sha256: str = Field(default="", pattern="^[a-f0-9]{64}$")
    tree: str = Field(default="", pattern="^[a-f0-9]{64}$")
    size: int = Field(default=0, ge=0, le=MAX_BYTES)
    notes: list[str] = Field(default_factory=list, max_length=8)
    dropped: list[str] = Field(default_factory=list, max_length=100)
    outcome: Literal["restored", "download", "corrupt", "unpack"] | None = None


def require(ok):
    if not ok:
        raise HTTPException(409, {"error_code": "INVALID_SNAPSHOT_LEASE"})


def current(db, tid):
    return db.one("SELECT * FROM work_snapshots WHERE tid=? AND state='current'", tid)


def waiting(db, statuses):
    """{tid: whether its snapshot may still be handed to another machine}. Only a new lease of the same order gets one
    (offer), and an ended order is never leased again: what is kept of it until reap() waits for nobody."""
    live = [tid for tid, status in statuses.items() if status not in ("succeeded", "failed", "cancelled")]
    marks = ",".join("?" * len(live))
    held = {r["tid"] for r in db.all(f"SELECT tid FROM work_snapshots WHERE state='current' AND tid IN ({marks})",
                                     *live)} if live else set()
    return {tid: tid in held for tid in statuses}


def owner(s, tid, body):
    # The proof and event id rotate even for retries that reuse worker, attempt and timestamp.
    t = s.owned_task(tid, body)
    require(t and not t.get("local_snapshot") and not t["repo"] and not t["internal_job"] and (t["lease_expires_at"] or "") > s.now())
    row = s.db.one("SELECT executor_lease,proof FROM task_progress WHERE task_id=?", tid)
    require(row and row["executor_lease"] == body.executor_lease and row["proof"]
            and secrets.compare_digest(row["proof"], hashlib.sha256(body.progress_proof.encode()).hexdigest()))
    return t


def offer(s, out, stops):
    info = {}
    row = stops and current(s.db, out["id"])
    if row:
        try:
            if row["scope"] != mirror_storage.scope(s.storage_conf()):
                row = None
        except mirror_storage.StorageError:
            row = None
    if row and row["generation"] < out["executor_lease"]:
        info = {k: row[k] for k in ("id", "size", "sha256", "tree", "at")}
        info["notes"] = json.loads(row["notes"])
        info["dropped"] = json.loads(row["dropped"])
    out[FEATURE] = info


def storage(s, row, action):
    scope = mirror_storage.scope(s.storage_conf())
    require(row["scope"] == scope)
    if attachment_store.home(row) == attachment_store.LOCAL:
        store = s.storage_at(attachment_store.LOCAL)
        key = attachment_relay.snapshot_key(scope, row["tid"], row["id"])
        if action == "put":
            return {"url": store.presign("PUT", key, 60)}
        if action == "get":
            return {"chunks": store.chunks(key)}
        if action == "size":
            return {"size": store.head_size(key)}
        require(action == "delete")
        store.delete(key)
        return {}
    store = s.storage()
    if isinstance(store, attachment_relay.Client):
        return attachment_relay.exchange(dict(op="snapshot", action=action, task=row["tid"], id=row["id"]))
    return attachment_relay.snapshot_act(s, attachment_store.home(row),
                                         attachment_relay.snapshot_key(scope, row["tid"], row["id"]), action)


def reap(s, tid=None):
    """Network IO outside the writer. Failed deletes and interrupted uploads stay in the ledger for retry."""
    rows = s.db.all("""SELECT w.* FROM work_snapshots w LEFT JOIN tasks t ON t.id=w.tid
        WHERE (? IS NULL OR w.tid=?) AND (w.state='retired'
            OR (w.state='pending' AND w.at<?) OR t.id IS NULL OR t.status='succeeded'
            OR (t.status IN ('failed','cancelled') AND t.finished_at<=?))
        ORDER BY w.at LIMIT 100""", tid, tid, s.now(-900), s.now(-KEEP_SECONDS))
    for row in rows:
        try:
            with s.db.conn.transaction():
                # Never promote a stale pending upload while its delete is in flight.
                if not s.db.run("UPDATE work_snapshots SET state='retired' WHERE id=? AND state=?",
                                row["id"], row["state"]).rowcount:
                    continue
            storage(s, row, "delete")
            s.db.run("DELETE FROM work_snapshots WHERE id=? AND state='retired'", row["id"])
        except Exception as exc:
            print(f"snapshot delete deferred: {type(exc).__name__}", flush=True)


def migrated_chunks(path):
    with path.open("rb") as f:
        while chunk := f.read(512 << 10):
            yield chunk


def download(s, tid, body, row):
    # Keep even a short-lived storage GET URL inside the scheduler. Check the lease again
    # as data leaves, including after a slow first byte from the store.
    from server.site_migration import local_file

    if path := local_file(row):
        require(row["scope"] == mirror_storage.scope(s.storage_conf()))
        source = {"chunks": migrated_chunks(path)}
    else:
        source = storage(s, row, "get")

    def chunks():
        if "chunks" in source:
            yield from source["chunks"]
            return
        with httpx.stream("GET", source["url"], timeout=30, headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code == 200:
                yield from response.iter_raw(512 << 10)

    def stream():
        sent = 0
        try:
            for chunk in chunks():
                sent += len(chunk)
                if sent > row["size"]:
                    return
                owner(s, tid, body)
                yield chunk
        except (OSError, httpx.HTTPError, HTTPException, mirror_storage.StorageError):
            return  # worker verifies byte count and digest and reports the failure

    return StreamingResponse(stream(), media_type="application/octet-stream",
                             headers={"Cache-Control": "private, no-store"})


def handle(s, tid, body):
    db = s.db
    action = body.action
    if any(len(x) > 512 for x in body.notes + body.dropped):
        raise HTTPException(400, "invalid snapshot metadata")
    with db.conn.transaction():
        t = owner(s, tid, body)
        if action == "prepare":
            require(body.size and body.sha256 and body.tree)
            store = s.storage()
            if attachment_store.place(store) == attachment_store.LOCAL:
                store.check_space(body.size)
            row = dict(id=secrets.token_hex(16), tid=tid, scope=mirror_storage.scope(s.storage_conf()),
                       store=attachment_store.place(store))
            db.run("""INSERT INTO work_snapshots(id,tid,generation,scope,state,at,size,sha256,tree,notes,dropped,store)
                      VALUES(?,?,?,?,'pending',?,?,?,?,?,?,?)""",
                   row["id"], tid, body.executor_lease, row["scope"], s.now(), body.size,
                   body.sha256, body.tree, json.dumps(body.notes), json.dumps(body.dropped), row["store"])
        elif action == "commit":
            row = db.one("SELECT * FROM work_snapshots WHERE id=? AND tid=? AND generation=? AND state='pending'",
                         body.id, tid, body.executor_lease)
            require(row)
        elif action == "clear":
            db.run("UPDATE work_snapshots SET state='retired' WHERE tid=? AND state='current'", tid)
            if body.dropped:
                db.event(tid, "snapshot_skipped", {"dropped": body.dropped})
        else:
            row = current(db, tid)
            require(row and row["id"] == body.id)
            if action == "notes":
                db.run("UPDATE work_snapshots SET notes=?,dropped=? WHERE id=?",
                       json.dumps(body.notes), json.dumps(body.dropped), body.id)
                return {"ok": True}
            require(row["generation"] < body.executor_lease and s._json_list(t["stops"]))
            if action == "report":
                return report(s, t, body.outcome, row["at"])

    if action == "prepare":
        return dict(id=row["id"], **storage(s, row, "put"))
    if action == "download":
        return download(s, tid, body, row)
    if action == "commit":
        require(storage(s, row, "size")["size"] == row["size"])
        with db.conn.transaction():
            owner(s, tid, body)
            # No superseded upload, including from the same lease, may roll the tree back.
            require(not db.one("""SELECT 1 FROM work_snapshots WHERE tid=? AND state='current'
                                   AND at>?""", tid, row["at"]))
            db.run("UPDATE work_snapshots SET state='retired' WHERE tid=? AND state='current'", tid)
            require(db.run("UPDATE work_snapshots SET state='current' WHERE id=? AND state='pending'",
                           row["id"]).rowcount)
    reap(s, tid)
    return {"ok": True}


OUTCOMES = {"restored": "进度已恢复", "download": "进度包下载失败，已重新开始",
            "corrupt": "进度包校验失败，已重新开始",
            "unpack": "无法安全恢复文件，已重新开始"}


def report(s, task, outcome, at):
    require(outcome in OUTCOMES)
    stops = s._json_list(task["stops"])
    note = OUTCOMES[outcome]
    stops[-1].update(resumed=outcome == "restored", snapshot_at=at, resume_note=note)
    s.db.run("UPDATE tasks SET stops=? WHERE id=?", json.dumps(stops, ensure_ascii=False), task["id"])
    receipts.snapshot_note(s.db, task["id"], note)
    return {"ok": True}


REASONS = {
    "QUOTA": "额度已用完", "MODEL_LIMIT": "模型额度已用完", "PROVIDER": "服务方故障",
    "CHANNEL_BUDGET": "API 通道额度已用完", "CONTENT_BLOCKED": "内容政策拦截",
    "LEASE_EXPIRED": "离线", "WORKER_STOPPING": "工位停机", "WORKER_UPGRADE": "工位升级",
    "MEM_PRESSURE": "内存不足", "AGENT_SIGTERM": "执行器中断", "NO_PROGRESS": "长时间无进展",
    "RUN_TIMEOUT": "运行超时", "MODEL_UNAVAILABLE": "指定模型不可用",
}


def stopped(db, task, stop):
    if task.get("repo") or task.get("internal_job"):
        return
    row = current(db, task["id"])
    stop.update(resumed=False, snapshot_at=row["at"] if row else None)
    if row and (dropped := json.loads(row["dropped"])):
        stop["snapshot_dropped"] = dropped


def _machine(record):
    label = record.get("worker_label") or ""
    if match := re.match(r"\d+#", label):
        return match[0]
    wid = record.get("worker_id") or ""
    return wid.rpartition(":")[0] or wid


def annotate(task):
    """Only a change of host counts. A retry may keep both its worker and attempt number."""
    if task.get("repo") or task.get("kind") != "run" or not task.get("stops"):
        return
    stops = task["stops"]
    moves = []
    for stop, dest in zip(stops, stops[1:] + [task]):
        stop.setdefault("resumed", False)
        stop.setdefault("snapshot_at", None)
        before, after = _machine(stop), _machine(dest)
        if before and after and before != after:
            why = REASONS.get(stop.get("reason"), "任务中断")
            if stop.get("reason") == "QUOTA" and (notice := quota_text.NOTICE.search(stop.get("detail") or "")):
                why = notice[0]
            moves.append((before, why, after, stop))
    if moves:
        _, _, last, stop = moves[-1]
        route = " → ".join([f"{host} {why}" for host, why, _, _ in moves] + [last])
        note = stop.get("resume_note") or ("进度已恢复" if stop["resumed"] else "进度未恢复")
        if stop.get("snapshot_at") and not stop.get("resume_note") and stop is stops[-1] and task["status"] == "leased":
            note = "正在恢复进度"
        task["machine_changes"] = len(moves)
        count = f"已切换机器 {len(moves)} 次"
        task["machine_change_note"] = f"{count}：{route}，{note}"
