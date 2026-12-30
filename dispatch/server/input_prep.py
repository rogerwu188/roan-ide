"""Large input files of an order, made ready after the order was accepted.

An order that refers to large outputs used to be answered only once every byte had been copied (a tunnel in front
gives up after 100 s: 524, though the order was made), and a lease request then read the copies once more while the
worker waited for its answer; the worker hung up after 40 s and the lease went to nobody. Now the order is answered
at once, a background thread copies the referenced files and checks them, and only then can the order be taken.

input_prep holds one row per such order: preparing -> ready, or failed (the order fails with the reason and
can be put back with retry()). Orders without large files have no row and nothing here touches them. The row
survives a restart: resume() starts unfinished work again.
"""
import asyncio
import hashlib
import threading
import time
from contextlib import closing, suppress
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException

from server import attach, attachment_relay, attachment_store

LARGE_BYTES = 64 << 20          # all input files of one order together
ATTEMPTS = 5                    # of the whole preparation, when the storage is unavailable
DELAYS = (5, 15, 45, 120)       # seconds between them
PART_TRIES = 4                  # of one part, 1 s, 2 s, 4 s apart
RESUME_S = 30
AWAY_S = 30                     # between tries while a mirror cannot reach the main site; these are not counted
AWAY = "暂时连不上主站"
MB = 1 << 20
STAGE = "附件准备中"

SCHEMA = """
CREATE TABLE IF NOT EXISTS input_prep(
 task_id TEXT PRIMARY KEY, state TEXT NOT NULL, total INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 error_code TEXT, error_msg TEXT, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS input_prep_open ON input_prep(state) WHERE state='preparing';
"""
pause = time.sleep


class Stopped(Exception):
    """The order was cancelled, or this server is stopping."""


class Jobs:
    """What this process is preparing (one per DB instance). Threads are daemons: a stop never waits for a copy."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}                       # task id -> its thread
        self.done = {}                         # task id -> bytes finished
        self.room = threading.Semaphore(2)     # each holds one part (32 MB) in memory


def is_large(rows) -> bool:
    return sum(a["size"] for a in rows) >= LARGE_BYTES


def in_background(s, rows, attachment_ids) -> bool:
    """Whether to answer this submission before its referenced files are copied. An order of pictures only may go to
    a picture service that starts at once with its files: that one keeps the direct way."""
    given = [a for i in dict.fromkeys(attachment_ids)
             if (a := s.db.one("SELECT name,mime,size FROM attachments WHERE id=?", i))]
    return is_large([*rows, *given]) and not all(map(s.is_picture, [*rows, *given]))


def row(s, tid):
    return s.db.one("SELECT * FROM input_prep WHERE task_id=?", tid)


def begin(s, tid, total):
    """Inside the caller's transaction; start() follows."""
    s.db.run("""INSERT INTO input_prep(task_id,state,total,updated_at) VALUES(?,'preparing',?,?)
                ON CONFLICT(task_id) DO UPDATE SET state='preparing',total=excluded.total,attempts=0,
                error_code=NULL,error_msg=NULL,updated_at=excluded.updated_at""", tid, total, s.now())


def prepared(s, tid) -> bool:
    return bool(s.db.one("SELECT 1 FROM input_prep WHERE task_id=? AND state='ready'", tid))


def holding(s, tid) -> bool:
    return bool(s.db.one("SELECT 1 FROM input_prep WHERE task_id=? AND state!='ready'", tid))


