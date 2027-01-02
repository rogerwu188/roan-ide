"""Private disk for a single self-managed scheduler. No filenames from a URL reach the filesystem.

An object is a regular file or a directory of ordered parts. Finalizing a multipart upload renames
the directory, so even the largest upload never needs a second copy. The existing SQLite ledger
owns file lifetimes. It is checked again on use of a signed URL, including just before a PUT lands.
"""
import asyncio
import errno
import fcntl
import hashlib
import hmac
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from common import config
from common.object_store import StorageError
from server import attach, mirror_storage

LOCAL = "local"
ROUTE = "/v1/local-files/"
LOW = "ATTACHMENT_DISK_FULL"
LOW_TEXT = "服务器硬盘空间不足，请清理文件后重试。"
BLOCK = 512 << 10
PART = re.compile(r"(\d{5})-([0-9a-f]{64})")


def origin():
    # Neither Host nor forwarded headers can choose the destination of uploads.
    host = config.get("AGENT_RUNTIME_PUBLIC_HOST").split(",")[0].strip().lower()
    url = "https://" + host if host else config.get("AGENT_RUNTIME_SERVER_URL").rstrip("/")
    try:
        u = urlsplit(url)
        if (u.hostname and re.fullmatch(r"[a-zA-Z0-9.\-\[\]:]+", u.netloc) and not u.path and not u.query
                and not u.fragment and (u.scheme == "https" or
                    (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")))):
            return url
    except ValueError:
        pass
    raise StorageError("STORAGE_CONFIG")


def require(ok):
    if not ok:
        raise StorageError("STORAGE_REJECTED")


@contextmanager
def disk_errors():
    try:
        yield
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise StorageError(LOW, LOW_TEXT) from None
        raise StorageError("STORAGE_UNREACHABLE") from None


def private_dir(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and not st.st_mode & 0o077)


def signing_key(root):
    path = root / ".signing-key"
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=root) as tmp:
            tmp.write(secrets.token_bytes(32))
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        st = os.fstat(stream.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o600)
        key = stream.read(33)
        require(len(key) == 32)
        return key


class Local:
    place = LOCAL

    def __init__(self, db, scope):
        if not config.self_managed():
            raise StorageError("STORAGE_CONFIG")
        self.scope = scope + "/"
        self.origin = origin()
        self.database = Path(db.path).expanduser().resolve().parent
        self.root = Path(config.get("AGENT_RUNTIME_LOCAL_DIR") or self.database / "local-files").expanduser()
        reserve = config.get("AGENT_RUNTIME_LOCAL_RESERVE_MB") or "2048"
        if not self.root.is_absolute() or not re.fullmatch("[0-9]{1,9}", reserve) or int(reserve) < 1:
            raise StorageError("STORAGE_CONFIG")
        self.reserve = int(reserve) << 20
        with disk_errors():
            private_dir(self.root, True)
            self._secret = signing_key(self.root)

    def available(self):
        with disk_errors():
            free = shutil.disk_usage(self.root).free
            # Also protect SQLite when files live on a different mount.
            if self.database.stat().st_dev != self.root.stat().st_dev:
                if shutil.disk_usage(self.database).free <= self.reserve:
                    return 0
            return max(0, free - self.reserve)

    def check_space(self, size):
        if self.available() < max(size, 4096):
            raise StorageError(LOW, LOW_TEXT)

    @contextmanager
    def locked(self):
        # Only the short check + write or rename, never a network read or a DB call.
        with disk_errors():
            fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def folder(self, key):
        require(key.startswith(self.scope) and ".." not in key.split("/"))
        return self.root / hashlib.sha256(key.encode()).hexdigest()

    def stage(self, key, uid):
        require(isinstance(uid, str) and re.fullmatch("[0-9a-f]{32}", uid))
        return self.folder(key) / uid

    def start_multipart(self, key, mime):
        # Create the directory lazily. No data is left by rejected registrations.
        return secrets.token_hex(16)

    def abort_multipart(self, key, upload_id):
        with self.locked():
            folder = self.folder(key)
            if folder.exists():
                private_dir(folder)
                stage = self.stage(key, upload_id)
                if stage.exists():
                    shutil.rmtree(stage)
                if not any(folder.iterdir()):
                    folder.rmdir()

    def delete(self, key):
        with self.locked():
            folder = self.folder(key)
            if folder.exists():
                private_dir(folder)
                shutil.rmtree(folder)

    def _parts(self, directory):
        private_dir(directory)
        parts = {}
        for path in directory.iterdir():
            match = PART.fullmatch(path.name)
            if match:
                parts[int(match[1])] = '"' + match[2] + '"'
        return parts

    def received(self, key, upload_id):
        with self.locked():
            stage = self.stage(key, upload_id)
            if not stage.parent.exists():
                return {}
            private_dir(stage.parent)
            # A restart can fall between the atomic rename and the SQLite ready update.
            if not stage.exists():
                stage = stage.parent / "object"
            return self._parts(stage) if stage.is_dir() else {}

    def complete_multipart(self, key, upload_id, parts):
        with self.locked():
            stage = self.stage(key, upload_id)
            private_dir(stage.parent)
            final = stage.parent / "object"
            source = stage if stage.exists() else final  # a lost acknowledgement
            require(parts and sorted(self._parts(source).items()) == sorted(parts))
            if source != final:
                stage.rename(final)

    def temporary(self, key, size):
        with self.locked():
            self.check_space(size)
            folder = self.folder(key)
            private_dir(folder, True)
            return tempfile.NamedTemporaryFile(dir=folder, delete=False, buffering=0)

    def write(self, stream, data):
        # Account for simultaneous PUTs and unrelated writers throughout long uploads.
        for i in range(0, len(data), BLOCK):
            piece = memoryview(data)[i:i + BLOCK]
            with self.locked():
                self.check_space(len(piece))
                while piece:
                    written = stream.write(piece)
                    if not written:
                        raise StorageError("STORAGE_UNREACHABLE")
                    piece = piece[written:]

    def publish(self, key, path, digest, query):
        with self.locked():
            folder = self.folder(key)
            private_dir(folder)
            target = folder / "object"
            if query and query.get("uploadId"):
                require(not target.exists())
                stage = self.stage(key, query["uploadId"])
                private_dir(stage, True)
                n = int(query["partNumber"])
                require(1 <= n <= attach.MAX_PARTS)
                target = stage / f"{n:05d}-{digest}"
                for old in stage.glob(f"{n:05d}-*"):
                    if old != target:
                        old.unlink()
            os.replace(path, target)
            return '"' + digest + '"'

    def files(self, key):
        with disk_errors():
            folder = self.folder(key)
            if not folder.exists():
                return []
            private_dir(folder)
            obj = folder / "object"
            if not obj.exists():
                return []
            if obj.is_dir():
                private_dir(obj)
                paths = sorted(p for p in obj.iterdir() if PART.fullmatch(p.name))
            else:
                paths = [obj]
            result = []
            for path in paths:
                st = path.lstat()
                require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
                result.append((path, st.st_size))
            return result

    def head_size(self, key):
        files = self.files(key)
        return sum(size for _, size in files) if files else None

    def chunks(self, key, start=0, length=None, block=BLOCK):
        with disk_errors():
            files = self.files(key)
            require(files)
            for path, size in files:
                if start >= size:
                    start -= size
                    continue
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                    stream.seek(start)
                    start = 0
                    while length is None or length:
                        data = stream.read(block if length is None else min(block, length))
                        if not data:
                            break
                        yield data
                        if length is not None:
                            length -= len(data)
                if length == 0:
                    break

    def request(self, method, key, query=None, body=b"", content_type=None, extra=None):
        """Internal transfers for output copies, the compatibility API and recovery."""
        if method == "GET":
            if self.head_size(key) is None:
                return httpx.Response(404)
            return httpx.Response(200, content=b"".join(self.chunks(key)))
        require(method == "PUT")
        with disk_errors():
            stream = self.temporary(key, len(body))
            try:
                with stream:
                    self.write(stream, body)
                    os.fsync(stream.fileno())
                tag = self.publish(key, stream.name, hashlib.sha256(body).hexdigest(), query)
                return httpx.Response(200, headers={"ETag": tag})
            finally:
                Path(stream.name).unlink(missing_ok=True)

    def signature(self, method, key, params):
        message = "\n".join((self.origin, method, key, urlencode(sorted(params.items()))))
        return hmac.digest(self._secret, message.encode(), "sha256").hex()

    def presign(self, method, key, expires, query=None, at=None):
        self.folder(key)
        params = dict(query or {})
        if params.pop("response-content-disposition", None):
            params["download"] = "1"
        params["expires"] = int(time.time() if at is None else at.timestamp()) + max(1, min(expires, 604800))
        params["sig"] = self.signature(method, key, params)
        name = key.rsplit("/", 1)[1]
        identifier = name.split("-", 1)[0] if name.startswith("a_") else name.removesuffix(".zip")
        return self.origin + ROUTE + identifier + "?" + urlencode(params)


def authorize(app, store, method, identifier, params):
    """Resolve an opaque ID against the live ledger. The signature covers every query argument."""
    from server import attachment_relay

    def allowed(ok):
        if not ok:
            raise HTTPException(403)

    allowed(re.fullmatch("[0-9]{1,12}", params.get("expires", "")) and int(params["expires"]) > time.time())
    if re.fullmatch("[0-9a-f]{32}", identifier):
        row = app.db.one("SELECT * FROM work_snapshots WHERE id=?", identifier)
        allowed(row and method == "PUT" and row["state"] == "pending" and row["store"] == LOCAL
                and row["scope"] == mirror_storage.scope(app.storage_conf()) and row["at"] > app.now(-900))
        key = attachment_relay.snapshot_key(row["scope"], row["tid"], identifier)
        row["key"] = key
    else:
        allowed(re.fullmatch("a_[0-9a-f]{16}", identifier))
        row = app.db.one("SELECT * FROM attachments WHERE id=?", identifier)
        if params.get("recovery") and method == "PUT":
            allowed(not row or row["status"] == "uploading")
            row = app.db.one("""SELECT f.size,f.sha AS sha256,f.name,coalesce(c.tid,r.tid) AS tid
                                FROM delivery_files f LEFT JOIN completion_leases c USING(run)
                                LEFT JOIN delivery_runs r USING(run)
                                WHERE f.aid=? AND f.item=? AND f.done=0 AND coalesce(c.expires,r.expires)>?""",
                             identifier, params["recovery"], app.now())
            allowed(row)
            key = row["key"] = app.attachment_key(row["tid"], identifier, row["name"])
        else:
            # A file of the rescue area (server/rescue_area.py) is uploaded and read under the same rules.
            row = row or app.db.one("SELECT * FROM rescue_files WHERE id=?", identifier)
            allowed(row and row["store"] == LOCAL and row["expires_at"] > app.now()
                    and row["status"] == ("ready" if method == "GET" else "uploading"))
            app.check_object(row)
            key = row["key"]
            if method == "PUT":
                allowed(row["upload_id"] == params.get("uploadId"))
    signed = {k: v for k, v in params.items() if k != "sig"}
    allowed(hmac.compare_digest(store.signature(method, key, signed), params["sig"]))
    if "uploadId" in params:
        chunk = app.db.one("SELECT chunk_bytes FROM kept_transfers WHERE aid=?", identifier)
        step = (chunk and chunk["chunk_bytes"]) or row.get("chunk_bytes") or attach.part_size(row)
        start = (int(params["partNumber"]) - 1) * step
        allowed(0 <= start < row["size"])
        row["size"] = min(step, row["size"] - start)
    return row


def response(store, row, download, byte_range=None):
    size = row["size"]
    if store.head_size(row["key"]) != size:
        raise HTTPException(404)
    mime = (row.get("mime") or "").lower()
    # Never serve active content such as SVG or HTML on the scheduler's own origin.
    if not re.fullmatch(r"image/(?:png|gif|jpeg|webp|avif|bmp)|(?:audio|video)/[a-z0-9.+-]+|text/plain", mime):
        mime = "application/octet-stream"
    disposition = "attachment" if download else "inline"
    headers = {"Content-Disposition": disposition + "; filename*=UTF-8''" + quote(row["name"], safe=""),
               "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "default-src 'none'; sandbox", "X-Content-Type-Options": "nosniff",
               "Accept-Ranges": "bytes"}
    lo, hi = 0, size
    if byte_range:
        match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", byte_range)
        if not match or not any(match.groups()):
            raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})
        if match[1]:
            lo = int(match[1])
            if match[2]:
                hi = min(size, int(match[2]) + 1)
        else:
            lo = max(0, size - int(match[2]))
        if hi <= lo:
            raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})
        headers["Content-Range"] = f"bytes {lo}-{hi - 1}/{size}"
    headers["Content-Length"] = str(hi - lo)
    return StreamingResponse(store.chunks(row["key"], lo, hi - lo), status_code=206 if byte_range else 200,
                             media_type=mime, headers=headers)


