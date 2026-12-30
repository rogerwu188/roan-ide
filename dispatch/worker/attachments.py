"""an earlier change, worker side.

Inputs: the lease lists the task's files, each with a 30-minute presigned GET URL. Before the agent starts,
they are downloaded into <work dir>/attachments/ and every file's sha256 is checked; any mismatch fails the
task (ATTACHMENT_SHA256) without running the agent. A download that is cut off goes on where it stopped (Range), with
a new URL when the old one has expired; however slow it is, it is not given up while bytes arrive. Large files are
shared by the orders of one machine (input_cache.py).
Outputs: whatever the agent leaves in <work dir>/outputs/ is uploaded after the run (presigned PUT, in parts
above 32 MB) and attached to the task. Files go one after the other, the parts of one file up to 4 at a time (6 on
the whole machine, upload_lanes.py), each read from disk in small blocks while it is sent. A part that is cut off is
sent again; the others are kept. The worker never holds storage credentials, only these URLs.
"""
import asyncio
import errno
import contextlib
from asyncio import sleep as retry_sleep
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from time import monotonic as retry_clock
import hashlib
import mimetypes
import os
import shutil
import stat
import zipfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx

from adapters.base import scan_patterns, secret_scope
from worker import input_cache, upload_lanes

IN_DIR, OUT_DIR = "attachments", "outputs"
MAX_OUTPUTS = 20


class AttachmentError(Exception):
    def __init__(self, code: str, msg: str, transient=False):
        self.transient = transient
        super().__init__(msg)
        self.code = code
        self.storage = None    # "unreachable" or "broken": the attachment storage, not the main site or this file


def safe_local_name(name: str, taken: set) -> str:
    base = Path(name.replace("\\", "/")).name.strip() or "file"
    if base in (".", ".."):
        base = "file"
    out, i = base, 1
    while out in taken:
        stem, dot, ext = base.partition(".")
        out = f"{stem}-{i}{dot}{ext}"
        i += 1
    taken.add(out)
    return out


_halt: ContextVar[Optional[threading.Event]] = ContextVar("inputs_halt", default=None)
# Downloads have their own threads. asyncio's default pool (CPU count + 4) also runs every checkout, cleanup sweep and
# sample of the worker: on a 4-core machine with five tasks a small file could wait there for a free thread.
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="inputs")


# Where the time of one order's downloads goes, in seconds: waiting for a thread, for the storage's answer (connection,
# TLS and first byte), and for the bytes to arrive and be written. One total cannot tell a slow line from a busy machine.
QUEUED, ANSWER, TRANSFER = "等线程", "等存储响应", "传输和写盘"
_spent: ContextVar[Optional[dict]] = ContextVar("inputs_spent", default=None)


def in_download_thread(fn, *args, spent: Optional[dict] = None):
    """Like asyncio.to_thread, in the threads kept for downloads. spent: filled with where the time went."""
    asked = time.monotonic()

    def run():
        if spent is not None:
            spent[QUEUED] = time.monotonic() - asked
            _spent.set(spent)
        return fn(*args)

    return asyncio.get_running_loop().run_in_executor(_pool, copy_context().run, run)


def _spend(what: str, since: float) -> float:
    now, spent = time.monotonic(), _spent.get()
    if spent is not None:
        spent[what] = spent.get(what, 0.0) + now - since
    return now


class Early:
    """The task's input files, fetched while its code is being checked out.

    They land in a private directory inside the task's own directory. Every check of the download itself (size,
    sha256, names) is the usual one. Nothing reaches attachments/ before place(), which runs once the checkout is
    verified, so a failed preparation leaves no file behind."""

    def __init__(self, workdir: Path, fetch: Callable[[Path], list], spent: Optional[dict] = None):
        from worker import prep
        self._staging = contextlib.ExitStack()
        self.dir, _ = self._staging.enter_context(prep._private_stage(workdir, ".inputs-"))
        self.halt = threading.Event()
        self.seconds = 0.0
        self.task = asyncio.ensure_future(in_download_thread(self._run, fetch, spent=spent))

    def _run(self, fetch):
        start = time.monotonic()
        _halt.set(self.halt)               # this call runs in a context of its own
        try:
            return fetch(self.dir)
        finally:
            self.seconds = time.monotonic() - start

    def place(self, workdir: Path, got: list[dict]) -> list[dict]:
        target = workdir / IN_DIR
        if target.is_symlink():
            raise AttachmentError("ATTACHMENT_DOWNLOAD", "unsafe attachment directory")
        try:
            target.mkdir(exist_ok=True)
            for item in got:
                (self.dir / item["path"]).replace(target / item["name"])
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                raise _store_error(IN_DIR, e) from None
            raise AttachmentError("ATTACHMENT_DOWNLOAD", f"cannot store input files ({type(e).__name__})") from None
        return got

    async def close(self) -> None:
        self.halt.set()
        done, _ = await asyncio.wait({self.task}, timeout=5)
        if done and not self.task.cancelled():
            self.task.exception()          # reported (or outranked by the checkout's failure) already
        await asyncio.to_thread(self._staging.close)  # idempotent, checks the original directory inode


MB = 1 << 20
STORAGE_DOWN = "附件存储连接异常，请稍后重试"
RESERVE = 512 * MB          # left free beside large input files (logs, the checkout, what the agent writes)
READ_TIMEOUT = 60           # seconds without a single byte: that connection is dead
RETRIES = 6                 # in a row without real progress (RETRY_PROGRESS more bytes start the count again)
RETRY_PROGRESS = 8 * MB
RETRY_DELAYS = (1, 2, 4, 8, 15, 30)
SILENCE = 180               # seconds without a single byte, over all attempts: the storage is given up


class Fetch:
    """One order's input files while they are on their way: how far they are, and how to go on."""

    def __init__(self, files: list[dict], root: Optional[Path] = None, refresh: Optional[Callable] = None):
        self.total = sum(f.get("size") or 0 for f in files)
        self.large = self.total >= input_cache.LARGE_BYTES
        self.root = root            # the work root, where large files are shared; None: no sharing
        self.refresh = refresh      # blocking: attachment id -> a URL signed now, or None
        self.done = 0
        self.note = ""
        self.reused = 0             # bytes that were on this machine already
        self.halt = threading.Event()

    def progress(self) -> str:
        return f"{min(self.done, self.total) // MB} / {self.total // MB} MB" + (f"（{self.note}）" if self.note else "")


_fetch: ContextVar[Optional[Fetch]] = ContextVar("inputs_fetch", default=None)


def track(fetch: Optional[Fetch]) -> None:
    """For the downloads started from this context on (each order's task has its own)."""
    _fetch.set(fetch)


def _stops() -> list[threading.Event]:
    return [e for e in (_halt.get(), getattr(_fetch.get(), "halt", None)) if e is not None]


def _go_on(name: str) -> None:
    if any(e.is_set() for e in _stops()):
        raise AttachmentError("ATTACHMENT_DOWNLOAD", f"{name}: download stopped")


def _pause(name: str, seconds: float) -> None:
    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0:
        _go_on(name)
        time.sleep(min(0.2, left))
    _go_on(name)


