"""Private completion journal and bounded copies of checked snapshots. Never revisit a task directory."""
import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import stat
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from adapters.base import own_secrets, scrub

LIMIT = 512 * 1024
COUNT = 32
TTL = 86400
ITEM = re.compile("[a-f0-9]{64}")
FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def private(st):
    return st.st_uid == os.getuid() and not st.st_mode & 0o077


@contextmanager
def directory(worker, prefix="output-retry-"):
    # Never use a path returned by a server or a file inside the agent's workdir.
    binding = hashlib.sha256((worker.url + "\0" + worker.worker_id).encode()).hexdigest()
    root = worker.state_dir
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    if root.absolute() != root.resolve():
        raise PermissionError()
    parent = os.open(root, FLAGS | os.O_DIRECTORY)
    try:
        st = os.fstat(parent)
        if st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise PermissionError()
        name = prefix + binding
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
        folder = os.open(name, FLAGS | os.O_DIRECTORY, dir_fd=parent)
        try:
            if not private(os.fstat(folder)):
                raise PermissionError()
            yield folder
        finally:
            os.close(folder)
    finally:
        os.close(parent)


def eligible(worker):
    url = urlsplit(worker.url)
    return url.scheme == "https" or url.hostname in ("127.0.0.1", "::1", "localhost")


