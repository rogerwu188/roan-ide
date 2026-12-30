"""Explicit output snapshots. Only server-derived keys ever reach the site S3 client."""
import hashlib
import json
import re
import sys
import threading
import time
import uuid
from contextlib import closing, suppress
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

from server import attach, attachment_relay, attachment_store, continuation, input_prep


class OutputRef(BaseModel, extra="forbid", frozen=True):
    task_id: str = Field(pattern=r"^t_[0-9a-f]{16}$")
    attachment_id: str = Field(pattern=r"^a_[0-9a-f]{16}$")


def error(code, msg, status=409):
    return HTTPException(status, {"error_code": "OUTPUT_REF_" + code, "error_msg": msg})


def unavailable():
    return error("UNAVAILABLE", "请核对项目、提交人、任务编号、输出文件编号及访问权限。", 404)


def storage_error():
    return error("STORAGE", "本站受控 S3 暂不可用，请检查存储通道后重试", 503)


def client(s):
    try:
        return s.storage()
    except Exception:
        raise storage_error() from None


def source(s, a):
    """The client that reads this file. A file on the storage that is gone fails at once, and says so."""
    if attachment_store.unreachable(s, a):
        raise attachment_store.error()
    try:
        return attachment_store.of(s, a)
    except Exception:
        raise storage_error() from None


def authorized(s, task):
    return (continuation.authorized(s, task) if continuation.identity(task)
            else continuation.admin_run(s, task))


def request(body):
    return dict(refs=[r.model_dump() for r in dict.fromkeys(body.output_refs)],
                attachments=list(dict.fromkeys(body.attachments)))


def manifest(s, tid):
    row = s.db.one("SELECT value FROM meta WHERE key=?", "output-refs:" + tid)
    return json.loads(row["value"]) if row else None


def replay(s, task, body, user):
    saved = manifest(s, task["id"])
    if saved or body.output_refs:
        if (not saved or saved["request"] != request(body)
                or s.task_project(task) != (body.project or s.DEFAULT_PROJECT)):
            raise HTTPException(409, {"error_code": "IDEMPOTENCY_KEY_TAKEN"})
        s.check_turn_owner(task, user)


def validate(s, a):
    if not a or a["status"] != "ready":
        raise error("MISSING", "请确认输出文件已上传且未被删除。")
    try:
        valid = s.remaining_ttl(a, s.LEASE_URL_TTL)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise error("EXPIRED", "文件已过期，请重新生成输出文件。")
    if not 0 <= a["size"] <= s.attach_settings()["max_bytes"] or attach.parts_for(a["size"]) > attach.MAX_PARTS:
        raise error("LIMIT", "文件超过附件大小上限，请缩小输出文件。", 413)
    if not re.fullmatch("[0-9a-f]{64}", a["sha256"] or ""):
        raise error("CHECKSUM", "文件校验信息无效，请重新生成输出文件。")
    try:
        s.check_object(a)
    except Exception:
        raise storage_error() from None


class Plan(Exception):
    """Unwind the tentative submission before any network I/O."""

    def __init__(self, tid, rows):
        super().__init__("stage output references")
        self.tid = tid
        self.rows = rows
        self.files = []
        self.background = False     # large: the order is made first, its files are copied after (input_prep.py)


def source_file(s, task, aid):
    a = s.db.one(f"""SELECT * FROM attachments WHERE id=? AND task_id=? AND role='output'
                     AND {s.CHOSEN_SQL}""", aid, task["id"])
    validate(s, a)
    # The lease this file was uploaded under, not merely the current one: a retried, requeued or resumed
    # task keeps the outputs of its earlier attempts, each owned by the worker that held that attempt.
    if task["kind"] == "media":
        # Media outputs are stored by the server and have no worker lease.
        if task["status"] != "succeeded" or not s.db.one(
                "SELECT 1 FROM media_jobs WHERE task_id=? AND phase='done'", task["id"]):
            raise unavailable()
        worker = "media"
    else:
        worker = lease_worker(s, task["id"], a["created_at"])
    if not worker or a["created_by"] != worker:
        raise unavailable()
    if problem := s.wb_turns.name_problem(s, a["name"]):
        raise error("NAME", f"输出文件名{problem}，无法转存。请更名后重新生成。", 422)
    # We already checked who produced this file. Checking the task's current
    # lease here would reject server-generated files and earlier attempts.
    if not s.wb_turns.ready_file(s, a):
        raise unavailable()
    return a