def _store_error(name: str, e: OSError) -> AttachmentError:
    if e.errno in (errno.ENOSPC, errno.EDQUOT):
        return AttachmentError("ATTACHMENT_DISK_FULL", f"{name}: 磁盘写满，附件没有存完")
    return AttachmentError("ATTACHMENT_DOWNLOAD", f"{name}: cannot store the file ({type(e).__name__})")


def _hash_into(h, path: Path, name: str, out=None) -> int:
    n = 0
    with path.open("rb") as f:
        while chunk := f.read(MB):
            _go_on(name)
            h.update(chunk)
            n += len(chunk)
            if out is not None:
                out.write(chunk)
    return n


def _download(f: dict, name: str, path: Path, timeout: float, twin: Optional[Path] = None) -> None:
    """The file into path, going on after what path already holds. Raises unless the content is what was announced.
    twin: a second, independent file written with the same bytes (no second pass over a large file afterwards)."""
    fetch, url = _fetch.get(), f["url"]
    size, failures, mark, first = f["size"], 0, 0, True
    h, n, quiet = hashlib.sha256(), 0, time.monotonic()

    def count(more: int) -> None:
        if fetch:
            fetch.done += more

    with path.open("ab") as out, (twin.open("wb") if twin else contextlib.nullcontext()) as second:
        found = os.fstat(out.fileno()).st_size
        if found and found <= size:
            n = _hash_into(h, path, name, second)
            count(n)

        def restart() -> None:
            nonlocal h, n
            count(-n)
            h, n = hashlib.sha256(), 0
            for o in filter(None, (out, second)):
                o.seek(0)
                o.truncate()

        if found > size:
            restart()
        while True:
            earlier, renew = first and n > 0, False      # bytes from an earlier order: worth one fresh start
            try:
                since = time.monotonic()
                if n < size or not size:
                    # as stored (identity): the bytes on disk are the bytes that were uploaded and hashed
                    with httpx.stream("GET", url, timeout=httpx.Timeout(timeout, connect=min(30, timeout)),
                                      follow_redirects=False,
                                      headers={"Accept-Encoding": "identity"} | ({"Range": f"bytes={n}-"} if n else {})) as r:
                        since = _spend(ANSWER, since)
                        if r.status_code == 416 or (r.status_code == 206 and not (
                                r.headers.get("content-range") or "").startswith(f"bytes {n}-")) or (
                                r.status_code == 200 and n):
                            restart()                    # this storage does not continue: from the beginning
                        if r.status_code in (401, 403) and fetch and fetch.refresh:
                            renew = True                 # the URL has expired: 30 minutes, or less on a mirror site
                        if r.status_code not in (200, 206) and (r.status_code in (400, 404, 410) or (
                                r.status_code in (401, 403) and not renew)):
                            raise AttachmentError("ATTACHMENT_DOWNLOAD", f"{name}: storage answered {r.status_code}")
                        if r.status_code not in (200, 206) or (r.status_code == 206 and not n and r.headers.get(
                                "content-range", "bytes 0-").split("-")[0] != "bytes 0"):
                            raise AttachmentError("ATTACHMENT_DOWNLOAD", f"{name}: {STORAGE_DOWN}" if r.status_code >= 500 else
                                                  f"{name}: storage answered {r.status_code}", True)
                        for chunk in r.iter_bytes(MB):
                            _go_on(name)
                            quiet = time.monotonic()
                            h.update(chunk)
                            n += len(chunk)
                            count(len(chunk))
                            out.write(chunk)
                            if second:
                                second.write(chunk)
                            if n > size:
                                break
                    _spend(TRANSFER, since)
                out.flush()
                if second:
                    second.flush()
                if n == size and h.hexdigest() == f["sha256"]:
                    return
                if not earlier:
                    raise AttachmentError("ATTACHMENT_SHA256", f"{name}: size or sha256 does not match")
                first = False
                restart()
                continue
            except httpx.HTTPError:
                error = AttachmentError("ATTACHMENT_DOWNLOAD", f"{name}: {STORAGE_DOWN}", True)
            except AttachmentError as e:
                if not e.transient:
                    raise
                error = e
            except OSError as e:
                raise _store_error(name, e) from None
            if n - mark >= RETRY_PROGRESS:
                failures, mark = 0, n
            mark = min(mark, n)
            failures += 1
            if failures > RETRIES or time.monotonic() - quiet > SILENCE:
                raise error from None
            if fetch:
                fetch.note = f"连接中断，第 {failures}/{RETRIES} 次续传"
            _pause(name, RETRY_DELAYS[min(failures, len(RETRY_DELAYS)) - 1])
            if fetch and fetch.refresh and (renew or failures > 1):
                url = fetch.refresh(f.get("id")) or url
            if fetch:
                fetch.note = ""


def _shared(f: dict, name: str, path: Path, d: Path, timeout: float) -> None:
    """The file through this machine's shared copy: downloaded only when it is not there yet."""
    fetch, sha, size = _fetch.get(), f["sha256"], f["size"]
    kept, part = d / sha, d / f"{sha}.part"

    def wait() -> None:
        fetch.note = "等待本机另一单下载同一文件"
        _pause(name, 0.5)

    try:
        with input_cache.lock(d, sha, wait):
            fetch.note = ""
            if (st := input_cache.plain(kept)) and st.st_size == size:
                os.utime(kept)                          # in use: the last to be removed
                fetch.note = "本机已有，正在核对"
                h = hashlib.sha256()
                with path.open("wb") as out:
                    n = _hash_into(h, kept, name, out)
                fetch.note = ""
                if n == size and h.hexdigest() == sha:
                    fetch.done += size
                    fetch.reused += size
                    return
            input_cache.drop(kept)                      # absent, or changed since it was checked: never used again
            if not input_cache.plain(part):
                input_cache.drop(part)
            try:
                _download(f, name, part, timeout, path)
            except AttachmentError as e:
                if e.code == "ATTACHMENT_SHA256":
                    input_cache.drop(part)              # anything else keeps what has arrived
                raise
            part.chmod(0o400)
            part.replace(kept)
    except OSError as e:
        raise _store_error(name, e) from None


def _free(d: Path) -> int:
    return shutil.disk_usage(d).free


def _plan_space(files: list[dict], d: Path) -> Optional[Path]:
    """Said before the first byte: whether the files fit. -> the shared directory, when there is room for that too."""
    fetch = _fetch.get()
    total = sum(f["size"] for f in files)
    reserve = RESERVE if total >= input_cache.LARGE_BYTES else 0
    cache = input_cache.folder(fetch.root) if fetch and fetch.root and fetch.large else None
    try:
        shas = {f["sha256"]: f["size"] for f in files if f["size"] >= input_cache.LARGE_BYTES}
        missing = sum(size - input_cache.held(cache, sha, size) for sha, size in shas.items()) if cache else 0
        need = total + reserve
        if cache and shas:
            if min(_free(d), _free(cache)) < need + missing:
                input_cache.prune(fetch.root, need + missing, tight=0, keep=set(shas))
            if min(_free(d), _free(cache)) >= need + missing:
                return cache
        if _free(d) < need and cache:                   # not even one copy: the shared ones go first
            input_cache.prune(fetch.root, need, tight=0)
        free = _free(d)
    except OSError:
        return None                                     # not readable: a full disk is still reported when it is hit
    if free < need:
        raise AttachmentError("ATTACHMENT_DISK_FULL",
                              f"磁盘空间不够，附件没有开始下载：附件共 {-(-total // MB)} MB"
                              + (f"，另需保留 {reserve // MB} MB" if reserve else "") + f"，这台机器只剩 {free // MB} MB")
    return None