def save(worker, run, name, snap, private_ids=()):
    import fcntl
    if (not eligible(worker) or not 0 < snap.size <= LIMIT or snap.holds_secret
            or not re.fullmatch(r"[\w. ()-]{1,120}", name) or name.strip(" .") != name
            or name.lower().endswith((".pem", ".key", ".p12", ".pfx", ".env"))
            or name.lower() in ("id_rsa", "id_ed25519", "credentials")
            or any(s and s in name for s in own_secrets())):
        return None
    data = snap.read(0, snap.size)
    if (len(data) != snap.size or hashlib.sha256(data).hexdigest() != snap.sha256
            or any(s and (s in name or s.encode() in data) for s in private_ids)
            or re.search(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", data)):
        return None
    item = hashlib.sha256((run + "\0" + name + "\0" + snap.sha256).encode()).hexdigest()
    with directory(worker) as folder:
        fcntl.flock(folder, fcntl.LOCK_EX)
        if len(os.listdir(folder)) >= COUNT:
            return None
        fd = os.open(item, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(data)
                target.flush()
                os.fsync(target.fileno())
                stamp = seal(os.fstat(target.fileno()))
            os.fsync(folder)
        except OSError:
            os.unlink(item, dir_fd=folder)
            raise
    return dict(item=item, stamp=stamp, name=name, size=snap.size, sha256=snap.sha256)


def seal(st):
    return hashlib.sha256(f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}:{st.st_size}".encode()).hexdigest()


def unchanged(folder, item, before):
    return seal(os.stat(item, dir_fd=folder, follow_symlinks=False)) == seal(before)


async def retry(worker, folder, item):
    """Its file work runs in threads: the event loop is not for a disk that may not answer."""
    def look():
        before = os.stat(item, dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or not private(before) or before.st_nlink != 1:
            return None
        if before.st_mtime + TTL < time.time():
            drop(before)
            return None
        return before if 0 < before.st_size <= LIMIT else None

    def drop(before):
        if unchanged(folder, item, before):
            os.unlink(item, dir_fd=folder)

    def content(before, plan):
        if plan.get("size") != before.st_size or not unchanged(folder, item, before):
            return None
        with os.fdopen(os.open(item, FLAGS, dir_fd=folder), "rb") as f:
            if seal(os.fstat(f.fileno())) != seal(before):
                return None
            data = f.read(LIMIT + 1)
        if (before.st_mtime + TTL <= time.time() or hashlib.sha256(data).hexdigest() != plan.get("sha256")
                or not unchanged(folder, item, before)
                or any(s and s.encode() in data for s in own_secrets())):
            return None
        return base64.b64encode(data).decode()

    before = await asyncio.to_thread(look)
    if before is None:
        return
    body = dict(worker_id=worker.worker_id, item=item, stamp=seal(before))
    response = await worker.post("/w/output-recovery", body)
    if response.status_code != 200:
        return
    plan = response.json()
    if plan.get("ready") is not True:
        data = await asyncio.to_thread(content, before, plan)
        if data is None:
            return
        response = await worker.post("/w/output-recovery", body | {"content": data})
        if response.status_code != 200 or response.json().get("ready") is not True:
            return
    await asyncio.to_thread(drop, before)


# Independent of the small-file count/TTL. Losing an acknowledgement
# (even across a process restart) must never expire a completed answer.
JOURNAL = "completion-retry-"


def identity(tid, body):
    fields = [tid, body["worker_id"], body["attempt"], body["leased_at"], body.get("completion_key")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def journal(worker, tid, body):
    """Atomic replace also lets final metering enrich the pre-flush checkpoint."""
    if not eligible(worker) or not body.get("leased_at") or body.get("attempt") is None:
        return
    item = identity(tid, body)
    data = json.dumps([tid, scrub(body, own_secrets())], ensure_ascii=False).encode()
    with directory(worker, JOURNAL) as folder:
        tmp = "." + os.urandom(16).hex()
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, item, src_dir_fd=folder, dst_dir_fd=folder)
            os.fsync(folder)
            return item, os.stat(item, dir_fd=folder, follow_symlinks=False)
        finally:
            try:
                os.unlink(tmp, dir_fd=folder)
            except FileNotFoundError:
                pass


def acknowledge(worker, ticket):
    item, before = ticket
    try:
        with directory(worker, JOURNAL) as folder:
            if unchanged(folder, item, before):
                os.unlink(item, dir_fd=folder)
                os.fsync(folder)
    except FileNotFoundError:
        pass  # another process received the same acknowledgement during handover


def load_completion(worker, item):
    with directory(worker, JOURNAL) as folder:
        with os.fdopen(os.open(item, FLAGS, dir_fd=folder), "rb") as f:
            before = os.fstat(f.fileno())
            if not stat.S_ISREG(before.st_mode) or not private(before) or before.st_nlink != 1:
                return
            tid, body = json.load(f)
            if (re.fullmatch(r"t_[0-9a-f]{16}", tid) and body["worker_id"] == worker.worker_id
                    and identity(tid, body) == item):
                return tid, body, (item, before)


def pending(worker):
    with directory(worker, JOURNAL) as folder:
        return [name for name in os.listdir(folder) if ITEM.fullmatch(name)]


async def replay(worker):
    for item in await asyncio.to_thread(pending, worker):
        try:
            record = await asyncio.to_thread(load_completion, worker, item)
            if not record:
                continue
            tid, body, ticket = record
            control = getattr(worker, "control", None)
            if tid in getattr(worker, "running", {}) or tid in getattr(control, "peer_ids", ()):
                continue  # the live owner (possibly draining) still has its ordered flush loop
            response = await worker.post(f"/w/tasks/{tid}/complete", body)
            if response.status_code == 200 and response.json().get("ok") is True:
                await asyncio.to_thread(acknowledge, worker, ticket)
                # The run that made the snapshot mark is gone: nobody else removes it.
                from worker import snapshot_marks
                await snapshot_marks.release(worker, logging.info, tid)
            elif (response.status_code == 503 and body.get("executor_lease")
                  and response.json().get("error_code") == "LEASE_RENEW_REQUIRED"):
                owner = {k: body[k] for k in ("worker_id", "attempt", "leased_at", "executor_lease")}
                await worker.renew_once(tid, dict(owner, usage_reconnect=True))
        except Exception:
            continue  # isolate damaged records, interrupted posts and ambiguous acknowledgements


async def sweep(worker, first=None):
    if not eligible(worker):
        return
    await replay(worker)  # /complete authorizes any staged small files below
    if first:
        first.set()  # a slow storage transfer must not delay leasing
    kept = directory(worker)
    folder = await asyncio.to_thread(kept.__enter__)
    try:
        for item in (await asyncio.to_thread(os.listdir, folder))[:COUNT]:
            if ITEM.fullmatch(item):
                try:
                    await retry(worker, folder, item)
                except Exception:
                    continue  # network interruption, removed file, etc. Never log bytes or responses.
    finally:
        kept.__exit__(None, None, None)     # two close() calls


async def start(worker):
    """Give queued completions first chance before this worker polls for more work."""
    first = asyncio.Event()
    worker.background.append(asyncio.create_task(loop(worker, first)))
    try:
        await asyncio.wait_for(first.wait(), 5)
    except asyncio.TimeoutError:
        pass  # a slow report channel cannot hold up the independent control channel


async def loop(worker, first=None):
    while True:
        try:
            control = getattr(worker, "control", None)
            if not control or control.active:
                await sweep(worker, first)
        except Exception:
            pass  # unavailable local state must not stop normal work
        if first:
            first.set()
            first = None
        await asyncio.sleep(15)