def text(s, r) -> str:
    done = min(s.db.input_jobs.done.get(r["task_id"], 0), r["total"])
    out = f"{STAGE} {done // MB} / {r['total'] // MB} MB"
    if r["attempts"] and r["error_msg"]:
        out += f"（{r['error_msg']}，第 {r['attempts']}/{ATTEMPTS} 次失败后自动重试）"
    elif r["error_msg"]:
        return attachment_relay.waiting(done // MB, r["total"] // MB)
    return out


def texts(s, ids) -> dict:
    """{task id: text} of those still being prepared, one query for a whole page of orders."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {r["task_id"]: text(s, r) for r in s.db.all(
        f"SELECT * FROM input_prep WHERE state='preparing' AND task_id IN ({marks})", *ids)}


def view(s, t):
    """`input_prep` of a task's detail; None for an order without large files."""
    r = row(s, t["id"])
    if not r:
        return None
    out = {"state": r["state"], "total_bytes": r["total"], "attempts": r["attempts"], "updated_at": r["updated_at"],
           "error_code": r["error_code"], "error_msg": r["error_msg"],
           "can_retry": r["state"] == "failed" and t["status"] == "failed"}
    if r["state"] == "preparing" and t["status"] == "queued":
        out.update(done_bytes=min(s.db.input_jobs.done.get(t["id"], 0), r["total"]), text=text(s, r))
    return out


# ---- storage, one part at a time

def fatal(exc) -> bool:
    """A reason that another try cannot remove: the file is gone, expired or not what was recorded."""
    detail = exc.detail if isinstance(exc, HTTPException) else None
    return isinstance(detail, dict) and detail.get("error_code") not in ("OUTPUT_REF_STORAGE", attachment_store.DOWN)


def tries(fn):
    for n in range(PART_TRIES):
        try:
            return fn()
        except Exception as exc:
            if fatal(exc) or n + 1 == PART_TRIES:
                raise
        pause(2 ** n)


def read(refs, store, a, lo, hi) -> bytes:
    """Bytes lo..hi of one object, through a URL signed for this part."""
    if attachment_store.place(store) == attachment_store.LOCAL:
        if store.head_size(a["key"]) != a["size"]:
            raise refs.error("CHECKSUM", "文件大小不符，请重新生成产物")
        data = b"".join(store.chunks(a["key"], lo, hi - lo))
        if len(data) != hi - lo:
            raise refs.storage_error()
        return data
    url = (store.call("view", a)["url"] if isinstance(store, attachment_relay.Client)
           else store.presign("GET", a["key"], 600))
    with httpx.HTTPTransport(trust_env=False) as transport:
        r = transport.handle_request(httpx.Request("GET", url, headers={
            "Accept-Encoding": "identity", "Range": f"bytes={lo}-{hi - 1}"},
            extensions={"timeout": httpx.Timeout(30).as_dict()}))
        with closing(r):
            if r.status_code == 404:
                raise refs.error("MISSING", "存储中缺少文件，请重新生成产物")
            if r.status_code == 416:
                raise refs.error("CHECKSUM", "文件大小不符，请重新生成产物")
            if r.status_code not in (200, 206):
                raise refs.storage_error()
            total = (r.headers.get("content-range") or "").rpartition("/")[2] if r.status_code == 206 else (
                r.headers.get("content-length") or "")
            if total.isdigit() and int(total) != a["size"]:
                raise refs.error("CHECKSUM", "文件大小不符，请重新生成产物")
            skip, out = lo if r.status_code == 200 else 0, bytearray()   # 200: this storage ignores Range
            for data in r.iter_raw(MB):
                if skip:
                    cut = min(skip, len(data))
                    skip, data = skip - cut, data[cut:]
                out += data[:hi - lo - len(out)]
                if len(out) == hi - lo:
                    break
    if len(out) != hi - lo:
        raise refs.storage_error()
    return bytes(out)


def parts(refs, store, a, alive):
    """(number, bytes) of every part; raises at the end unless the whole is what was recorded."""
    digest = hashlib.sha256()
    for n in range(1, attach.parts_for(a["size"]) + 1):
        alive()
        lo, hi = (n - 1) * attach.PART_SIZE, min(a["size"], n * attach.PART_SIZE)
        data = tries(lambda: read(refs, store, a, lo, hi)) if hi > lo else b""
        digest.update(data)
        yield n, data
    if digest.hexdigest() != a["sha256"]:
        raise refs.error("CHECKSUM", "文件校验失败，请重新生成产物")


def present(refs, store, a) -> None:
    """The object is there with its size (its content was checked when it was prepared)."""
    if a["size"]:
        tries(lambda: read(refs, store, a, 0, 1))


def copy(s, store, a, dest, alive, tick) -> None:
    refs, source = s.refs, s.refs.source(s, a)
    if attach.parts_for(a["size"]) == 1:
        alive()
        refs.copy(store, a, dest, source)
        dest["store"] = attachment_store.place(store)
        return tick(a["size"])
    sent = []
    if isinstance(store, attachment_relay.Client):
        try:
            plan = store.call("begin", dest, size=a["size"], sha=a["sha256"], mime=a["mime"])
        except attach.StorageError:
            store.call("view", dest)           # finished just before a restart: nothing left to send
            return tick(a["size"])
        deadline = datetime.fromtimestamp(plan["deadline"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        dest["expires_at"] = min(dest["expires_at"], deadline)

        def put(n, data):
            url = store.call("parts", dest, numbers=[n])["urls"][str(n)]
            with httpx.HTTPTransport(trust_env=False) as transport, closing(
                    refs.transfer(transport, "PUT", url, data)) as r:
                return r.headers["etag"]

        for n, data in parts(refs, source, a, alive):
            sent.append((n, tries(lambda: put(n, data))))
            tick(len(data))
        if store.call("finish", dest, parts=sent)["size"] != a["size"]:
            raise refs.storage_error()
        return
    key = dest["key"]
    if dest.get("upload_id"):                  # left by a server that stopped in the middle
        if attachment_store.home(dest) != attachment_store.place(store):
            attachment_store.leave(s, attachment_store.home(dest), key, dest["upload_id"])
        else:
            with suppress(Exception):
                store.abort_multipart(key, dest["upload_id"])
    upload = store.start_multipart(key, a["mime"])
    dest["store"] = attachment_store.place(store)
    s.db.run("UPDATE attachments SET upload_id=?,store=? WHERE id=?", upload, dest["store"], dest["id"])
    try:
        for n, data in parts(refs, source, a, alive):
            sent.append((n, tries(lambda: store.request(
                "PUT", key, {"uploadId": upload, "partNumber": n}, data).headers["etag"])))
            tick(len(data))
        store.complete_multipart(key, upload, sent)
        upload = None
        if store.head_size(key) != a["size"]:
            raise refs.storage_error()
    finally:
        if upload:
            with suppress(Exception):
                store.abort_multipart(key, upload)
        s.db.run("UPDATE attachments SET upload_id=NULL WHERE id=? AND status='uploading'", dest["id"])


# ---- one order

def _alive(s, tid):
    if s.shutting_down() or not s.db.one("""SELECT 1 FROM input_prep p JOIN tasks t ON t.id=p.task_id
            WHERE p.task_id=? AND p.state='preparing' AND t.status='queued'""", tid):
        raise Stopped


def prepare(s, tid) -> None:
    """Copy what is not copied yet, check everything, then let the order be taken."""
    refs, jobs = s.refs, s.db.input_jobs
    alive = lambda: _alive(s, tid)
    alive()
    store, saved = refs.client(s), refs.manifest(s, tid)
    origin = dict(zip(saved["copies"], saved["request"]["refs"], strict=True))
    jobs.done[tid] = 0

    def tick(n):
        jobs.done[tid] += n

    rows = s.db.all(f"""SELECT * FROM attachments WHERE task_id=? AND role='input' AND {s.CHOSEN_SQL}
                        ORDER BY created_at, rowid""", tid)
    if sorted(a["id"] for a in rows) != saved["ids"]:
        raise refs.error("MISSING", "输入文件缺失，请核对附件后重新提交")
    for dest in rows:
        if dest["id"] in origin and dest["status"] == "uploading":
            source = s.db.one("SELECT * FROM attachments WHERE id=?", origin[dest["id"]]["attachment_id"])
            refs.validate(s, source)
            copy(s, store, source, dest, alive, tick)
            with s.db.conn.transaction():
                alive()
                s.db.run("""UPDATE attachments SET status='ready',ready_at=?,expires_at=?,upload_id=NULL,store=?
                            WHERE id=? AND status='uploading'""", s.now(), dest["expires_at"],
                         attachment_store.home(dest), dest["id"])
        elif dest["id"] in origin:             # copied and checked before a retry or a restart
            tick(dest["size"])
        else:
            refs.validate(s, dest)
            for _, data in parts(refs, refs.source(s, dest), dest, alive):
                tick(len(data))
    with s.db.conn.transaction():
        alive()
        s.db.run("""UPDATE input_prep SET state='ready',error_code=NULL,error_msg=NULL,updated_at=?
                    WHERE task_id=?""", s.now(), tid)
        s.db.event(tid, "inputs_ready", {"files": len(rows), "bytes": sum(a["size"] for a in rows)})
    s.db.lease_wakeup.notify()


def give_up(s, tid, detail) -> None:
    code, msg = detail["error_code"], detail["error_msg"]
    with s.db.conn.transaction():
        _alive(s, tid)
        s.db.run("UPDATE input_prep SET state='failed',error_code=?,error_msg=?,updated_at=? WHERE task_id=?",
                 code, msg, s.now(), tid)
        s.fail_queued(s.get_task(tid), code, f"附件准备失败：{msg}。原因消除后可在任务详情重试附件，单号不变")


def run(s, tid) -> None:
    try:
        while True:
            try:
                with s.db.input_jobs.room:
                    return prepare(s, tid)
            except Stopped:
                return
            except Exception as exc:
                detail = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else {}
                if gone := attachment_store.said(exc):
                    detail = gone.detail
                if not (detail.get("error_code") and detail.get("error_msg")):
                    detail = s.refs.storage_error().detail      # never the text of a storage exception
                if not fatal(exc) and attachment_relay.away(s):
                    s.db.run("UPDATE input_prep SET error_code=?,error_msg=?,updated_at=? WHERE task_id=?",
                             detail["error_code"], AWAY, s.now(), tid)
                    pause(AWAY_S)
                    continue
                s.db.run("""UPDATE input_prep SET attempts=attempts+1,error_code=?,error_msg=?,updated_at=?
                            WHERE task_id=?""", detail["error_code"], detail["error_msg"], s.now(), tid)
                n = (row(s, tid) or {"attempts": ATTEMPTS})["attempts"]
                print(f"input files of {tid}: {detail['error_code']} (attempt {n})", flush=True)
                if fatal(exc) or n >= ATTEMPTS:
                    return give_up(s, tid, detail)
                pause(DELAYS[min(n, len(DELAYS)) - 1])
    except Stopped:
        pass


def start(s, tid) -> None:
    jobs = s.db.input_jobs

    def work():
        try:
            run(s, tid)
        except Exception as exc:               # the database is closing; resume() finds the row again
            print(f"input files of {tid}: {type(exc).__name__}", flush=True)
        finally:
            with jobs.lock:
                jobs.active.pop(tid, None)
                jobs.done.pop(tid, None)

    with jobs.lock:
        if tid in jobs.active:
            return
        jobs.active[tid] = threading.Thread(target=work, name="input-prep", daemon=True)
        jobs.active[tid].start()


def resume(s) -> None:
    """Start what a restart interrupted; take back the half-made copies of orders that ended meanwhile."""
    for r in s.db.all("""SELECT p.task_id,t.status FROM input_prep p LEFT JOIN tasks t ON t.id=p.task_id
                         WHERE p.state='preparing'"""):
        tid = r["task_id"]
        if r["status"] == "queued":
            start(s, tid)
        elif tid not in s.db.input_jobs.active:
            for a in s.db.all("SELECT * FROM attachments WHERE task_id=? AND role='input' AND status='uploading'", tid):
                with suppress(HTTPException):  # else the reaper takes it when it expires
                    s.drop_attachment(a)
            s.db.run("DELETE FROM input_prep WHERE task_id=? AND state='preparing'", tid)


async def loop(s) -> None:
    while True:
        try:
            await asyncio.to_thread(resume, s)
        except Exception as exc:
            print(f"input files: {type(exc).__name__}", flush=True)
        await asyncio.sleep(RESUME_S)


def retry(s, tid, user) -> dict:
    """Put an order whose files could not be prepared back in the queue, under the same id."""
    t = s.get_task(tid)
    s.may_cancel(user, t)
    with s.db.conn.transaction():
        r = row(s, tid)
        if r and r["state"] == "preparing" and s.get_task(tid)["status"] == "queued":
            return s.task_view(s.get_task(tid))        # a second click
        if not r or r["state"] != "failed" or s.db.run(
                """UPDATE tasks SET status='queued',error_code=NULL,error_msg=NULL,finished_at=NULL
                   WHERE id=? AND kind='run' AND status='failed' AND leased_at IS NULL AND error_code=?""",
                tid, r["error_code"]).rowcount != 1:
            raise HTTPException(409, {"error_code": "NOT_RETRYABLE", "error_msg": "只有附件准备失败的单可以重试附件"})
        begin(s, tid, r["total"])
        s.db.event(tid, "requeued", {"reason": "ATTACHMENTS_RETRY"})
        s.receipts.retry(s.db, tid, s.now(), "ATTACHMENTS_RETRY", None)
    start(s, tid)
    return s.task_view(s.get_task(tid))