def download_inputs(files: list[dict], workdir: Path, timeout: float = READ_TIMEOUT) -> list[dict]:
    """Blocking (run in a thread). Returns [{name, size, path}] relative to workdir. timeout: of one connection
    without any data; there is no limit on the whole."""
    d = workdir / IN_DIR
    d.mkdir(parents=True, exist_ok=True)
    cache = _plan_space(files, d) if files else None
    got, taken = [], set()
    for f in files:
        local = safe_local_name(f["name"], taken)
        path = d / local
        try:
            path.unlink(missing_ok=True)                # an earlier turn's file of this name, never continued
            if cache and f["size"] >= input_cache.LARGE_BYTES and input_cache.NAME.fullmatch(f["sha256"]):
                _shared(f, local, path, cache, timeout)
            else:
                _download(f, local, path, timeout)
        except AttachmentError:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            raise
        except OSError as e:
            raise _store_error(local, e) from None
        got.append({"name": local, "size": f["size"], "path": f"{IN_DIR}/{local}"})
    return got


def download_workbench_inputs(task, workdir, missing):
    """Current inputs remain mandatory. Stage files before replacing any prior turn's copy."""
    target = workdir / IN_DIR
    if target.is_symlink():
        raise AttachmentError("ATTACHMENT_DOWNLOAD", "unsafe attachment directory")
    target.mkdir(exist_ok=True)
    historical = set(task.get("history_attachment_ids", ()))
    current = [f for f in task["attachments"] if f["id"] not in historical]
    with tempfile.TemporaryDirectory(dir=workdir) as staging:
        got = download_inputs(current, Path(staging))
        taken = {g["name"] for g in got}
        for file in task["attachments"]:
            if file["id"] not in historical:
                continue
            if file["name"] in taken:
                missing.append(file["id"])
                continue
            try:
                # Optional history from an older server: marked, so it is never unpacked.
                got.extend(g | {"history": True} for g in download_inputs([file], Path(staging)))
                taken.add(file["name"])
            except AttachmentError:
                missing.append(file["id"])
        for item in got:
            (Path(staging) / item["path"]).replace(target / item["name"])
        return got


def prompt_note(got: list[dict]) -> str:
    lines = ["", "", "附件（已下载到工作目录 attachments/，已校验 sha256）："]
    lines += [f"- {g['path']}（{g['size']} 字节）" for g in got]
    return "\n".join(lines)


OUTPUT_NOTE = "\n\n如需交付文件，请放到工作目录的 outputs/ 下，任务结束后会自动上传并挂在回执上。"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class Snapshot:
    """One output file as it was at one moment: copied once into a file that has no name (nobody can open or
    change it), with its size, hash and "does it hold one of the worker's credentials" all computed from the
    very bytes that were copied. Everything sent afterwards is read from this copy, never from the task's file."""

    def __init__(self, f, size: int, sha256: str, holds_secret: bool):
        self.f, self.size, self.sha256, self.holds_secret = f, size, sha256, holds_secret

    def read(self, offset: int, length: int) -> bytes:
        out = b""
        while len(out) < length:
            piece = os.pread(self.f.fileno(), length - len(out), offset + len(out))
            if not piece:
                break
            out += piece
        return out

    def close(self) -> None:
        self.f.close()


class SourceError(OSError):
    """The output file itself cannot be taken: not a regular file, a link, gone, unreadable."""


class GeneratedSnapshot(Snapshot):
    """Small, immutable bytes produced by the worker itself, never read from the agent's output directory."""

    def __init__(self, data: bytes):
        import io
        from adapters.base import own_secrets
        super().__init__(io.BytesIO(data), len(data), hashlib.sha256(data).hexdigest(),
                         any(s.encode() in data for s in own_secrets()))

    def read(self, offset: int, length: int) -> bytes:
        return self.f.getvalue()[offset:offset + length]


def _disk_error(e: OSError, where: Path) -> AttachmentError:
    """A failure of the volume the snapshots are written to, by its own name: never "the file is unreadable"."""
    import errno
    if e.errno in (errno.ENOSPC, errno.EDQUOT):
        return AttachmentError("OUTPUT_DISK_FULL", f"no space left for the upload snapshot in {where} "
                                                   "(AGENT_RUNTIME_SNAPSHOT_DIR names another volume)")
    return AttachmentError("OUTPUT_SNAPSHOT", f"cannot write the upload snapshot in {where}: "
                                              f"{errno.errorcode.get(e.errno, 'error')}")


def snapshot_dir(workdir: Path) -> Path:
    """Where snapshots are written: AGENT_RUNTIME_SNAPSHOT_DIR when set (a machine short of space on its work
    volume points it at another one), else beside the task directories. Never inside a task's directory."""
    d = (os.environ.get("AGENT_RUNTIME_SNAPSHOT_DIR") or "").strip()
    return Path(d).expanduser() if d else workdir.parent / ".ar-meta" / "snapshots"


def snapshot(path: Path, max_bytes: int, where: Path, *, recovery=False) -> Optional[Snapshot]:
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    except OSError:
        raise SourceError("unsafe output directory") from None
    try:
        return _snapshot(Path(path.name), max_bytes, where, directory, recovery=recovery)
    finally:
        os.close(directory)