def lease_worker(s, tid, created_at):
    """The worker that held the task when the file was created (latest lease event not after it)."""
    row = s.db.one("""SELECT payload FROM events WHERE task_id=? AND kind='leased' AND ts<=?
                      ORDER BY id DESC LIMIT 1""", tid, created_at or "")
    try:
        return json.loads(row["payload"]).get("worker_id") if row else None
    except (TypeError, ValueError, AttributeError):
        return None


def prepare(s, body, user, project, tid, staged):
    rows = []
    for ref in dict.fromkeys(body.output_refs):
        try:
            task = s.get_task(ref.task_id)
            s.project_allowed(user, project)
            s.check_turn_owner(task, user)
            if (task.get("local_snapshot") or s.task_project(task) != project
                    or task["kind"] not in s.OUTPUT_KINDS or not authorized(s, task)):
                raise unavailable()
        except HTTPException:
            raise unavailable() from None
        a = source_file(s, task, ref.attachment_id)
        rows.append(a)
    if not staged:
        raise Plan(tid, rows)
    if tid != staged.tid or rows != staged.rows:
        raise error("CHANGED", "来源或草稿已变化，请核对后重试")


def transfer(transport, method, url, data=None, headers=None):
    # Only the local site signer or authenticated relay supplies URLs. The raw transport
    # avoids proxy inheritance, redirect handling and HTTP client logging of signed queries.
    req = httpx.Request(method, url, content=data, headers=headers,
                        extensions={"timeout": httpx.Timeout(30).as_dict()})
    response = transport.handle_request(req)
    if response.status_code != 200:
        response.close()
        if method == "GET" and response.status_code == 404:
            raise error("MISSING", "存储中缺少文件，请重新生成输出文件。")
        raise storage_error()
    return response


def _read(store, a):
    if attachment_store.place(store) == attachment_store.LOCAL:
        yield from store.chunks(a["key"], block=attach.PART_SIZE)
        return
    if isinstance(store, attachment_relay.Client):
        url = store.call("view", a)["url"]
    else:
        url = store.presign("GET", a["key"], 60)
    with httpx.HTTPTransport(trust_env=False) as transport, closing(
            transfer(transport, "GET", url, headers={"Accept-Encoding": "identity"})) as response:
        yield from response.iter_raw(attach.PART_SIZE)


def chunks(store, a):
    digest = hashlib.sha256()
    size = 0
    for data in _read(store, a):
        size += len(data)
        if size > a["size"]:
            raise error("CHECKSUM", "文件大小不符，请重新生成输出文件。")
        digest.update(data)
        yield data
    if size != a["size"] or digest.hexdigest() != a["sha256"]:
        raise error("CHECKSUM", "文件校验失败，请重新生成输出文件。")
    if not size:
        yield b""


