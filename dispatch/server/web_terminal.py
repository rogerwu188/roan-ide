"""Site-local WebSocket switch. Only endpoints hold keys for the byte stream."""
import asyncio
import contextlib
import json
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from common import web_terminal as wire
from server import audit_events, machine_types

TICKET_SECONDS = 15
PUBLIC = re.compile(r"B[A-Za-z0-9+/]{86}=")


def local(s, wid):
    row = s.db.one("SELECT id,host,status,last_heartbeat_at,features FROM workers WHERE id=?", wid)
    if (row and row["status"] == "online" and s.worker_online(row) and s.has_feature(row, wire.FEATURE)
            and s.worker_os(row) != "windows" and s.worker_token_kind(wid) != "revoked"):
        key = machine_types.lookup(s.db, row["host"])
        if key:
            return key["machine"]


def origin(s, request):
    host = request.headers.get("host", "").lower()
    tls = s.is_tls(request) or request.url.scheme == "wss"
    expected = ("https://" if tls else "http://") + host
    public = {h.strip().lower() for h in s.config.get("AGENT_RUNTIME_PUBLIC_HOST").split(",") if h.strip()}
    if (request.headers.getlist("origin") != [expected] or not host or request.url.query
            or public and host not in public
            or not tls and request.url.hostname not in ("localhost", "127.0.0.1", "::1")):
        raise HTTPException(403, "ORIGIN")
    return expected


class Ticket(BaseModel):
    worker_id: str = Field(min_length=1, max_length=256)
    resume: str = Field(default="", max_length=64)


@dataclass
class Window:
    sid: str
    wid: str
    machine: str
    email: str
    session: str
    origin: str
    key: str
    mode: str
    browser: object = None
    opened: bool = False
    detached: float = 0
    monitor: object = None


async def receive(socket):
    raw = await socket.receive_text()
    if len(raw) > wire.MAX_FRAME or not isinstance(frame := json.loads(raw), dict):
        raise ValueError
    return frame


async def send(socket, **frame):
    if socket is not None:
        try:
            await asyncio.wait_for(socket.send_json(frame), 4)
        except (OSError, RuntimeError, asyncio.TimeoutError):
            with contextlib.suppress(Exception):
                await socket.close()


async def close(socket, code=1008):
    if socket is not None:
        with contextlib.suppress(Exception):
            await socket.close(code)


