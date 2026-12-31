"""Fail closed at HTTP admission and acknowledgement even if the HA supervisor stalls."""
import asyncio
import fcntl
import json
import os
from pathlib import Path
import time


def uptime():
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


def permitted(path):
    try:
        return 0 < json.loads(path.read_text()) - uptime() <= 30
    except (ValueError, OSError, TypeError):
        return False


HOLD_WAIT_S = 30


class ReleaseHold:
    """cloudctl upgrade keeps an exclusive flock on this file until the version it started answers /healthz.
    A lock and not the file itself: when cloudctl dies the kernel lets go, so a site can never stay shut.
    Once open, a process stays open for good and looks at nothing any more."""

    def __init__(self, path=None):
        self.path = path
        self.looked = 0

    def held(self):
        if self.path is None:
            return False
        if time.monotonic() - self.looked < 0.05:      # many waiting requests share one look
            return True
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            self.path = None
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            self.looked = time.monotonic()
            return True
        except OSError:
            pass
        finally:
            os.close(fd)
        self.path = None
        return False

    async def opened(self, stopping):
        """Wait for the release to let requests in. False: it did not, or this process is being stopped."""
        end = time.monotonic() + HOLD_WAIT_S
        while self.held():
            if time.monotonic() > end or stopping():
                return False
            await asyncio.sleep(0.1)
        return True


class WriterGate:
    def __init__(self, app, hold=None, stopping=lambda: False):
        self.app = app
        self.hold = hold or ReleaseHold()
        self.stopping = stopping
        path = os.environ.get("AR_HA_GATE")
        self.path = Path(path) if path else None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            if self.hold.path and not await self.hold.opened(self.stopping):
                return await send({"type": "websocket.close", "code": 1013})
            if self.path:
                if not permitted(self.path):
                    return await send({"type": "websocket.close", "code": 1013})
                scope["writer_allowed"] = lambda: permitted(self.path)
        if scope["type"] != "http" or not (self.path or self.hold.path):
            return await self.app(scope, receive, send)
        # Local readiness must work while staging. Public probes must fail when writes are fenced.
        if scope["path"] == "/healthz":
            host = dict(scope.get("headers", ())).get(b"host", b"").partition(b":")[0]
            if host == b"127.0.0.1":
                return await self.app(scope, receive, send)

        async def unavailable():
            await send({"type": "http.response.start", "status": 503, "headers": [(b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b"writer unavailable"})

        # The request body is not read before this point: what is refused here has changed nothing.
        if self.hold.path and not await self.hold.opened(self.stopping):
            return await unavailable()
        if not self.path:
            return await self.app(scope, receive, send)
        if not permitted(self.path):
            return await unavailable()
        rejected = False

        async def checked(message):
            nonlocal rejected
            if rejected:
                return
            if message["type"] == "http.response.start" and not permitted(self.path):
                rejected = True
                return await unavailable()
            if message["type"] == "http.response.body" and not permitted(self.path):
                # Headers may already be on the wire. Never complete a successful response.
                raise ConnectionAbortedError("HA writer permission expired")
            await send(message)

        await self.app(scope, receive, checked)
