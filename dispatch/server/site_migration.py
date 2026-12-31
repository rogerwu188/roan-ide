"""A hosted mirror serves its own customer over HTTPS. The primary never receives the export."""
import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from common import config, site_spec
from server import migration_data as data, mirror_storage, site_relay

PATH = "/v1/site-move"
TTL = 120
PRIVATE = {"Cache-Control": "no-store"}
SOURCE = None


def envelope(key, move, payload, clock=time.time):
    body = dict(move=move, timestamp=int(clock()), nonce=secrets.token_hex(16), request=payload)
    body["signature"] = base64.b64encode(key.sign(data.encode(body))).decode()
    return body


def verify(body, grant, now, seen):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    fields = dict(body)
    sig = base64.b64decode(fields.pop("signature"), validate=True)
    data.check(set(fields) == {"move", "timestamp", "nonce", "request"} and fields["move"] == grant["move"]
               and abs(now - fields["timestamp"]) <= 300 and site_spec.ID.fullmatch(fields["nonce"]))
    pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(grant["public_key"], validate=True))
    pub.verify(sig, data.encode(fields))
    for nonce in list(seen):
        if seen[nonce] < now:
            del seen[nonce]
    data.check(fields["nonce"] not in seen)
    seen[fields["nonce"]] = fields["timestamp"] + 300
    return fields["request"]


def remote(move, action):
    return site_relay._exchange(dict(op="site_move", move=move, action=action), 4096, wait=5)


def source_file(app, kind, identifier, start, size):
    if kind == "snapshot":
        row = app.db.one("SELECT * FROM work_snapshots WHERE id=? AND state='current'", identifier)
        url = app.work_snapshot.storage(app, row, "get")["url"]
    else:
        if kind == "rescue":
            row = app.db.one("SELECT *, 'rescue' AS role FROM rescue_files WHERE id=? AND status='ready'", identifier)
        else:
            data.check(kind == "attachment")
            row = app.db.one("SELECT * FROM attachments WHERE id=? AND status='ready'", identifier)
        data.check(row and row["size"] == size)
        url = app.attach_view(row, 300)["url"]
    data.check(url.startswith("https://") and app.trusted_storage_url(url))
    end = min(start + data.BLOCK, size) - 1
    with httpx.stream("GET", url, headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"},
                      timeout=30, follow_redirects=False, trust_env=False) as response:
        if response.status_code == 206:
            data.check(response.headers.get("content-range") == f"bytes {start}-{end}/{size}")
        else:
            data.check(response.status_code == 200 and start == 0 and size <= data.BLOCK)
        out = bytearray()
        for chunk in response.iter_raw():
            data.check(len(out) + len(chunk) <= data.BLOCK)
            out.extend(chunk)
        data.check(len(out) == end - start + 1)
        return bytes(out)