class Hub:
    """One per local database. Tickets are single use, never put in a URL."""
    def __init__(self):
        self.tickets = {}
        self.windows = {}
        self.workers = {}
        self.accounts = {}
        self.local_logins = {}  # Populated only by the embedded launcher, never by a remote frame.

    def issue(self, s, request, user, body):
        where = origin(s, request)
        if user.get("via") != "session":
            raise HTTPException(403, "SESSION")
        wid = body.worker_id
        machine = local(s, wid)
        if not machine:
            raise HTTPException(404, "UNAVAILABLE")
        session = s.token_hash(request.cookies[s.SESSION_COOKIE])
        if body.resume:
            old = self.windows.get(body.resume)
            if not old or (old.wid, old.session, old.origin) != (wid, session, where):
                raise HTTPException(410, "ENDED")
        elif sum(w.machine == machine for w in self.windows.values()) >= wire.LIMIT:
            raise HTTPException(409, "LIMIT")
        now = time.monotonic()
        self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
        if len(self.tickets) >= 512:
            raise HTTPException(429, "BUSY")
        ticket = secrets.token_urlsafe(32)
        self.tickets[ticket] = (now + TICKET_SECONDS, session, where, wid, machine, body.resume)
        return JSONResponse({"ticket": ticket}, headers={"Cache-Control": "no-store"})

    def audit(self, s, w, action):
        audit_events.record(s.db, "terminal." + action, w.wid, who=(w.email, "admin", "", "web"))

    async def end(self, s, w):
        if self.windows.pop(w.sid, None) is None:
            return
        if w.monitor and w.monitor is not asyncio.current_task():
            w.monitor.cancel()
        if w.opened:
            self.audit(s, w, "close")
        await asyncio.gather(send(self.workers.get(w.wid), op="close", id=w.sid), close(w.browser, 1000))

    async def watch(self, s, w):
        try:
            while True:
                await asyncio.sleep(1)
                if w.detached and time.monotonic() - w.detached >= wire.GRACE:
                    break
                if (s.db.terminals is not self or local(s, w.wid) != w.machine or not s.db.one(
                        """SELECT 1 FROM sessions_web a JOIN members m USING(project,email)
                           WHERE a.project=? AND token_hash=? AND expires_at>? AND m.role='admin' AND a.email=?""",
                        s.project(), w.session, s.now(), w.email)):
                    break
        finally:
            await self.end(s, w)

    async def attach(self, w):
        # A connected worker can be stuck before it acknowledges the PTY.
        # Only "ready" clears the original deadline, including on resume.
        w.detached = w.detached or time.monotonic()
        worker = self.workers.get(w.wid)
        if worker is None:
            await send(w.browser, op="waiting")
        elif w.browser:
            await send(worker, op="resume" if w.opened else "open", id=w.sid, key=w.key, mode=w.mode)

    async def browser(self, s, ws):
        w = None
        try:
            source = origin(s, ws)
            if not s._admin_role(s.session_user(ws)):
                return
            await ws.accept()
            hello = await asyncio.wait_for(receive(ws), 5)
            grant = self.tickets.pop(hello.get("ticket"), None)
            user = s.session_user(ws)
            if not grant or not s._admin_role(user):
                return
            expires, session, where, wid, machine, resume = grant
            key = hello.get("key", "")
            mode = hello.get("mode", "shell")
            if mode not in wire.MODES:
                return
            if (time.monotonic() >= expires or source != where or local(s, wid) != machine
                    or session != s.token_hash(ws.cookies[s.SESSION_COOKIE]) or not PUBLIC.fullmatch(key)):
                return
            if resume:
                old = self.windows.get(resume)
                if not old or old.key != key or old.session != session:
                    return
                w = old
            else:
                if sum(x.machine == machine for x in self.windows.values()) >= wire.LIMIT:
                    return await close(ws, 4409)
                w = Window(secrets.token_urlsafe(24), wid, machine, user["email"], session, where, key, mode)
                self.windows[w.sid] = w
                w.monitor = asyncio.create_task(self.watch(s, w))
            previous, w.browser = w.browser, ws
            await close(previous, 1000)
            await send(ws, op="session", id=w.sid)
            await self.attach(w)
            while True:
                f = await receive(ws)
                if w.browser is not ws or w.sid not in self.windows:
                    break
                if f.get("op") == "close":
                    await self.end(s, w)
                    break
                if f.get("op") in ("data", "ack") and w.opened:
                    await send(self.workers.get(wid), op=f["op"], id=w.sid, n=f["n"], data=f.get("data"))
        except Exception:
            pass  # never pass frames or parser errors to request logging
        finally:
            if w and w.browser is ws and w.sid in self.windows:
                w.browser = None
                w.detached = w.detached or time.monotonic()
                await send(self.workers.get(w.wid), op="detach", id=w.sid)
            await close(ws)

    async def worker(self, s, ws):
        wid = None
        try:
            auth = ws.headers.get("authorization", "")
            if ws.headers.get("origin") or ws.url.query or not auth.startswith("Bearer "):
                return
            await ws.accept()
            wid = (await asyncio.wait_for(receive(ws), 5))["worker_id"]
            if not isinstance(wid, str) or not s.worker_known(wid, auth[7:]) or not local(s, wid):
                return
            previous, self.workers[wid] = self.workers.get(wid), ws
            await close(previous)
            active = [w for w in self.windows.values() if w.wid == wid]
            await send(ws, op="sync", ids=[w.sid for w in active])
            for w in active:
                await self.attach(w)
            while self.workers.get(wid) is ws:
                try:
                    frame = await asyncio.wait_for(receive(ws), 10)
                except asyncio.TimeoutError:
                    if not s.worker_known(wid, auth[7:]) or not local(s, wid):
                        break
                    continue
                if self.workers.get(wid) is not ws or not s.worker_known(wid, auth[7:]):
                    break
                if frame.get("op") == "accounts":
                    report = {name: frame[name] for name in wire.MODES[1:] if type(frame.get(name)) is bool}
                    if self.accounts.get(wid) != report:
                        self.accounts[wid] = report
                        s.db.pages.clear()
                    continue
                w = self.windows.get(frame.get("id"))
                if not w or w.wid != wid:
                    continue
                op = frame["op"]
                if op == "ended":
                    await self.end(s, w)
                elif op == "ready" and PUBLIC.fullmatch(frame["key"]):
                    if not w.opened:
                        self.audit(s, w, "open")
                        w.opened = True
                    if w.browser:
                        w.detached = 0
                        await send(w.browser, op="ready", key=frame["key"])
                elif op == "data" and w.opened:
                    await send(w.browser, op="data", n=frame["n"], data=frame["data"])
        except Exception:
            pass
        finally:
            if isinstance(wid, str) and self.workers.get(wid) is ws:
                del self.workers[wid]
                if self.accounts.pop(wid, None) is not None:
                    s.db.pages.clear()
                for w in list(self.windows.values()):
                    if w.wid == wid:
                        w.detached = w.detached or time.monotonic()
                        await send(w.browser, op="waiting")
            await close(ws)


def router(s):
    routes = APIRouter()

    @routes.post("/v1/terminal/ticket")
    async def ticket(request: Request, body: Ticket, user=Depends(s.admin_auth)):
        return s.db.terminals.issue(s, request, user, body)

    @routes.websocket("/v1/terminal/channel")
    async def browser(ws: WebSocket):
        await s.db.terminals.browser(s, ws)

    @routes.websocket(wire.WORKER)
    async def worker(ws: WebSocket):
        await s.db.terminals.worker(s, ws)

    return routes
