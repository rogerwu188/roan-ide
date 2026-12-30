"""One low-priority, paged sweep per worker start. No agent, checkout or lease is launched."""
import asyncio
import os
import time
from pathlib import Path

from common import output_note
from worker import attachments, cleanup


def busy(worker):
    control = getattr(worker, "control", None)
    return bool(worker.running or worker.busy_dirs or worker.stopping or
                (control and (not control.active or control.peer_ids or control.yielding)))


def local(root, item):
    """Only this worker's recorded directory, never a link or a path outside the work root."""
    path = Path(item["workdir"])
    if not cleanup.inside(root, path):
        return
    parts = path.relative_to(root).parts
    if len(parts) != 1 and not (len(parts) == 3 and parts[0] == "projects"):
        return
    if cleanup.TASK.fullmatch(path.name) and cleanup.task_id_of(path.name) != item["id"]:
        return
    out = path / attachments.OUT_DIR
    if not cleanup.inside(root, out):
        return
    try:
        with os.scandir(out) as entries:
            if any(e.name not in attachments.IGNORED_DIRS and e.is_dir(follow_symlinks=False) for e in entries):
                return path
    except OSError:
        return


async def recover(worker, item, path):
    tid, wid = item["id"], worker.worker_id
    owner = dict(worker_id=wid, attempt=item["attempt"], leased_at=item["leased_at"])
    base = f"/w/tasks/{tid}/folder-backfill"
    r = await worker.post(base, owner)
    if r.status_code != 200:
        return
    grant = r.json()
    dest = base + "/" + grant["ticket"]
    reasons, tally = [], {}

    async def post(route, body):
        while busy(worker):
            if worker.stopping:
                raise asyncio.CancelledError
            await asyncio.sleep(5)
        return await worker.post(dest + route.removeprefix(f"/w/tasks/{tid}"), body)

    async def emit(kind, payload):
        if payload.get("skipped"):
            reasons.append(output_note.describe(payload))

    async def failed(name, snap, transient, detail):
        reasons.append(output_note.describe(dict(name=name, size=snap.size)))

    def yield_to_orders():
        while busy(worker):
            if worker.stopping:
                raise OSError
            time.sleep(1)

    try:
        if not cleanup.inside(worker.work_root, path / attachments.OUT_DIR):
            raise OSError
        await attachments.upload_outputs(path, post, tid, wid, grant["limit"], emit, failed,
                                         tally=tally, folders_only=True, background=yield_to_orders)
    except Exception:
        reasons.append("文件夹无法读取或上传")
    missing = tally.get("total", 0) - tally.get("uploaded", 0)
    if tally.get("archive_uploaded"):
        missing -= tally["packed"]
    report = dict(worker_id=wid, missing=max(missing, len(reasons)), reasons=reasons[:3],
                  folder_hashes=tally.get("folder_hashes", {}))
    await attachments.UploadRetry().call(worker.post, dest + "/finish", report)


async def sweep(worker):
    after = ""
    while not worker.stopping:
        if busy(worker):
            return False
        r = await worker.post("/w/folder-backfill", {"worker_id": worker.worker_id, "after": after})
        if r.status_code in (404, 405, 409):
            return True
        r.raise_for_status()
        page = r.json()
        for item in page["candidates"]:
            if busy(worker):
                return False
            path = await asyncio.to_thread(local, worker.work_root, item)
            if not path:
                continue
            if busy(worker) or path.name in worker.cleaning:
                return False
            await recover(worker, item, path)
        after = page["after"]
        if not after:
            return True
        await asyncio.sleep(1)


async def loop(worker):
    while not worker.stopping:
        await asyncio.sleep(60)
        try:
            if await sweep(worker):
                return
        except Exception:
            continue  # old server or interrupted connection, never affect normal orders
