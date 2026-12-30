"""Volatile, latest-only fan-out for the task SSE endpoint. Never takes a DB lock."""
import asyncio
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from pydantic_core import from_json, to_json

FEATURE = "live_v1"


@dataclass
class Room:
    listeners: set = field(default_factory=set)
    lease: int = 0
    worker: str = ""
    expires: str = ""
    ticket: str = ""
    latest: tuple = ()
    version: int = 0
    finished: int = 0
    tagged_only: bool = False

    def bind(self, worker, lease, expires):
        if (self.worker, self.lease) != (worker, lease):
            self.worker, self.lease = worker, lease
            self.ticket = secrets.token_hex(12) if lease else ""
            self.latest, self.finished, self.tagged_only = (), 0, False
        self.expires = expires


class Listener:
    def __init__(self):
        self.ready = asyncio.Event()
        self.sent = None
        self.allow_append = False
        self.lease = 0


class Hub:
    def __init__(self):
        self.rooms = {}
        self.auth = OrderedDict()
        self.waiters = {}
        self._idle_polls = {}
        # Commit callbacks can run on a scheduler thread. Only ASGI sets asyncio events.
        self.lock = threading.Lock()

    def remember(self, worker, digest):
        # Reuse the credential already checked on registration / a regular heartbeat.
        with self.lock:
            self.auth[worker] = (digest, time.monotonic() + 45)
            self.auth.move_to_end(worker)
            if len(self.auth) > 4096:
                self.auth.popitem(last=False)

    def revoke(self, worker):
        with self.lock:
            self.auth.pop(worker, None)

    def authorized(self, worker, digest):
        with self.lock:
            saved = self.auth.get(worker)
            return bool(saved and saved[1] > time.monotonic() and secrets.compare_digest(saved[0], digest))

    def watch(self, listener, task, allow_append=False):
        """Refresh only with the already-authorized task read from the regular SSE poll."""
        with self.lock:
            room = self.rooms.get(task["id"])
            if room is None:
                room = self.rooms[task["id"]] = Room()
            lease = task.get("live_lease") if task["status"] in ("leased", "running") else None
            room.bind(task["worker_id"] if lease else "", lease or 0, task["lease_expires_at"] or "")
            if task.get("append_started"):
                room.tagged_only = True
            listener.lease = room.lease
            listener.allow_append = allow_append
            room.listeners.add(listener)
            if room.lease and room.worker in self.waiters:
                self.waiters[room.worker].set()
            if room.latest and (not room.latest[2] or allow_append) and listener.sent != room.version:
                listener.ready.set()

    def require_tag(self, tid):
        # Older workers attach drafts even in private turns. Stop accepting
        # unmarked frames as soon as the first seal releases an addition.
        with self.lock:
            if room := self.rooms.get(tid):
                room.tagged_only = True
                room.latest = ()

    def leave(self, tid, listener):
        with self.lock:
            room = self.rooms.get(tid)
            if room:
                room.listeners.discard(listener)
                if not room.listeners:
                    del self.rooms[tid]

    def watched(self, worker, now):
        with self.lock:
            return {tid: r.ticket for tid, r in self.rooms.items()
                    if r.worker == worker and r.lease and r.expires > now}

    async def wait_for_viewer(self, worker):
        # Only the ASGI loop accesses waiters. Overlapping worker generations share a wake-up.
        ready = self.waiters.setdefault(worker, asyncio.Event())
        # The first timeout removes the worker's event from waiters. Keep each
        # outstanding poll reachable by shutdown even after that timeout.
        poll = object()
        self._idle_polls[poll] = ready
        try:
            await asyncio.wait_for(ready.wait(), 25)
        except asyncio.TimeoutError:
            pass
        finally:
            del self._idle_polls[poll]
            if self.waiters.get(worker) is ready:
                del self.waiters[worker]

    def commit(self, tid, message_id=None):
        with self.lock:
            room = self.rooms.get(tid)
            if not room:
                return
            if message_id is None:
                room.bind("", 0, "")
            elif n := self.number(room, message_id):
                room.finished = max(n, room.finished)
                if room.latest and room.latest[0] <= n:
                    room.latest = ()

    @staticmethod
    def number(room, message_id):
        if isinstance(message_id, str) and len(message_id) <= 64:
            lease, _, seq = message_id.partition(".")
            if lease == str(room.lease) and seq.isascii() and seq.isdecimal():
                return int(seq)
        return 0

    def publish(self, worker, frame, now):
        tid, message, text = frame.get("task_id"), frame.get("message_id"), frame.get("text")
        if not isinstance(tid, str) or not isinstance(text, str) or not text or len(text) > 8000:
            return
        with self.lock:
            room = self.rooms.get(tid)
            if (not room or not room.lease or room.worker != worker or room.expires <= now
                    or frame.get("ticket") != room.ticket):
                return
            tag = {}
            if "append" in frame or "append_id" in frame:
                seq, key = frame.get("append"), frame.get("append_id")
                if (type(seq) is not int or not 1 <= seq <= 32
                        or not isinstance(key, str) or not 0 < len(key) <= 128):
                    return
                tag = dict(append=seq, append_id=key)
            elif room.tagged_only:
                return
            n = self.number(room, message)
            if n <= room.finished or room.latest and n < room.latest[0]:
                return
            # JSON escapes CR and LF. Encode one complete frame (including the SSE
            # separators), avoiding another regex scan and UTF-8 copy per viewer.
            try:
                data = to_json(dict(message_id=message, text=text, at=now, **tag))
                room.version += 1
                room.latest = (n, b"event: live\r\ndata: " + data + b"\r\n\r\n", bool(tag))
            except ValueError:
                return
            for listener in room.listeners:
                if listener.lease == room.lease and (not tag or listener.allow_append):
                    listener.ready.set()

    def take(self, tid, listener, now):
        with self.lock:
            listener.ready.clear()
            room = self.rooms.get(tid)
            if (room and room.lease == listener.lease and room.expires > now
                    and room.latest and (not room.latest[2] or listener.allow_append) and room.version != listener.sent):
                listener.sent = room.version
                return room.latest[1]

    def wake(self):
        for ready in self._idle_polls.values():
            ready.set()
        with self.lock:
            for room in self.rooms.values():
                for listener in room.listeners:
                    listener.ready.set()


async def packets(request):
    """Bounded NDJSON batches, including UTF-8 codepoints split between HTTP chunks."""
    if request.headers.get("content-type") != "application/x-ndjson":
        yield await request.json()
        return
    buf = bytearray()
    async for part in request.stream():
        if not buf and part.endswith(b"\n") and part.count(b"\n") == 1 and len(part) < 6 << 20:
            yield from_json(part)
            continue
        buf.extend(part)
        if len(buf) > 6 << 20:
            raise ValueError()
        while (end := buf.find(b"\n")) >= 0:
            yield from_json(buf[:end])
            del buf[:end+1]
    if buf:
        raise ValueError()