class Source:
    def __init__(self, app, path, host, *, authority=remote, clock=time.time, read_file=source_file):
        self.app, self.db, self.host = app, Path(path), host
        self.authority, self.clock, self.read_file = authority, clock, read_file
        self.base = self.db.parent / ".site-move"
        self.marker = self.base / "switch.json"
        self.lock, self.seen = threading.RLock(), {}
        self.record = json.loads(self.marker.read_bytes()) if self.marker.exists() else {}
        self.phase = self.record.get("phase", "open")
        self.deadline = 0
        self.admission = threading.Lock()
        self.active_requests = 0
        self.writer = None
        self.monitor = None
        self.redirect_only = self.phase in ("switching", "switched")
        self.move = self.record.get("move")
        self.manifest = None
        self.ticket = None

    def clear(self):
        if self.writer:
            self.writer.close()
            self.writer = None
            self.app.db.conn.execute("PRAGMA query_only=OFF")
        self.phase = "open"
        self.marker.unlink(missing_ok=True)
        self.manifest = None
        self.ticket = None

    def discard_preview(self):
        with self.lock:
            if self.phase == "open" and self.manifest and self.deadline + 3600 < self.clock():
                self.manifest = None
                shutil.rmtree(self.base / self.move, ignore_errors=True)

    def expire(self):
        with self.lock:
            if self.phase in ("draining", "frozen") and self.deadline <= self.clock():
                self.clear()
                shutil.rmtree(self.base / self.move, ignore_errors=True)

    def switch(self, grant):
        self.record = dict(phase="switched", move=grant["move"], target=grant["target"],
                           key=grant["public_key"], instance=grant["instance"], switched=grant["switched"], source=grant["source"])
        data.write(self.marker, self.record)
        self.phase = "switched"
        # Keep the write fence until this process exits. A separate maintenance
        # connection must not be able to commit anything behind the snapshot.
        self.manifest = None
        shutil.rmtree(self.base / grant["move"], ignore_errors=True)

    def recover(self):
        with self.lock:
            if self.phase == "switching":
                grant = self.authority(self.move, "resolve")
                if grant["switched"]:
                    self.switch(grant)
                else:
                    self.clear()
            self.expire()

    def purge(self):
        # This runs only on a redirect-only process, never on an open production DB.
        if self.phase != "switched" or self.record.get("purged"):
            return
        if self.clock() < self.record["switched"] + 7 * 86400:
            return
        grant = self.authority(self.move, "read")
        if not grant["purged"]:
            return
        data.check(grant["source"] == self.host == self.record["source"] and grant["move"] == self.move)
        data.check(grant["switched"] == self.record["switched"] and grant["instance"] == self.record["instance"])
        data.check(self.db.name == "runtime.db" and not self.db.is_symlink())
        data.check(self.db.parent.name == grant["site"] and not self.db.parent.is_symlink())
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(self.db) + suffix).unlink(missing_ok=True)
        for name in ("snapshots", "agent-key-vault"):
            path = self.db.parent / name
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
        self.record.update(purged=True)
        data.write(self.marker, self.record)

    def freeze(self):
        # Drain admission before acquiring the SQLite fence. Recheck inside it to
        # include leases issued concurrently with the last heartbeat.
        with self.admission:
            self.phase = "draining"
            if self.active_requests:
                return False
        if self.app.db.one("SELECT 1 FROM tasks WHERE status IN ('running','leased') LIMIT 1"):
            return False
        writer = sqlite3.connect(self.db, isolation_level=None, check_same_thread=False, timeout=5)
        try:
            self.app.db.conn.execute("PRAGMA query_only=ON")
            writer.execute("BEGIN IMMEDIATE")
            if writer.execute("SELECT 1 FROM tasks WHERE status IN ('running','leased') LIMIT 1").fetchone():
                writer.close()
                self.app.db.conn.execute("PRAGMA query_only=OFF")
                return False
            self.writer = writer
            self.phase = "frozen"
            return True
        except BaseException:
            writer.close()
            self.app.db.conn.execute("PRAGMA query_only=OFF")
            raise

    def version(self):
        # The selectable release may have changed before this process restarts.
        return getattr(self.app, "SERVER_CODE", None) or self.app.read_release_code()

    def prepare(self, grant, final):
        directory = self.base / self.move
        commit = self.version()
        data.check(commit and commit == grant["revision"])
        if final and self.phase != "frozen" and not self.freeze():
            return {"waiting": True}
        if self.manifest and self.manifest["final"] == final:
            return self.manifest
        owner = "|".join((grant["site"], self.host, grant["instance"]))
        vault = self.app.key_vault.material_path(str(self.db), self.app.agent_key_site())
        manifest = data.snapshot(self.db, directory, self.app.now(), owner, commit, self.app.project(), vault)
        manifest.update(final=final, generation=secrets.token_hex(16), settings=data.settings(config.get))
        self.ticket = data.digest(data.encode(manifest))
        self.manifest = manifest
        return manifest

    def chunk(self, req):
        m = self.manifest
        data.check(m and req["generation"] == m["generation"])
        kind, n, pos = req["kind"], req["index"], req["offset"]
        data.check(type(n) is int and n >= 0 and type(pos) is int and pos >= 0)
        if kind == "db":
            data.check(n < len(m["parts"]) and pos == n * data.BLOCK)
            return data.read_chunk(self.base / self.move / "runtime.db", pos)
        if kind == "vault":
            data.check("vault" in m and pos == n == 0)
            return data.read_chunk(self.base / self.move / "vault", 0)
        data.check(kind == "file" and n < len(m["files"]))
        record, identifier, size, sha = m["files"][n]
        data.check(pos < size)
        return self.read_file(self.app, record, identifier, pos, size)

    def handle(self, body):
        with self.lock:
            self.expire()
            move = body["move"]
            data.check(site_spec.ID.fullmatch(move))
            grant = self.authority(move, "read")
            data.check(grant["source"] == self.host)
            req = verify(body, grant, self.clock(), self.seen)
            op = req["op"]
            if grant["switched"]:
                if self.phase != "switched":
                    self.switch(grant)
                data.check(op in ("switch", "status"))
                return {"switched": True}
            data.check(grant["expires"] > self.clock() and self.phase not in ("switched", "switching"))
            if self.move != move:
                self.clear()
                if self.move:
                    shutil.rmtree(self.base / self.move, ignore_errors=True)
                self.move = move
            if op == "status":
                return {"switched": False, "phase": self.phase}
            if op in ("cancel", "release"):
                self.clear()
                shutil.rmtree(self.base / move, ignore_errors=True)
                if op == "cancel":
                    self.authority(move, "cancel")
                return {"switched": False}
            data.check(self.version() == grant["revision"])
            self.deadline = self.clock() + TTL
            if op == "hold":
                data.check(self.phase == "frozen" and self.manifest
                           and req["generation"] == self.manifest["generation"])
                return {"held": True}
            if op == "chunk":
                return self.chunk(req)
            if op in ("preview", "final"):
                data.check(op == "final" or self.phase == "open")
                try:
                    result = self.prepare(grant, op == "final")
                    self.deadline = self.clock() + TTL
                    return result
                except BaseException:
                    self.clear()
                    raise
            data.check(op == "switch" and self.phase == "frozen" and self.ticket
                       and req["verified"] == self.ticket and req["confirm"] == grant["target"])
            # Write intent first. An ambiguous network failure must never enable both sides.
            data.write(self.marker, dict(phase="switching", move=move))
            self.phase = "switching"
            self.switch(self.authority(move, f"switch:{grant['attempt']}"))
            return {"switched": True}