async def serve(app, request: Request, identifier):
    if not config.self_managed():
        raise HTTPException(404)
    if len(request.scope["query_string"]) > 1024 or len(request.query_params.multi_items()) != len(request.query_params):
        raise HTTPException(403)
    params = dict(request.query_params)
    if not re.fullmatch("[0-9a-f]{64}", params.get("sig", "")):
        raise HTTPException(403)
    store = await asyncio.to_thread(app.storage_at, LOCAL)

    def lookup():
        return authorize(app, store, request.method, identifier, params)

    try:
        row = await asyncio.to_thread(lookup)
        if request.method == "GET":
            return await asyncio.to_thread(response, store, row, "download" in params, request.headers.get("range"))
        size, key = row["size"], row["key"]
        if request.headers.get("content-length") not in (None, str(size)):
            raise HTTPException(400)
        stream = await asyncio.to_thread(store.temporary, key, size)
        digest = hashlib.sha256()
        remaining = size
        try:
            with stream, disk_errors():
                async for data in request.stream():
                    remaining -= len(data)
                    if remaining < 0:
                        raise HTTPException(413)
                    digest.update(data)
                    await asyncio.to_thread(store.write, stream, data)
                if remaining or ("uploadId" not in params and digest.hexdigest() != row["sha256"]):
                    raise HTTPException(400)
                await asyncio.to_thread(os.fsync, stream.fileno())

            def finish():
                with app.db.conn.transaction():
                    lookup()
                    return store.publish(key, stream.name, digest.hexdigest(), params)

            tag = await asyncio.to_thread(finish)
            return Response(headers={"ETag": tag, "Cache-Control": "no-store"})
        finally:
            Path(stream.name).unlink(missing_ok=True)
    except StorageError as exc:
        if exc.code == LOW:
            raise HTTPException(507, {"error_code": LOW, "error_msg": LOW_TEXT}) from None
        raise HTTPException(503, {"error_code": exc.code}) from None
