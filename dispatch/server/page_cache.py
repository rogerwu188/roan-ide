"""Results the console's GETs share for a few seconds, so that a second page does not compute them again.

A key names everything the result depends on: the read, its parameters and what the caller may see (the project scope, or
the whole caller where a result has personal parts). Rights are resolved for every request before the key is made, so a
changed role or project is a different key at once.

One computation per key at a time: later callers wait for its result. After a person writes, results whose computation
began before that write are not used for them (wrote / Shared.get): they never see the state before their own change.

Pages adds what the HTTP reads need: one thread that computes them on a read-only connection, away from the event loop
that answers the workers, and the encoded reply with its ETag."""
import asyncio
import contextvars
import gc
import hashlib
import itertools
import json
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor

from server import console_batch

clock = time.monotonic
SHARING = True                   # off: only requests waiting for the same computation share it (tests/conftest.py)
_order = itertools.count(1)      # one order for "a computation began" and "somebody wrote"
_here = threading.local()        # .computing: the page this thread is working out, if any
_writes: dict = {}               # person -> the order of their last committed write


def person(user) -> str:
    """Who a caller is, the same for their browser session and the keys issued to them."""
    u = user if isinstance(user, dict) else {}
    email = u.get("email") or u.get("agent_owner") or u.get("key_owner")
    return f"member:{email}" if email else f"{u.get('via')}:{u.get('client_id') or u.get('worker_id') or u.get('name')}"


def wrote(user) -> None:
    """After the commit, before the reply. What a page writes while it is computed (a first read that stores its
    default) is no action of the person who opened it."""
    if getattr(_here, "computing", False):
        return
    _writes[person(user)] = next(_order)


class _Entry:
    def __init__(self, key=None):
        self.key = key
        self.order, self.at, self.future = next(_order), clock(), Future()
        # A nested count can start after a commit, but still see the page's earlier SQLite snapshot.
        if page := getattr(_here, "computing", None):
            self.order = page.order
        self.future.set_running_or_notify_cancel()   # a caller that goes away never cancels it for the others


class Shared:
    """Results for at most ttl seconds from the start of their computation. They are shared: never change one."""

    def __init__(self, ttl: float, size: int = 256):
        self.ttl, self.size = ttl, size
        self.entries: OrderedDict = OrderedDict()
        self.cleared = 0
        self.lock = threading.Lock()

    def claim(self, key, user=None):
        """(entry, whether the caller has to compute it)."""
        since = _writes.get(person(user), 0)
        with self.lock:
            # A page whose SQLite snapshot predates a rights change must not repopulate a cleared count.
            page = getattr(_here, "computing", None)
            if page and page.order <= self.cleared:
                return _Entry(key), True
            entry = self.entries.get(key)
            if entry and entry.order > since and (not entry.future.done() or SHARING and clock() - entry.at < self.ttl):
                return entry, False
            limit = clock() - self.ttl
            for old in [k for k, e in self.entries.items() if e.future.done() and e.at <= limit]:
                del self.entries[old]
            while len(self.entries) >= self.size:
                self.entries.popitem(last=False)
            entry = self.entries[key] = _Entry(key)
            return entry, True

    def finish(self, key, entry, compute):
        try:
            entry.future.set_result(compute())
        except BaseException as exc:   # those waiting get the same error, the next caller tries again
            with self.lock:
                if self.entries.get(key) is entry:
                    del self.entries[key]
            entry.future.set_exception(exc)

    def get(self, key, compute, user=None):
        """Blocking: off the event loop, or for a computation that never leaves it."""
        entry, mine = self.claim(key, user)
        if page := getattr(_here, "computing", None):
            # A newly encoded page may contain a cached count from before another reader's write.
            page.order = min(page.order, entry.order)
        if mine:
            self.finish(key, entry, compute)
        return entry.future.result()

    def clear(self):
        with self.lock:
            self.cleared = next(_order)
            self.entries.clear()


class NeedsWriter(BaseException):
    """A read-only computation came to a statement that writes. Not an Exception: nothing on the way handles it."""


class Kept(list):
    """A long list several results contain unchanged: encoded once (Page.encode)."""
    encoded = None