def blocked():
    return TARGET_PENDING or SOURCE is not None and (SOURCE.phase != "open" or SOURCE.redirect_only)


def target_state():
    if config.get("AGENT_RUNTIME_SITE_MODE") == "self":
        return config.ENV_FILE.parent / "move.json"


class Gate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope["path"]
        if path in ("/healthz", PATH + "/transfer", PATH + "/verify") or path.startswith(PATH + "/proof/"):
            return await self.app(scope, receive, send)
        source = SOURCE
        submit = False
        if source and scope.get("method") == "POST":
            from server.entry_access import SUBMIT
            submit = SUBMIT.fullmatch(path.rstrip("/")) or path.startswith("/mcp")
        if submit:
            # Streaming model calls can still be posting usage even when there
            # are no leased tasks. Count the whole ASGI exchange, including EOF.
            with source.admission:
                admitted = not blocked()
                if admitted:
                    source.active_requests += 1
            if admitted:
                try:
                    return await self.app(scope, receive, send)
                finally:
                    with source.admission:
                        source.active_requests -= 1
        if not blocked():
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1013})
        from common.move_text import words
        headers = Request(scope).headers
        lang = (headers.get("x-ar-lang") or headers.get("accept-language", "en"))[:2].lower()
        if TARGET_PENDING and path in ("/", "/admin", "/admin/"):
            reply = Response(words(lang, "pending"), media_type="text/plain", headers=PRIVATE)
        elif SOURCE and SOURCE.phase == "switched":
            dest = "https://" + SOURCE.record["target"]
            if (path.startswith(("/v1/", "/w/", "/mcp", "/openai/", "/anthropic/", "/install/"))
                    or Request(scope).headers.get("authorization")):
                reply = JSONResponse({"moved": dest, "public_key": SOURCE.record["key"]}, 409, headers=PRIVATE)
            elif scope["method"] in ("GET", "HEAD"):
                # Never forward old access tokens, query strings or URL credentials.
                reply = RedirectResponse(dest + (path if path.startswith("/admin") else "/admin"), 302, headers=PRIVATE)
            else:
                reply = JSONResponse({"moved": dest}, 409, headers=PRIVATE)
        elif SOURCE and SOURCE.phase == "draining":
            if not submit:
                return await self.app(scope, receive, send)
            reply = JSONResponse({"error_code": "SITE_MOVING", "error_msg": words(lang, "waiting")},
                                 503, headers={"Retry-After": "10"})
        else:
            msg = words(lang, "pending" if TARGET_PENDING else "switching")
            reply = JSONResponse({"error_code": "SITE_MOVING", "error_msg": msg},
                                 503, headers={"Retry-After": "10"})
        return await reply(scope, receive, send)