def relay_copy(store, a, dest, source=None):
    upload = store.call("begin", dest, size=a["size"], sha=a["sha256"], mime=a["mime"])
    deadline = datetime.fromtimestamp(upload["deadline"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    dest["expires_at"] = min(dest["expires_at"], deadline)
    parts = []
    with httpx.HTTPTransport(trust_env=False) as transport:
        for n, data in enumerate(chunks(source or store, a), 1):
            if upload.get("multipart"):
                url = store.call("parts", dest, numbers=[n])["urls"][str(n)]
                with closing(transfer(transport, "PUT", url, data)) as r:
                    parts.append((n, r.headers["etag"]))
            else:
                transfer(transport, "PUT", upload["url"], data, upload["headers"]).close()
    if store.call("finish", dest, parts=parts)["size"] != a["size"]:
        raise storage_error()


def copy(store, a, dest, source=None):
    """source: where `a` is, when not in the storage that is written to."""
    if isinstance(store, attachment_relay.Client):
        return relay_copy(store, a, dest, source)
    key = dest["key"]
    upload = None
    try:
        parts = []
        if attach.parts_for(a["size"]) > 1:
            upload = store.start_multipart(key, a["mime"])
        for n, data in enumerate(chunks(source or store, a), 1):
            if upload:
                r = store.request("PUT", key, {"uploadId": upload, "partNumber": n}, data)
                parts.append((n, r.headers["etag"]))
            else:
                store.request("PUT", key, body=data, content_type=a["mime"])
        if upload:
            store.complete_multipart(key, upload, parts)
            upload = None
        if store.head_size(key) != a["size"]:
            raise storage_error()
    finally:
        if upload:
            with suppress(Exception):
                store.abort_multipart(key, upload)


def submit(s, operation, body, user):
    try:
        return operation(body, user)
    except Plan as plan:
        staged = plan
    tid, rows = staged.tid, staged.rows
    store = client(s)
    here = attachment_store.place(store)
    if input_prep.in_background(s, rows, body.attachments):
        for a in rows:
            aid = "a_" + uuid.uuid4().hex[:16]
            staged.files.append(dict(a, id=aid, key=s.attachment_key(tid, aid, a["name"]), task_id=tid, store=here))
        staged.background = True
        out = operation(body, user, staged)
        if input_prep.holding(s, out["id"]):
            input_prep.start(s, out["id"])
        return out
    try:
        try:
            for a in rows:
                aid = "a_" + uuid.uuid4().hex[:16]
                key = s.attachment_key(tid, aid, a["name"])
                staged.files.append(dict(a, id=aid, key=key, task_id=tid, store=here))
                copy(store, a, staged.files[-1], source(s, a))
        except HTTPException:
            raise
        except Exception as exc:
            raise attachment_store.said(exc) or storage_error() from None
        return operation(body, user, staged)
    finally:
        for a in staged.files:
            # A concurrent winner has its own random ids. Never remove a committed copy.
            if not s.db.one("SELECT 1 FROM attachments WHERE id=?", a["id"]):
                with suppress(Exception):
                    if isinstance(store, attachment_relay.Client):
                        store.call("drop", a)
                    else:
                        store.delete(a["key"])


def bind(s, staged, body, user, tid):
    stamp = s.now()
    deadline = s.now(s.attach_settings()["ttl_days"] * 86400)
    for a in staged.files:
        validate(s, a)
        s.db.run("""INSERT INTO attachments(id,task_id,role,name,size,mime,sha256,key,status,created_by,
                  created_at,ready_at,expires_at,store) VALUES(?,?,'input',?,?,?,?,?,?,?,?,?,?,?)""",
                 a["id"], tid, a["name"], a["size"], a["mime"], a["sha256"], a["key"],
                 "uploading" if staged.background else "ready", s.input_owner(user), stamp,
                 None if staged.background else stamp, min(a["expires_at"], deadline),
                 attachment_store.home(a))
    ids = set(body.attachments) | {a["id"] for a in staged.files}
    s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", "wb-sel:" + tid, json.dumps(sorted(ids)))
    s.db.run("INSERT INTO meta(key,value) VALUES(?,?)", "output-refs:" + tid,
             json.dumps(dict(request=request(body), ids=sorted(ids), copies=[a["id"] for a in staged.files])))
    if staged.background:
        input_prep.begin(s, tid, s.db.one("""SELECT sum(size) n FROM attachments WHERE id IN
                                             (SELECT value FROM json_each(?))""", json.dumps(sorted(ids)))["n"])


def check_inputs(s, t, saved):
    if not authorized(s, t):
        raise unavailable()
    rows = s.db.all(f"""SELECT * FROM attachments WHERE task_id=? AND role='input'
                        AND {s.CHOSEN_SQL} ORDER BY created_at, rowid""", t["id"])
    if sorted(a["id"] for a in rows) != saved["ids"]:
        raise error("MISSING", "输入文件缺失，请核对附件后重新提交")
    for a in rows:
        validate(s, a)
    files = {a["id"]: a for a in rows}
    for ref, aid in zip(saved["request"]["refs"], saved["copies"], strict=True):
        source = s.db.one("SELECT * FROM tasks WHERE id=?", ref["task_id"])
        if not source and s.db.one("""SELECT 1 FROM retained_inputs WHERE owner=? AND source=?
                                      AND aid=? AND copy_id=?""", t["id"], ref["task_id"], ref["attachment_id"], aid):
            continue  # immutable, already validated copy; authorization of its own task was checked above
        if (not source or source["kind"] not in s.OUTPUT_KINDS or s.task_project(source) != s.task_project(t)
                or continuation.identity(source) != continuation.identity(t) or not authorized(s, source)):
            raise unavailable()
        original = source_file(s, source, ref["attachment_id"])
        if any(original[k] != files[aid][k] for k in ("name", "size", "sha256")):
            raise error("CHECKSUM", "来源与副本不一致，请重新生成输出文件。")
    return rows


def verify(store, rows):
    try:
        for a in rows:
            for _ in chunks(store, a):
                pass
    except HTTPException:
        raise
    except Exception as exc:
        raise attachment_store.said(exc) or storage_error() from None


PARK_S = 600
AWAY_S = 10     # between two looks for a main site that does not answer; orders with references wait meanwhile


class InFlight:
    """Per DB instance, shared even by polls on different event loops. No result cache."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.away_until = 0.0
        self.parked = {}    # finished checks whose poll was too old to answer, for the next poll

    def take(self, tid, batch):
        """The parked check of exactly this round of the order, reserved for the caller; else None."""
        with self.lock:
            for old in [k for k, c in self.parked.items() if time.monotonic() - c.parked_at > PARK_S]:
                del self.parked[old]
            check = self.parked.pop(tid, None)
            if not check or check.batch != batch or tid in self.active:
                return None
            check.released = False
            self.active[tid] = check.batch
            return check


def away(s) -> bool:
    """The last check found nobody at the main site: such orders are passed over, the others go out."""
    return time.monotonic() < s.db.ref_checks.away_until


def snapshot(s, task, saved):
    # A free retry or returned lease need not change attempt, or even the clock.
    event = s.db.one("""SELECT max(+id) AS seq FROM events WHERE task_id=?
                        AND kind IN ('queued','leased','requeued','lease_returned')""", task["id"])
    return (task["id"], s.task_project(task), continuation.identity(task), task.get("submitter_member_id"),
            task["attempt"], task["leased_at"], task["queued_at"], task["stops"], event["seq"], saved)


class Preflight(Exception):
    """One poll owns verification through the subsequent admission pass and lease commit."""

    def __init__(self, registry, tid, generation, rows):
        super().__init__("verify output references")
        self.registry = registry
        self.tid = tid
        self.rows = rows
        self.batch = generation, rows
        self.inputs = None
        self.failure = None
        self.reading = False
        self.released = False

    def reserve(self):
        with self.registry.lock:
            if self.registry.active.get(self.tid) == self.batch:
                return False
            self.registry.active[self.tid] = self.batch
            return True

    def _discard_if_done(self):
        # An earlier generation must not remove a replacement owner.
        if self.released and not self.reading and self.registry.active.get(self.tid) is self.batch:
            del self.registry.active[self.tid]

    def release(self):
        with self.registry.lock:
            self.released = True
            self._discard_if_done()

    def park(self):
        """The poll that paid for this check is too old to carry a lease: keep the result for the next one."""
        with self.registry.lock:
            if self.inputs is not None or self.failure:
                self.parked_at = time.monotonic()
                self.registry.parked[self.tid] = self
        self.release()

    def _wait(self):
        """Not a verdict on the files. The order stays queued and is checked from the start after a pause;
        storage_health.release_held() ends it if the main site answers but cannot hand out the files."""
        self.inputs = None
        self.registry.away_until = time.monotonic() + AWAY_S

    def matches(self, s, task, saved, rows):
        with self.registry.lock:
            owner = self.registry is s.db.ref_checks and self.registry.active.get(self.tid) is self.batch
        return owner and self.batch == (snapshot(s, task, saved), rows)

    def run(self, s):
        # Cancelling an await does not stop a running thread. Retain exclusion
        # until that read exits, but never let its result update the DB here.
        with self.registry.lock:
            if self.released or self.registry.active.get(self.tid) is not self.batch:
                return
            self.reading = True
        cuts = attachment_relay.cuts
        try:
            if self.failure:
                return
            if self.inputs is None:     # else a parked result: only the links are signed again
                client(s)
                if input_prep.prepared(s, self.tid):   # large files were read through once, before the order could go
                    for a in self.rows:
                        input_prep.present(sys.modules[__name__], source(s, a), a)
                else:
                    for where in dict.fromkeys(map(attachment_store.home, self.rows)):
                        rows = [a for a in self.rows if attachment_store.home(a) == where]
                        verify(source(s, rows[0]), rows)
            self.inputs = [s.attach_view(a, s.LEASE_URL_TTL) for a in self.rows]
            if any(not a.get("url") for a in self.inputs):
                self.failure = storage_error().detail
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            if detail.get("error_code") == attachment_store.DOWN:
                raise       # the order waits a little; storage_health.release_held() ends it with the reason
            code = str(detail.get("error_code"))
            if attachment_relay.cuts != cuts and (code == "OUTPUT_REF_STORAGE" or not code.startswith("OUTPUT_REF_")):
                self._wait()
            elif code.startswith("OUTPUT_REF_") and detail.get("error_msg"):
                self.failure = detail
            else:
                self.failure = storage_error().detail
        except Exception:
            if attachment_relay.cuts == cuts:
                raise storage_error() from None
            self._wait()
        finally:
            with self.registry.lock:
                self.reading = False
                self._discard_if_done()


def lease_inputs(s, task, saved, checked):
    """Return signed inputs only to their owner. Contending polls scan the rest of the queue."""
    tid = task["id"]
    with s.db.conn.transaction():
        current = s.db.one("SELECT * FROM tasks WHERE id=? AND status='queued'", tid)
        if not current or manifest(s, tid) != saved:
            return None
        try:
            rows = check_inputs(s, current, saved)
        except HTTPException as exc:
            s.fail_queued(current, exc.detail["error_code"], exc.detail["error_msg"])
            return None
        if checked and checked.tid == tid:
            if not checked.matches(s, current, saved, rows):
                return None
            if checked.failure:
                s.fail_queued(current, checked.failure["error_code"], checked.failure["error_msg"])
                return None
            return checked.inputs
        large = input_prep.is_large(rows) and not input_prep.prepared(s, tid)
        if large:       # queued before this version: never read through while a worker waits for its answer
            input_prep.begin(s, tid, sum(a["size"] for a in rows))
        else:
            generation = snapshot(s, current, saved)
            check = s.db.ref_checks.take(tid, (generation, rows))
            if not check:
                check = Preflight(s.db.ref_checks, tid, generation, rows)
                if not check.reserve():
                    return None
    if large:
        input_prep.start(s, tid)
        return None
    raise check