def _dumps(value) -> bytes:
    """As fastapi answers a route's dict. A long list goes in pieces: json holds the interpreter for each call, which is
    a tenth of a second for the lists of a large site."""
    if isinstance(value, list) and len(value) > 50:
        pieces = [_dumps(value[i:i + 50]) for i in range(0, len(value), 50)]
        return b"[" + b",".join(piece[1:-1] for piece in pieces) + b"]"
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except TypeError:
        from fastapi.encoders import jsonable_encoder
        return json.dumps(jsonable_encoder(value), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def encode(value) -> bytes:
    if not isinstance(value, dict):
        return _dumps(value)
    parts = []
    for key, v in value.items():
        if isinstance(v, Kept):
            v.encoded = v.encoded or _dumps(v)
        parts.append(_dumps(str(key)) + b":" + (v.encoded if isinstance(v, Kept) else _dumps(v)))
    return b"{" + b",".join(parts) + b"}"


class Page:
    """One encoded reply. The same content has the same ETag."""

    def __init__(self, value):
        self.body = encode(value)
        self.etag = '"' + hashlib.blake2b(self.body, digest_size=16).hexdigest() + '"'

    def matches(self, header) -> bool:
        """If-None-Match (a proxy that compresses the reply marks the tag as weak)."""
        return any(tag.strip().removeprefix("W/") in (self.etag, "*") for tag in (header or "").split(","))


SWITCH_S = 0.0005   # how long the event loop waits for the interpreter while a page is computed (Python's 5 ms adds up
#                     to a stall over the dozens of statements of one lease)
# Pages wait for each other, never the event loop for several of them. What counts over days has a thread of its own:
# on a disk that is busy it may take seconds, and the machine and order lists do not wait for it. Idle, they cost nothing.
_worker = ThreadPoolExecutor(1, thread_name_prefix="console-pages")
_counting = ThreadPoolExecutor(1, thread_name_prefix="console-pages-days")


class _Quiet:
    """While a page is computed: the event loop gets the interpreter back quickly, and the collector does not search the
    page's rows for garbage (a third of the work, for nothing: they are freed as soon as the page is done)."""

    def __init__(self):
        self.lock, self.n = threading.Lock(), 0

    def __enter__(self):
        with self.lock:
            self.n += 1
            if self.n == 1:
                self.before = sys.getswitchinterval(), gc.isenabled()
                sys.setswitchinterval(min(self.before[0], SWITCH_S))
                gc.disable()

    def __exit__(self, *exc):
        with self.lock:
            self.n -= 1
            if self.n == 0:
                sys.setswitchinterval(self.before[0])
                if self.before[1]:
                    gc.enable()


_quiet = _Quiet()


class Pages(Shared):
    """The console's GETs."""
    TOGETHER_S = 1.0   # the reads one refresh sends use the same rows

    def __init__(self, db, ttl=3.0, size=256):
        super().__init__(ttl, size)
        self.db, self.batches = db, OrderedDict()   # caller -> (order, clock, batch)
        self.last: OrderedDict = OrderedDict()      # key -> (clock, Page), for the reads asked with keep

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.batches.clear()
            self.last.clear()

    async def page(self, key, compute, user, caller=None, days=False, keep=0.0) -> Page:
        """caller: whoever the result depends on beyond its key, for sharing the rows read for them.
        days: it counts over days (_counting).
        keep: for numbers that nobody changes by writing here. An answer up to this many seconds old is given at once
        and a new one is computed beside it: today's usage does not wait behind somebody's report of a month."""
        if keep:
            user = None
            if page := self._last(key, compute, caller, days, keep):
                return page
        since = _writes.get(person(user), 0)
        while True:
            entry, mine = self.claim(key, user)
            if mine:
                self._start(key, entry, compute, user, caller, days, keep)
            page = await asyncio.wrap_future(entry.future)
            # An in-flight page learned the age of its nested result after we joined it.
            if entry.order > since:
                return page

    def _start(self, key, entry, compute, user, caller, days, keep):
        def work():
            page = self._compute(entry, compute, user, caller)
            with self.lock:
                if keep and SHARING and self.entries.get(key) is entry:     # not cleared meanwhile
                    self.last[key] = entry.at, page
                    self.last.move_to_end(key)
                    while len(self.last) > self.size:
                        self.last.popitem(last=False)
            return page
        (_counting if days else _worker).submit(contextvars.copy_context().run, self.finish, key, entry, work)

    def _last(self, key, compute, caller, days, keep):
        with self.lock:
            at, page = self.last.get(key, (0, None))
            age = clock() - at
            if page is None or age >= keep:
                return None
            entry = self.entries.get(key)
            due = age >= self.ttl and not (entry and not entry.future.done())
            if due:
                entry = self.entries[key] = _Entry(key)
        if due:
            self._start(key, entry, compute, None, caller, days, keep)
        return page

    def _batch(self, entry, user, caller):
        """The rows read a moment ago for the same caller. The result is then as old as those rows."""
        with self.lock:
            for old in [k for k, (_, at, _) in self.batches.items() if clock() - at > self.TOGETHER_S]:
                del self.batches[old]
            found = self.batches.get(caller) if SHARING and caller else None
            if found and found[0] > _writes.get(person(user), 0):
                entry.order, entry.at, batch = found
                return batch
            batch, entry.at = console_batch.Batch(self.db), clock()   # it may have waited for its turn
            if caller and self.entries.get(entry.key) is entry:   # not cleared since it was asked for
                self.batches[caller] = (entry.order, entry.at, batch)
            return batch

    def _compute(self, entry, compute, user, caller):
        _here.computing = entry
        try:
            with _quiet:
                return self._run(entry, compute, user, caller)
        finally:
            _here.computing = None

    def _run(self, entry, compute, user, caller):
        batch = self._batch(entry, user, caller)
        try:
            with self.db.conn.reading(display=True), console_batch.use(batch):
                return Page(compute())
        except NeedsWriter:
            # Another GET must not reuse rows read before this initialization.
            with self.lock:
                current = self.batches.get(caller)
                if current and current[2] is batch:
                    del self.batches[caller]
            if self.db.conn.display_since:
                # Initialize defaults against the real data. Never publish a
                # writer result or let a nested Shared.claim cache its counts.
                entry.order = 0
                with self.db.conn.transaction(), console_batch.use(console_batch.Batch(self.db)):
                    compute()
                with self.db.conn.reading(display=True), console_batch.use(console_batch.Batch(self.db)):
                    return Page(compute())
            with console_batch.use(console_batch.Batch(self.db)):
                return Page(compute())