TARGET_PENDING = False


async def monitor(source, redirect_only):
    while True:
        await asyncio.sleep(2)
        try:
            if source.phase == "open" and not redirect_only:
                if source.manifest and source.deadline + 3600 < source.clock():
                    await asyncio.to_thread(source.discard_preview)
                if not source.manifest and source.phase == "open":
                    return
                continue
            await asyncio.to_thread(source.recover)
            if source.phase == "switched" and redirect_only:
                await asyncio.to_thread(source.purge)
                await asyncio.sleep(58)
            elif (source.phase == "switched") != redirect_only:
                # The hosted systemd web service reopens in redirect-only mode:
                # no writer, maintenance, lease loop or open handle on the retained DB.
                if source.app.http_server is not None:
                    source.app.http_server.should_exit = True
                return
        except Exception:
            await asyncio.sleep(2)


def routes(s):
    from server import migration_billing
    migration_billing.mount(s)

    @s.app.post(PATH + "/transfer")
    async def transfer(request: Request):
        if not SOURCE:
            raise HTTPException(404)
        try:
            data.check(0 < int(request.headers["content-length"]) <= 4096)
            body = await request.json()
            source = SOURCE
            try:
                result = await asyncio.to_thread(source.handle, body)
            finally:
                if (source.phase != "open" or source.manifest) and (not source.monitor or source.monitor.done()):
                    source.monitor = asyncio.create_task(monitor(source, source.redirect_only))
            if isinstance(result, bytes):
                return Response(result, media_type="application/octet-stream", headers=PRIVATE)
            return JSONResponse(result, headers=PRIVATE)
        except Exception:
            raise HTTPException(409, {"error_code": "SITE_MOVE"}) from None

    @s.app.post(PATH + "/verify")
    def verify_target(body: dict):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        if not SOURCE or SOURCE.phase != "switched":
            raise HTTPException(404)
        try:
            target = SOURCE.record["target"]
            data.check(body["moved"] == "https://" + target and site_spec.ID.fullmatch(body["nonce"]))
            pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(SOURCE.record["key"], validate=True))
            pub.verify(base64.b64decode(body["proof"], validate=True),
                       f"roan-move:{target}:{body['nonce']}".encode())
            return JSONResponse({"verified": body["moved"]}, headers=PRIVATE)
        except Exception:
            raise HTTPException(403) from None

    @s.app.get(PATH + "/proof/{nonce}")
    def proof(nonce: str):
        from cryptography.hazmat.primitives import serialization
        state = target_state()
        if not state or not site_spec.ID.fullmatch(nonce) or not (state.parent / "move-origin.json").exists():
            raise HTTPException(404)
        key = serialization.load_pem_private_key((state.parent / "site.key").read_bytes(), password=None)
        payload = ("roan-move:" + s.config.get("AGENT_RUNTIME_PUBLIC_HOST") + ":" + nonce).encode()
        return JSONResponse({"proof": base64.b64encode(key.sign(payload)).decode()}, headers=PRIVATE)

    @s.app.get(PATH + "/files/{aid}")
    def local_download(aid: str, expires: int, token: str):
        if expires < time.time() or not hmac.compare_digest(token, link_token(aid, expires)):
            raise HTTPException(403)
        row = s.db.one("""SELECT * FROM attachments WHERE id=? AND status='ready'
                          AND deleted_at IS NULL AND expires_at>?""", aid, s.now())
        if not row or not (path := local_file(row)):
            raise HTTPException(404)
        return download(path, row)


