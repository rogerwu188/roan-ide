"""Unpushed work with no remote to go to (2026-12-23, 示例工位): one git bundle a repository, sent to the ordering side as an
output file of the finished task (server/rescue_bundle.py). The directory goes only after the stored size was read back."""
import asyncio
import hashlib
import re
import time
from pathlib import Path

from worker.clean_policy import Keep

SECONDS = 300          # one bundle, all of its requests


def name_for(directory: str, number: int = 1, suffix: str = ".bundle") -> str:
    return f"未推送改动-{directory}" + (f"-{number}" if number > 1 else "") + suffix


def failed(why: str) -> Keep:
    return Keep("upload_failed", f"bundle not uploaded: {why}")


async def upload(post, worker_id: str, tid: str, path: Path, name: str, put=None) -> None:
    """Returns once the server has read the whole file's size back from its storage; Keep otherwise.
    put(url, path, offset, length, mime): the upload itself, when the caller cannot reach storage directly
    (the cleaner process asks its parent to forward it)."""
    import httpx                       # not for everybody who only imports the cleanup rules
    from worker import attachments, cloud_space
    digest = hashlib.sha256()
    strict = bool(re.search(r"-r[0-9a-f]{16}(?:-p[0-9]{6})?\.", name))

    def measure():                     # this coroutine runs on the worker's event loop; a bundle has gigabytes
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        return path.stat().st_size
    size = await asyncio.to_thread(measure)
    route, ends = f"/w/tasks/{tid}/rescue", time.monotonic() + SECONDS

    async def ask(where, body, want):
        if time.monotonic() > ends:
            raise failed(f"not done within {SECONDS}s")
        r = await post(where, {"worker_id": worker_id, **body})
        if r.status_code != want:
            if strict and r.status_code == 409 and cloud_space._error_code(r) in (
                    "RESCUE_READBACK_FAILED", "SIZE_MISMATCH", "NOT_UPLOADED"):
                raise Keep("rescue_verify")
            raise failed(f"server answered {r.status_code}")
        return r.json()

    def piece(offset, length):
        with path.open("rb") as stream:
            stream.seek(offset)
            return stream.read(length)

    def send_piece(offset, length, mime):
        if put is not None:
            return put(url, str(path), offset, length, mime)
        return attachments._put(url, piece(offset, length), mime)
    try:
        row = await ask(route, {"name": name, "size": size, "sha256": digest.hexdigest(),
                                "mime": "application/octet-stream"}, 201)
        plan, parts = row.get("upload"), None
        if plan and plan.get("multipart"):
            parts = []
            for n in range(1, plan["parts"] + 1):
                urls = (await ask(f"{route}/{row['id']}/parts", {"numbers": [n]}, 200))["urls"]
                url = urls[str(n)]
                parts.append({"n": n, "etag": await asyncio.to_thread(
                    send_piece, (n - 1) * plan["part_size"], plan["part_size"], None)})
        elif plan:
            url = plan["url"]
            await asyncio.to_thread(send_piece, 0, size, "application/octet-stream")
        if plan:
            row = await ask(f"{route}/{row['id']}/complete", {"parts": parts}, 200)
        if (row.get("status") != "ready" or row.get("size") != size or row.get("sha256") != digest.hexdigest()
                or strict and row.get("readback") is not True):
            if strict:
                raise Keep("rescue_verify")
            raise failed("the server's copy is not the same")
    except (attachments.AttachmentError, httpx.HTTPError, TimeoutError, asyncio.TimeoutError, KeyError, TypeError,
            ValueError) as exc:
        raise failed(type(exc).__name__) from None


def sender(worker, loop):
    """send(task id, file, name) for the cleanup's own thread; the requests run on the worker's event loop."""
    def send(tid, path, name):
        from worker import pace
        future = asyncio.run_coroutine_threadsafe(
            upload(worker.post, worker.worker_id, tid, path, name, getattr(worker, "put_file", None)), loop)
        try:
            future.result(pace.left(SECONDS * 2))
        except Exception as exc:      # also its own time limit, whose class depends on the Python version
            future.cancel()
            raise exc if isinstance(exc, Keep) else failed(type(exc).__name__) from None
    return send