def _snapshot(path: Path, max_bytes: int, where: Path, directory: int, budget=None, *, recovery=False) -> Optional[Snapshot]:
    """-> the snapshot, or None when the file is over the size cap. One pass over the source, a piece at a time
    (never more than 1 MiB in memory): each piece is written to the copy, hashed and searched. The copy lives in
    `where` (outside the task's directory) as an unnamed temporary file.
    The source is opened without following a link and without waiting (a pipe, a device or a socket put there
    is refused at once, it cannot hold the worker up) and must be a regular file: otherwise SourceError.
    A failure of the snapshot volume is an AttachmentError of its own (OUTPUT_DISK_FULL / OUTPUT_SNAPSHOT)."""
    import stat
    import tempfile
    secrets, _ = scan_patterns()
    keep = max((len(x) for x in secrets), default=1) - 1
    if recovery:
        from worker.clean_policy import PRIVATE
        keep = max(keep, 128)   # a PEM header may straddle a buffer boundary
    try:
        st = os.lstat(path, dir_fd=directory)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise SourceError(f"{path.name}: not a regular file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=directory)
    except SourceError:
        raise
    except OSError as e:
        raise SourceError(f"{path.name}: cannot be opened ({type(e).__name__})") from None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or not os.path.samestat(st, opened):
            raise SourceError(f"{path.name}: not a regular file")
        try:
            where.mkdir(parents=True, exist_ok=True)
            if recovery:
                if opened.st_size > max_bytes:
                    return None
                _room(where, opened.st_size)
            out = tempfile.TemporaryFile(dir=where)
        except OSError as e:
            raise _disk_error(e, where) from None
        try:
            h, size, tail, found = hashlib.sha256(), 0, b"", False
            while True:
                try:
                    chunk = os.read(fd, 1 << 20)
                except OSError as e:
                    raise SourceError(f"{path.name}: cannot be read ({type(e).__name__})") from None
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:          # it grew past the cap while being read: not sent at all
                    out.close()
                    return None
                try:
                    if budget:
                        budget.add(len(chunk))
                    if budget or recovery:
                        _room(where, len(chunk))
                    out.write(chunk)
                except OSError as e:
                    raise _disk_error(e, where) from None
                h.update(chunk)
                if (secrets or recovery) and not found:
                    buf = tail + chunk
                    found = any(x in buf for x in secrets) or (recovery and bool(PRIVATE.search(buf)))
                    tail = buf[-keep:] if keep else b""
            try:
                out.flush()
            except OSError as e:
                raise _disk_error(e, where) from None
            return Snapshot(out, size, h.hexdigest(), found)
        except BaseException:
            out.close()
            raise
    finally:
        os.close(fd)


def retry_seconds():
    try:
        return max(0, int(os.getenv("AGENT_RUNTIME_DELIVERY_RETRY_SECONDS", "600")))
    except ValueError:
        return 600


def temporary(response):
    if response.status_code not in (502, 503, 504):
        return False
    try:
        # The storage adapter maps explicit origin rejections to gateway statuses.
        return response.json().get("error_code") not in (
            "STORAGE_REJECTED", "STORAGE_CREDS")
    except (ValueError, AttributeError):
        return True


def storage_trouble(code, msg, how):
    exc = AttachmentError(code, msg, True)
    exc.storage = how
    return exc


def _unreachable(response):
    """The main site could not reach the storage itself."""
    try:
        body = response.json()
        body = body.get("detail", body)
        return body.get("error_code") == "STORAGE_UNREACHABLE"
    except (ValueError, AttributeError):
        return False


class Restarted(AttachmentError):
    """The site now keeps new files in another storage: this file is sent again from its first byte."""


def _restarted(response):
    try:
        body = response.json()
        body = body.get("detail", body)
        return response.status_code == 409 and body.get("error_code") == "UPLOAD_RESTART"
    except (ValueError, AttributeError):
        return False


RESTARTS = 2                # of one file in one go
STORAGE_PATIENCE = 30       # with a shared gate: how long a storage that answers wrongly is tried on the spot


class UploadRetry:
    """Retry the interrupted operation on the same snapshot. Parallel parts have independent outage budgets.
    gate (storage_gate): a storage that is gone ends the attempt at once, for every file; one that breaks off or
    answers 5xx is tried again until `until` (time.monotonic) at the latest. The background goes on from there."""

    def __init__(self, gate=None, until=None):
        self.deadline = None
        self.gate, self.until, self.broken = gate, until, None

    def _storage(self, exc):
        """-> seconds left for a storage failure; closes the gate when there are none."""
        now = time.monotonic()
        if self.broken is None:
            self.broken = now + min(STORAGE_PATIENCE, retry_seconds())
        end = self.broken if self.until is None else min(self.broken, self.until)
        if exc.storage == "unreachable" or now >= end:
            self.gate.failed()
            raise exc
        return end - now

    async def call(self, operation, *args, stopped=None):
        delay = 1
        while True:
            try:
                value = await operation(*args)
                if isinstance(value, httpx.Response) and temporary(value):
                    raise storage_trouble("OUTPUT_UPLOAD", f"server answered {value.status_code}",
                                          "unreachable" if _unreachable(value) else None)
                self.deadline = self.broken = None
                return value
            except asyncio.CancelledError:      # out of time during another try at a failing storage
                if self.gate and self.broken is not None:
                    self.gate.failed()
                raise
            except (AttachmentError, httpx.TransportError, TimeoutError, asyncio.TimeoutError) as exc:
                if isinstance(exc, AttachmentError) and not exc.transient:
                    raise
                if self.gate and getattr(exc, "storage", None):
                    left = self._storage(exc)
                    if stopped and stopped():
                        raise
                    try:
                        await retry_sleep(min(delay, left))
                    except asyncio.CancelledError:      # out of time with the storage still failing
                        self.gate.failed()
                        raise
                    delay = min(delay * 2, 15)
                    continue
                now = retry_clock()
                if self.deadline is None:
                    self.deadline = now + retry_seconds()
                if now >= self.deadline or (stopped and stopped()):
                    raise
                await retry_sleep(min(delay, self.deadline - now))
                delay = min(delay * 2, 15)


READ_BLOCK = 256 << 10      # what one upload holds in memory
# Never queue a PUT behind threads waiting for that PUT to give up a lane. Keep the worker's default pool free
# for renewals, checkpoints and other orders, including on low-core machines.
_uploads = ThreadPoolExecutor(max_workers=upload_lanes.MACHINE_LANES, thread_name_prefix="outputs")


class Piece:
    """length bytes of a snapshot from offset on, read while they are sent. moved(k): k more bytes were taken by the
    connection; forget() takes them back when the attempt failed."""

    def __init__(self, snap, offset, length, moved=None, stopped=None, client=None):
        self.snap, self.offset, self.length = snap, offset, length
        self.moved, self.stopped, self.sent = moved, stopped, 0
        self.client = client
        self.timeout = None

    def __len__(self):
        return self.length

    def __iter__(self):
        pos = 0
        while pos < self.length:
            if self.stopped and self.stopped():
                raise AttachmentError("OUTPUT_UPLOAD", "upload stopped")
            block = self.snap.read(self.offset + pos, min(READ_BLOCK, self.length - pos))
            if not block:
                raise AttachmentError("OUTPUT_SNAPSHOT", "the upload snapshot is incomplete")
            yield block
            pos += len(block)
            self.sent += len(block)
            if self.moved:
                self.moved(len(block))

    def __bytes__(self):
        return b"".join(self)

    def forget(self):
        if self.moved and self.sent:
            self.moved(-self.sent)
        self.sent = 0


class Meter:
    """Where the upload is, over all files of the order. tell(file, n, of, done, size) is called from any thread."""

    def __init__(self, tell):
        self.tell, self.lock = tell, threading.Lock()
        self.kept = self.now = self.size = self.later = 0      # bytes: files delivered, this file, its size, files to come
        self.file, self.n, self.of = None, 0, 0

    def start(self, file, n, of, size, later):
        with self.lock:
            self.file, self.n, self.of, self.size, self.later, self.now = file, n, of, size, later, 0
            self._say()

    def moved(self, count):
        with self.lock:
            self.now += count
            self._say()

    def again(self):
        with self.lock:
            self.now = 0
            self._say()

    def end(self, delivered):
        with self.lock:
            self.kept += self.size if delivered else 0
            self.now = self.size = 0

    def _say(self):
        if self.tell:
            self.tell(self.file, self.n, self.of, self.kept + min(self.now, self.size),
                      self.kept + self.size + self.later)


IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".virtualenv", ".tox", ".nox"}
FOLDER_MARK = b"ar-output-folder-v1"
OVERFLOW_MARK = b"ar-output-overflow-v1"
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_MEMBERS = 50000
PACK_RATE = 64 * MB