LINK_KEY = secrets.token_bytes(32)


def local_file(row):
    if not mirror_storage.moved_site() or not data.HEX.fullmatch(row["sha256"]):
        return None
    root = config.get("AGENT_RUNTIME_LOCAL_STORAGE_DIR")
    if root:
        path = Path(root) / row["sha256"]
        if path.is_file() and not path.is_symlink() and path.stat().st_size == row["size"]:
            return path


def download(path, row):
    return FileResponse(path, filename=row["name"], media_type="application/octet-stream",
                        headers={**PRIVATE, "X-Content-Type-Options": "nosniff"})


def link_token(aid, expires):
    return hmac.new(LINK_KEY, data.encode([aid, expires]), hashlib.sha256).hexdigest()


def local_url(row, ttl):
    if local_file(row):
        expires = int(time.time()) + ttl
        aid = row["id"]
        return (f"https://{config.get('AGENT_RUNTIME_PUBLIC_HOST')}{PATH}/files/{aid}"
                f"?expires={expires}&token={link_token(aid, expires)}")


def activate_local(path):
    done = path.parent / "move-complete.json"
    if not path.exists():
        return json.loads(done.read_bytes())
    state = json.loads(path.read_bytes())
    data.check(state["stage"] == "armed")
    data.write(done, state)
    path.unlink(missing_ok=True)
    return state


def committed(path):
    # An interruption after the durable switch but before the CLI received
    # the reply must not leave the customer site permanently fenced.
    from cryptography.hazmat.primitives import serialization
    moved = mirror_storage.moved_site()
    key = serialization.load_pem_private_key((path.parent / "site.key").read_bytes(), password=None)
    body = envelope(key, moved["key_id"], {"op": "status"})
    reply = httpx.post(f"https://{moved['source']}{PATH}/transfer", json=body,
                       follow_redirects=False, trust_env=False, timeout=8)
    reply.raise_for_status()
    return reply.json().get("switched") is True


async def await_commit(path):
    global TARGET_PENDING
    check_at = time.monotonic() + 15
    while path.exists():
        await asyncio.sleep(0.25)
        if path.exists() and time.monotonic() >= check_at:
            try:
                if await asyncio.to_thread(committed, path):
                    activate_local(path)
            except (OSError, ValueError, httpx.HTTPError):
                pass  # Fail closed. Retry with a new challenge.
            check_at = time.monotonic() + 15
    TARGET_PENDING = False


@asynccontextmanager
async def lifecycle(s):
    global SOURCE, TARGET_PENDING
    task = None
    pending = target_state()
    try:
        if pending and pending.exists():
            TARGET_PENDING = True
            if json.loads(pending.read_bytes())["stage"] != "armed":
                # Do not initialize an empty database or seed an additional admin.
                yield False
                return
            task = asyncio.create_task(await_commit(pending))
        elif config.ENV_FILE.parent.parent == mirror_storage.ROOT and not s.primary_site():
            SOURCE = Source(s, s.config.get("AGENT_RUNTIME_DB"), s.config.get("AGENT_RUNTIME_PUBLIC_HOST"))
            if SOURCE.redirect_only:
                SOURCE.monitor = asyncio.create_task(monitor(SOURCE, True))
                yield False
                return
        yield True
    finally:
        if SOURCE:
            task = SOURCE.monitor
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if SOURCE and SOURCE.writer:
            SOURCE.writer.close()
        SOURCE = None
        TARGET_PENDING = False