class TooLarge(Exception):
    pass


class OutOfTime(Exception):
    """This upload's time is used up while a folder is still being packed."""


class PackBudget:
    """Limit source bytes even for very compressible trees. One budget across all members."""

    def __init__(self, limit, background=None, over=None):
        self.background, self.over = background, over
        self.limit, self.size, self.start = limit, 0, time.monotonic()

    def add(self, count):
        self.size += count
        if self.size > self.limit:
            raise TooLarge
        if self.over and self.over():
            raise OutOfTime
        if self.background:
            self.background()
        rate = PACK_RATE // 4 if self.background else PACK_RATE
        delay = self.start + self.size / rate - time.monotonic()
        if delay > 0:
            time.sleep(delay)


def _room(where, count):
    from worker import clean_policy
    policy = clean_policy.CURRENT.get()
    reserve = max(RESERVE, policy.reserved_free(where)) if policy else RESERVE
    if _free(where) < reserve + count:
        raise AttachmentError("OUTPUT_DISK_FULL", "磁盘可用空间不足，已停止打包")


def _members(directory, name):
    """Walk only through pinned directory descriptors, including the first component."""
    def fail(exc):
        raise exc

    root = os.open(name, DIR_FLAGS, dir_fd=directory)
    try:
        count = 0
        for parent, dirs, files, fd in os.fwalk(".", dir_fd=root, onerror=fail, follow_symlinks=False):
            if "pyvenv.cfg" in files:
                dirs.clear()
                continue
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
            prefix = Path(name, parent).as_posix()
            count += 1
            if count > MAX_MEMBERS:
                raise TooLarge
            yield prefix + "/", fd, None
            for leaf in sorted(files):
                st = os.lstat(leaf, dir_fd=fd)
                if stat.S_ISLNK(st.st_mode) or leaf == ".git":
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise SourceError("not a regular file")
                count += 1
                if count > MAX_MEMBERS:
                    raise TooLarge
                yield prefix + "/" + leaf, fd, st
    finally:
        os.close(root)


def _digest(directory, name, folder, digests=None):
    """A tree digest includes relative names and empty directories, independent of timestamps and inodes."""
    h = hashlib.sha256()
    members = _members(directory, name) if folder else [(name, directory, os.lstat(name, dir_fd=directory))]
    for rel, parent, st in members:
        if folder:
            h.update(rel.encode() + b"\0")
        if st is None:
            continue
        if digests is not None:
            # A skipped, private or unclassified member invalidates the entire folder proof.
            if rel not in digests:
                raise SourceError("incomplete folder proof")
            if not folder:
                return digests[rel]
            h.update(bytes.fromhex(digests[rel]))
            continue
        fd = os.open(Path(rel).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or not os.path.samestat(st, opened):
                raise SourceError("unsafe file")
            digest = hashlib.sha256() if folder else h
            for chunk in iter(lambda: f.read(MB), b""):
                digest.update(chunk)
            if folder:
                h.update(digest.digest())
    return h.hexdigest()


def output_baseline(workdir: Path, *, strict=False, digests=None) -> dict:
    """Include folders in the same content-based baseline as regular files."""
    try:
        directory = os.open(workdir / OUT_DIR, DIR_FLAGS)
    except FileNotFoundError:
        return {}
    except OSError:
        raise AttachmentError("OUTPUT_SNAPSHOT", "unsafe output directory") from None
    out = {}
    try:
        for name in os.listdir(directory):
            try:
                st = os.lstat(name, dir_fd=directory)
                folder = stat.S_ISDIR(st.st_mode)
                if (folder and name not in IGNORED_DIRS) or stat.S_ISREG(st.st_mode):
                    out[name] = (None if folder else st.st_size, st.st_mtime_ns, st.st_ino,
                                 _digest(directory, name, folder, digests))
            except (OSError, TooLarge, UnicodeError):
                if strict:
                    raise
                continue  # never treat unseen bytes as already delivered
    finally:
        os.close(directory)
    return out


class LimitedWriter:
    """Reserve disk headroom even while zipfile writes the central directory."""
    def __init__(self, f, where, limit):
        self.f, self.where, self.limit = f, where, limit
        self.remaining = 0

    def write(self, data):
        if self.f.tell() + len(data) > self.limit:
            raise TooLarge
        if self.remaining < len(data):
            self.remaining = max(MB, len(data))
            _room(self.where, self.remaining)
        self.remaining -= len(data)
        return self.f.write(data)

    def __getattr__(self, attr):
        return getattr(self.f, attr)


def _directory(rel):
    info = zipfile.ZipInfo(rel if rel.endswith("/") else rel + "/")
    info.external_attr = (0o40755 << 16) | 0x10      # a directory, for Unix and MS-DOS readers
    return info


def _suspect(name):
    from worker.clean_policy import SECRET, REAL
    return any(SECRET.search(part) or REAL.search(part) for part in Path(name).parts)


@secret_scope()
def folder_snapshot(path, limit, where, issues, budget, recovery=False):
    """Stream checked member snapshots into one anonymous ZIP. Never reopen a checked path for compression."""
    from adapters.base import own_secrets
    secrets = own_secrets()
    directory = os.open(path.parent, DIR_FLAGS)
    try:
        where.mkdir(parents=True, exist_ok=True)
        f = tempfile.TemporaryFile(dir=where)
        try:
            tree = hashlib.sha256()
            writer = LimitedWriter(f, where, limit)
            with zipfile.ZipFile(writer, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
                z.comment = FOLDER_MARK
                for rel, parent, st in _members(directory, path.name):
                    if any(key in rel for key in secrets) or (recovery and _suspect(rel)):
                        issues.add("含工位凭据的文件已排除")
                        continue
                    tree.update(rel.encode() + b"\0")
                    if st is None:
                        z.writestr(_directory(rel), b"")     # ZipFile.mkdir needs Python 3.11
                        continue
                    if budget.size + st.st_size > limit:
                        budget.size += st.st_size
                        raise TooLarge
                    snap = _snapshot(Path(Path(rel).name), limit - budget.size, where, parent, budget,
                                     recovery=recovery)
                    if snap is None:
                        raise TooLarge
                    try:
                        if snap.holds_secret:
                            issues.add("含工位凭据的文件已排除")
                            continue
                        tree.update(bytes.fromhex(snap.sha256))
                        info = zipfile.ZipInfo(rel)
                        info.compress_type = zipfile.ZIP_DEFLATED
                        info.file_size = snap.size
                        with z.open(info, "w") as member:
                            for offset in range(0, snap.size, MB):
                                if budget.background:
                                    budget.background()
                                member.write(snap.read(offset, MB))
                    finally:
                        snap.close()
            if not z.filelist:  # a virtual environment
                f.close()
                return None
            f.flush()
            f.seek(0)
            packed = hashlib.sha256()                      # hashlib.file_digest needs Python 3.11
            for chunk in iter(lambda: f.read(MB), b""):
                packed.update(chunk)
            snap = Snapshot(f, os.fstat(f.fileno()).st_size, packed.hexdigest(), False)
            if not issues:
                snap.tree = tree.hexdigest()
            return snap
        except BaseException:
            f.close()
            raise
    finally:
        os.close(directory)


def archive_name(count: int, taken: set) -> str:
    name, n = f"其余产物-{count}件.zip", 1
    while name in taken:
        n += 1
        name = f"其余产物-{count}件-{n}.zip"
    return name


class Archive:
    """The files past the cap as one zip, written from their checked snapshots into an unnamed temporary file on the
    snapshot volume. Past the size cap it stops growing: finish() then gives None."""

    def __init__(self, where: Path, max_bytes: int):
        self.where, self.max_bytes = where, max_bytes
        self.names, self.f, self.zip, self.full = [], None, None, False

    def add(self, path: Path, snap: Snapshot) -> None:
        import tempfile
        import zipfile
        self.names.append(path.name)
        if self.full:
            return
        try:
            if self.zip is None:
                self.where.mkdir(parents=True, exist_ok=True)
                self.f = tempfile.TemporaryFile(dir=self.where)
                self.zip = zipfile.ZipFile(self.f, "w", zipfile.ZIP_DEFLATED)
                self.zip.comment = OVERFLOW_MARK
            # a name that is not valid UTF-8 cannot be stored as it is
            info = zipfile.ZipInfo(path.name.encode("utf-8", "replace").decode(), time.localtime()[:6])
            info.compress_type, info.external_attr, info.file_size = zipfile.ZIP_DEFLATED, 0o600 << 16, snap.size
            with self.zip.open(info, "w") as out:
                for offset in range(0, snap.size, 1 << 20):
                    _room(self.where, MB)
                    out.write(snap.read(offset, 1 << 20))
                    if self.f.tell() > self.max_bytes:
                        self.full = True
                        break
        except OSError as e:
            raise _disk_error(e, self.where) from None

    def finish(self) -> Optional[Snapshot]:
        try:
            self.zip.close()
            self.f.flush()
        except OSError as e:
            raise _disk_error(e, self.where) from None
        size = os.fstat(self.f.fileno()).st_size
        if self.full or size > self.max_bytes:
            return None
        h, snap = hashlib.sha256(), Snapshot(self.f, size, "", False)   # every member was checked on its own
        for offset in range(0, size, 1 << 20):
            h.update(snap.read(offset, 1 << 20))
        snap.sha256 = h.hexdigest()
        return snap

    def close(self) -> None:
        if self.f is not None:
            self.f.close()


async def upload_outputs(workdir: Path, post: Callable[[str, dict], Awaitable[httpx.Response]], tid: str,
                         worker_id: str, max_bytes: int, emit=None, failed=None, baseline=None,
                         overflow: Optional[list] = None, tally: Optional[dict] = None,
                         folders_only=False, background=None, progress=None,
                         generated: Optional[tuple[str, bytes]] = None, *, recovery=False, delivered_zips=(),
                         prepared=None, checkpoint=False, gate=None, budget=None) -> list[dict]:
    """Upload outputs/ files and one checked ZIP per folder: the first MAX_OUTPUTS one by one,
    all the others together as one zip, sent last.
    Which files are this order's (new, or changed in content against the baseline) is settled before the
    cap counts: same-content rewrites of earlier files never take a slot. A file refused by its own check (size,
    credential, not a regular file) takes none either and never goes into the zip.
    `overflow` gets the names past the cap that did not reach the server, so the caller keeps the local originals.
    `tally` is kept current, also when this raises: total (this order's files), uploaded (sent one by one), packed
    (put into the zip), archive (its name), archive_uploaded.
    prepared supplies a checked stream from a private retry directory. Its blocks are verified on every read.
    Other files are snapshotted first; the size and hash announced, the check for the worker's own credential and
    every byte uploaded (in one piece or in parts) come from that one snapshot. A file changed while or after
    it is looked at cannot get different bytes through.
    progress(file, n, of, done, size): the n-th of `of` files, bytes sent and bytes in all, over all files; called from
    any thread. A folder counts with its source size until it is packed.
    gate: the worker's shared answer whether the storage works (storage_gate). budget: seconds after which files that
    are not delivered are left to the background. Their names in outputs/ go to tally["left"]; they are neither
    `failed` nor in `overflow`, and nothing has been decided about them."""
    import stat
    until = time.monotonic() + budget if budget is not None else None
    retry = UploadRetry(gate, until)

    def closed():
        return bool(gate and gate.blocked()) or until is not None and time.monotonic() >= until

    d = workdir / OUT_DIR
    if generated is None and prepared is None:
        try:
            directory = await asyncio.to_thread(os.open, d, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        except FileNotFoundError:
            return []
        except OSError:
            raise AttachmentError("OUTPUT_SNAPSHOT", "unsafe output directory") from None
    baseline = baseline or {}

    from adapters.base import own_secrets
    secrets = own_secrets()
    folders, sizes = set(), {}
    names, weights = {}, {}
    meter = Meter(progress)

    def weigh(name, folder):
        """Bytes this item is expected to send. Only an estimate for the progress shown."""
        if not folder:
            return sizes.get(name, 0)
        try:
            return sum(st.st_size for _, _, st in _members(directory, name) if st)
        except (OSError, TooLarge, UnicodeError):
            return 0

    def scan():
        files = []
        try:
            taken = set(os.listdir(directory))
            for name in sorted(taken):
                try:
                    st = os.lstat(name, dir_fd=directory)
                    folder = stat.S_ISDIR(st.st_mode)
                    if stat.S_ISLNK(st.st_mode) or name == ".git" or (folder and name in IGNORED_DIRS):
                        continue
                    if folder:
                        folders.add(name)
                    else:
                        sizes[name] = st.st_size
                    if folders_only and not folder:
                        continue
                    old = baseline.get(name)
                    if old and old[0] == (None if folder else st.st_size) and old[3] == _digest(directory, name, folder):
                        continue
                except (OSError, TooLarge, UnicodeError):
                    pass  # checked() reports the unreadable item without losing its siblings
                files.append(d / name)
                if progress:
                    weights[name] = weigh(name, name in folders)
                if name in folders:
                    names[name] = safe_local_name(name + ".zip", taken)
                else:
                    names[name] = name
            return files
        finally:
            os.close(directory)

    tally = {} if tally is None else tally
    tally.update(total=0, uploaded=0, packed=0, archive=None, archive_uploaded=False)
    left = tally["left"] = []
    loose = []          # transfers given up on whose thread may still read the snapshot
    if prepared is not None:
        files = []
    elif generated is None:
        files = await asyncio.to_thread(scan)
    else:
        # Only the immutable worker-generated manifest. Never enumerate the agent's outputs/.
        name, data = generated
        files = [d / name]
        names[name] = name
        sizes[name] = weights[name] = len(data)
    tally["total"] = len(files)
    snap_dir = snapshot_dir(workdir)
    done, slots = [], 0

    async def checked(p):
        folder = p.name in folders
        issues, budget = set(), PackBudget(max_bytes, background, closed if gate else None)
        label = p.name
        try:
            if any(key in p.name for key in secrets) or (recovery and _suspect(p.name)):
                label, why = "已隐藏文件名", "contains this worker's credential"
            elif folder:
                snap = await asyncio.to_thread(folder_snapshot, p, max_bytes, snap_dir, issues, budget, recovery)
                if issues and emit:
                    await emit("attachment", {"name": label, "skipped": "、".join(issues), "folder": True})
                if snap and recovery and snap.sha256 in delivered_zips:
                    # A previous run already sent the safe subset. Never upload it again
                    # just because a protected entry is still present in the source tree.
                    snap.close()
                    snap = None
                if snap is None:
                    tally["total"] -= 1
                return snap
            else:
                if generated is not None:
                    snap = await asyncio.to_thread(GeneratedSnapshot, data) if len(data) <= max_bytes else None
                else:
                    snap = await asyncio.to_thread(snapshot, p, max_bytes, snap_dir, **({"recovery": True} if recovery else {}))
                if snap is None:
                    why = "too large"
                elif generated is None and p.name in baseline and baseline[p.name][3] == snap.sha256:
                    snap.close()
                    tally["total"] -= 1
                    return None
                elif snap.holds_secret:
                    snap.close()
                    why = "contains this worker's credential"
                else:
                    return snap
        except TooLarge:
            why = "too large"
        except OutOfTime:
            left.append(p.name)
            return None
        except AttachmentError as e:
            if not failed:
                raise
            why = "磁盘空间不足" if e.code == "OUTPUT_DISK_FULL" else "无法创建上传副本"
        except (OSError, UnicodeError, ValueError, zipfile.LargeZipFile):
            why = "not a readable regular file"
        if emit:
            await emit("attachment", {"name": label, "skipped": why, "folder": folder,
                                      "size": budget.size if folder else sizes.get(p.name)})
        return None

    # A dead address is noticed in seconds. In the foreground no silence may outlast the time there is.
    quick = httpx.Timeout(10, write=min(120, budget or 120), read=min(300, budget or 300)) if gate else None

    async def put(url, piece, mime, halt):
        def transfer():
            try:
                lane = upload_lanes.take(halt.is_set)
            except (OSError, RuntimeError):
                raise AttachmentError("OUTPUT_UPLOAD", "cannot lock a shared upload lane", True) from None
            with lane:
                piece.timeout = quick
                tag = _put(url, piece, mime)
            if gate:
                gate.ok()
            return tag

        pending = asyncio.get_running_loop().run_in_executor(_uploads, copy_context().run, transfer)
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            # Cancelling a coroutine does not stop a thread. Keep the snapshot and the meter alive until it exits.
            halt.set()
            if until is not None:
                loose.append(pending)       # the task must not wait for a dead connection: release() does
            else:
                await asyncio.gather(pending, return_exceptions=True)
            raise
        except BaseException:
            piece.forget()
            raise

    def release(snap):
        """Close a snapshot, but not under a thread that still reads it."""
        busy = [f for f in loose if not f.done()]
        if not busy:
            snap.close()
            return
        waiting = [len(busy)]

        def one(future):
            if not future.cancelled():
                future.exception()          # seen: its upload has already been given up
            waiting[0] -= 1
            if not waiting[0]:
                snap.close()
        for future in busy:
            future.add_done_callback(one)

    async def timely(work):
        if until is None:
            return await work
        try:
            return await asyncio.wait_for(work, max(0.01, until - time.monotonic()))
        except (TimeoutError, asyncio.TimeoutError):
            raise OutOfTime from None

    async def send_parts(aid, snap, up, halt) -> list[dict]:
        """Every part is signed, sent and retried on its own; what has arrived is never sent again."""
        step = up["part_size"]
        etags = {int(k): v for k, v in up.get("received", {}).items()} if checkpoint or up.get("resumable") else {}
        numbers = (n for n in range(1, up["parts"] + 1) if n not in etags)

        async def part(n):
            response = await post(f"/w/tasks/{tid}/attachments/{aid}/parts", {"worker_id": worker_id, "numbers": [n]})
            if _restarted(response):
                raise Restarted("OUTPUT_UPLOAD", "the upload moved to another storage")
            if response.status_code != 200:
                raise storage_trouble("OUTPUT_UPLOAD", f"parts answered {response.status_code}", "unreachable") \
                    if _unreachable(response) else \
                    AttachmentError("OUTPUT_UPLOAD", f"parts answered {response.status_code}", temporary(response))
            start = (n - 1) * step
            piece = Piece(snap, start, min(step, snap.size - start), meter.moved, halt.is_set, client)
            tag = await put(response.json()["urls"][str(n)], piece, None, halt)
            if checkpoint:
                ack = await post(f"/w/tasks/{tid}/attachments/{aid}/received",
                                 {"worker_id": worker_id, "n": n, "etag": tag})
                if ack.status_code != 200:
                    raise AttachmentError("OUTPUT_UPLOAD", "part receipt failed", temporary(ack))
            return tag

        async def runner():
            for n in numbers:
                etags[n] = await UploadRetry(gate, until).call(part, n, stopped=halt.is_set)

        client = await asyncio.to_thread(httpx.Client)
        # A recovery stream has one cursor and yields bandwidth to live tasks.
        lanes = 1 if prepared is not None else upload_lanes.TASK_LANES
        runners = [asyncio.create_task(runner()) for _ in range(min(lanes, up["parts"]))]
        try:
            await asyncio.gather(*runners)
        except BaseException:
            halt.set()      # the parts still being sent stop at their next block
            for task in runners:
                task.cancel()
            await asyncio.gather(*runners, return_exceptions=True)
            raise
        finally:
            await asyncio.to_thread(client.close)
        return [{"n": n, "etag": etags[n]} for n in sorted(etags)]

    async def transmit(name, snap, body, mime, halt):
        """Announce, send and confirm one file."""
        r = await retry.call(post, f"/w/tasks/{tid}/attachments", body)
        if r.status_code != 201:
            raise AttachmentError("OUTPUT_UPLOAD", f"{name}: server answered {r.status_code}", temporary(r))
        a = r.json()
        up = a["upload"]
        parts = None
        if up.get("ready") and prepared is not None:
            return a
        if up.get("multipart"):
            parts = await timely(send_parts(a["id"], snap, up, halt))
        else:
            await timely(retry.call(
                lambda: put(up["url"], Piece(snap, 0, snap.size, meter.moved, halt.is_set), mime, halt)))
        c = await retry.call(post, f"/w/tasks/{tid}/attachments/{a['id']}/complete",
                             {"worker_id": worker_id, "parts": parts})
        if _restarted(c):
            raise Restarted("OUTPUT_UPLOAD", "the upload moved to another storage")
        if c.status_code != 200:
            raise AttachmentError("OUTPUT_UPLOAD", f"{name}: complete answered {c.status_code}", temporary(c))
        return a

    async def send(name, snap, more=None, sources=()) -> bool:
        halt = threading.Event()
        delivered = False
        try:
            size = snap.size
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            body = {"worker_id": worker_id, "name": name, "size": size, "sha256": snap.sha256,
                    "mime": mime, "upload_nonce": os.urandom(16).hex()}
            if checkpoint:
                body["resume_parts"] = True
            for again in range(RESTARTS + 1):
                try:
                    a = await transmit(name, snap, body, mime, halt)     # the same nonce: the same attachment
                    break
                except Restarted as exc:
                    if again == RESTARTS:
                        raise AttachmentError(exc.code, str(exc), True) from None
                    halt.set()
                    halt = threading.Event()
                    meter.again()
            delivered = True
        except OutOfTime:
            left.extend(sources)
            return False
        except (AttachmentError, httpx.TransportError, TimeoutError, asyncio.TimeoutError) as exc:
            if not failed:
                raise
            if gate and getattr(exc, "storage", None):
                left.extend(sources)
                return False
            transient = not isinstance(exc, AttachmentError) or exc.transient
            detail = str(exc) if isinstance(exc, AttachmentError) else "upload failed (network)"
            await failed(name, snap, transient, detail)
            return False
        finally:
            halt.set()
            meter.end(delivered)
        if getattr(snap, "tree", None):
            tally.setdefault("folder_hashes", {})[snap.sha256] = snap.tree
        done.append({"id": a["id"], "name": a["name"], "size": size, "sha256": snap.sha256,
                     "file": None if more or generated else name})  # only files actually in outputs/
        if emit:
            await emit("attachment", {"name": a["name"], "size": size, "role": "output", **(more or {})})
        return True

    if prepared is not None:
        name, snap = prepared
        tally.update(total=1, uploaded=int(await send(name, snap)))
        return done

    rest = []
    for n, p in enumerate(files):
        if slots >= MAX_OUTPUTS:
            rest = files[n:]
            break
        if closed():
            left.extend(x.name for x in files[n:])
            return done
        later = sum(weights.get(x.name, 0) for x in files[n + 1:])
        of = slots + len(files) - n
        place = slots + 1, of if of <= MAX_OUTPUTS else MAX_OUTPUTS + 1      # all past the cap are one more file
        meter.start(names[p.name], *place, weights.get(p.name, 0), later)
        snap = await checked(p)
        if snap is None:
            continue
        meter.start(names[p.name], *place, snap.size, later)
        slots += 1
        try:
            tally["uploaded"] += await send(names[p.name], snap, {"folder": True} if p.name in folders else None,
                                            [p.name])
        finally:
            release(snap)
    if not rest:
        return done

    short = {p.name for p in rest}     # past the cap and not (yet) with the server
    archive = Archive(snap_dir, max_bytes)
    try:
        meter.start(archive_name(len(rest), set(names.values())), slots + 1, slots + 1,
                    sum(weights.get(p.name, 0) for p in rest), 0)
        packed = []
        for n, p in enumerate(rest):
            if closed():
                left.extend(packed + [x.name for x in rest[n:]])
                return done
            before = tally["total"]
            snap = await checked(p)
            if snap is None:
                if tally["total"] < before:
                    short.discard(p.name)
                continue
            try:
                await asyncio.to_thread(archive.add, Path(names[p.name]), snap)
                packed.append(p.name)
            finally:
                snap.close()
        if archive.names:
            name = archive_name(len(archive.names), set(names.values()))
            more = {"packed": len(archive.names)}
            tally.update(packed=len(archive.names), archive=name)
            snap = await asyncio.to_thread(archive.finish)
            meter.start(name, slots + 1, slots + 1, snap.size if snap else 0, 0)
            if snap is None:           # the size cap holds for the zip as for any file
                if emit:
                    await emit("attachment", {"name": name, "skipped": "too large", **more})
            elif await send(name, snap, more, packed):
                tally["archive_uploaded"] = True
                short -= {n for n in short if names[n] in archive.names}
    finally:
        release(archive)
        short -= set(left)
        if not tally["archive_uploaded"] and set(left) & {p.name for p in rest}:
            tally.update(packed=0, archive=None)        # they go up one by one, not as this zip
        if overflow is not None:
            overflow.extend(sorted(short))
    return done


# Per operation, not for the whole transfer: a slow connection goes on for as long as it takes, a dead one is noticed.
PUT_TIMEOUT = httpx.Timeout(30, write=120, read=300)


def _put(url: str, data, mime) -> str:
    """data: bytes, or a Piece (sent block by block; the length is announced, storage takes no chunked body)."""
    headers = {"Content-Type": mime} if mime else {}
    client, timeout = httpx, PUT_TIMEOUT
    if isinstance(data, Piece):
        timeout = data.timeout or timeout
        headers["Content-Length"] = str(len(data))
        client = data.client or httpx
        data = iter(data)
    try:
        r = client.put(url, content=data, headers=headers, timeout=timeout)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise storage_trouble("OUTPUT_UPLOAD", "upload failed (network)", "unreachable") from None
    except httpx.HTTPError:
        raise storage_trouble("OUTPUT_UPLOAD", "upload failed (network)", "broken") from None
    if r.status_code >= 500:
        raise storage_trouble("OUTPUT_UPLOAD", f"storage answered {r.status_code}", "broken")
    if r.status_code != 200:
        raise AttachmentError("OUTPUT_UPLOAD", f"storage answered {r.status_code}", False)
    return r.headers.get("etag", "")


def restore_previous(files, workdir):
    """Download into a fresh private directory. Never overlay current inputs, outputs or the checkout."""
    from worker import prep
    target = workdir / "previous-outputs"
    try:
        target.mkdir(mode=0o700)
    except FileExistsError:
        target = Path(tempfile.mkdtemp(prefix="previous-outputs-", dir=workdir))
    warnings = []
    remaining = prep.MAX_UNPACK_BYTES
    entries = MAX_MEMBERS

    def unpack(path, nested=False):
        nonlocal remaining, entries
        if path.suffix.lower() != ".zip":
            return
        try:
            with zipfile.ZipFile(path) as z:
                mark = z.comment
                if nested and mark != FOLDER_MARK:
                    return
                entries -= len(z.filelist)
                remaining -= sum(info.file_size for info in z.filelist)
                if entries < 0 or remaining < 0 or _free(target) < RESERVE + sum(i.file_size for i in z.filelist):
                    raise ValueError
            with tempfile.TemporaryDirectory(dir=target) as staging:
                dest = Path(staging) / "unpacked"
                prep.unpack(path, dest)  # rejects absolute paths and .., never creates links
                if mark == OVERFLOW_MARK:
                    for child in list(dest.iterdir()):
                        if child.is_file():
                            unpack(child, nested=True)
                children = list(dest.iterdir()) if mark in (FOLDER_MARK, OVERFLOW_MARK) else [dest]
                for child in children:
                    name = path.stem if child == dest else child.name
                    if name in ("", ".", "..") or (path.parent / name).exists():
                        raise ValueError
                    child.rename(path.parent / name)
        except (OSError, ValueError, zipfile.BadZipFile, prep.PrepError):
            warnings.append(path.name)

    with tempfile.TemporaryDirectory(dir=target) as staging:
        got = download_inputs(files, Path(staging))
        for item in got:
            (Path(staging) / item["path"]).rename(target / item["name"])
    for item in got:
        unpack(target / item["name"])
    return target.name, warnings
