"""What a worker says every few seconds, in as few requests and commits as possible.

- event_batch_v1: POST /w/events-batch carries the new output of all orders of one worker, compressed, and is written in
  one transaction. Each order's packet is numbered: one that comes again (its answer was lost) is not written twice.
- beat_renew_v1: the heartbeat names the running orders and renews them in its own transaction.
- output_pace_v1: the answers say which orders somebody is looking at (`watched`). The others send every 5 seconds.

The register / heartbeat reply names what this server does (`uplink`). An older worker does not know the field and goes on
with /w/tasks/{id}/events and /renew; an older server does not send it. Every part has a switch (SWITCHES, 0 = off)."""
import asyncio
import contextvars
import json
import sqlite3
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import anyio
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from common import config

BATCH, RENEW, PACE = "event_batch_v1", "beat_renew_v1", "output_pace_v1"
SWITCHES = {BATCH: "AGENT_RUNTIME_EVENT_BATCH", RENEW: "AGENT_RUNTIME_BEAT_RENEW", PACE: "AGENT_RUNTIME_OUTPUT_PACE"}
ONE_COMMIT = "AGENT_RUNTIME_BEAT_ONE_COMMIT"
PATH = "/w/events-batch"
MAX_PACKED, MAX_BODY = 8 << 20, 32 << 20
MAX_ORDERS = 256
FORGET_S = 3600

# The last packet taken from each order. stream: one run of one lease on one worker.
SCHEMA = """CREATE TABLE IF NOT EXISTS uplink_seen(
  task_id TEXT PRIMARY KEY, stream TEXT NOT NULL, seq INTEGER NOT NULL) WITHOUT ROWID;"""


def switched_on(name):
    return config.get(name) != "0"


def features():
    return [f for f, name in SWITCHES.items() if switched_on(name)]


def reply(worker):
    """For the register / heartbeat answer."""
    return {"uplink": features(), **watched(worker)}


# ---------------------------------------------------------------- who is looking

STREAM_S = 5       # an open stream (order page, compatible API) says so again at least every second
POLL_S = 15        # a page that asks for the order again and again


class Viewers:
    """Orders somebody is looking at now. In memory: after a restart the pages connect or ask again by themselves."""
    LOOK_S = 10    # an order may have moved to another worker

    def __init__(self):
        self.orders = {}         # order -> [until, worker, worker read at]
        self.lock = threading.Lock()
        self.loop = None         # of the server, once a worker has asked

    def seen(self, db, tid, seconds=STREAM_S):
        now = time.monotonic()
        with self.lock:
            entry = self.orders.get(tid)
            new = entry is None or entry[0] <= now
            if not new and now - entry[2] < (self.LOOK_S if entry[1] else 1):     # 1: not leased yet
                entry[0] = max(entry[0], now + seconds)
                return
        row = db.one("SELECT worker_id FROM tasks WHERE id=? AND status IN ('leased','running')", tid)
        worker = row and row["worker_id"]
        found = worker and (new or worker != entry[1])
        with self.lock:
            if new:
                for old in [t for t, e in self.orders.items() if e[0] <= now]:
                    del self.orders[old]
            self.orders[tid] = [now + seconds, worker, now]
        if found and self.loop:
            try:       # the worker's open /w/live request answers at once, not at the next batch
                self.loop.call_soon_threadsafe(self._wake, db.live, worker)
            except RuntimeError:
                pass   # that loop has ended

    @staticmethod
    def _wake(hub, worker):
        if ready := hub.waiters.get(worker):
            ready.set()

    def of(self, worker):
        now = time.monotonic()
        with self.lock:
            return [t for t, (until, w, _) in self.orders.items() if w == worker and until > now]


VIEW = Viewers()


def watched(worker):
    return {"watched": VIEW.of(worker)} if switched_on(SWITCHES[PACE]) else {}


# ---------------------------------------------------------------- output

def receive(s, tid, body):
    """One order's packet, whichever way it came. Inside the caller's write transaction."""
    stream, seq = body.uplink_stream, body.uplink_seq
    numbered = isinstance(stream, str) and 0 < len(stream) <= 64 and type(seq) is int and 0 < seq < 2**53
    if numbered:
        last = s.db.one("SELECT seq FROM uplink_seen WHERE task_id=? AND stream=?", tid, stream)
        # A worker sends number n+1 only after n was answered, so a lower number is always a late copy.
        if last and seq <= last["seq"] and s.owned_task(tid, body):
            return {"ok": True, "accepted": len(body.events), "duplicate": True}
    answer = s._post_events(tid, body)
    if numbered and isinstance(answer, dict):
        s.db.run("""INSERT INTO uplink_seen(task_id,stream,seq) VALUES(?,?,?) ON CONFLICT(task_id)
                    DO UPDATE SET stream=excluded.stream, seq=excluded.seq""", tid, stream, seq)
    return answer


def _one(s, wid, item):
    """{status, body}: what /events would have answered for one packet. What is wrong with it stays its own affair: the others are written."""
    conn = s.db.conn
    waiting = len(conn._after_commit)
    conn.execute("SAVEPOINT uplink_one")
    try:
        if not isinstance(item, dict) or not isinstance(item.get("task_id"), str):
            raise HTTPException(400, {"error_code": "INVALID_PACKET"})
        answer = receive(s, item["task_id"], s.EventsIn(**{**item, "worker_id": wid}))
        status = 200
        if not isinstance(answer, dict):
            status, answer = answer.status_code, json.loads(answer.body)
    except HTTPException as exc:
        status, answer = exc.status_code, exc.detail if isinstance(exc.detail, dict) else {"error_msg": str(exc.detail)}
    except ValidationError:
        status, answer = 422, {"error_code": "INVALID_PACKET"}
    except sqlite3.OperationalError:
        raise           # the database, not the packet: nothing is written, all of it comes again
    except Exception as exc:
        print(f"event batch: one packet failed: {type(exc).__name__}", flush=True)
        status, answer = 500, {"error_code": "ERROR"}
    if status != 200:
        s.db.renewed_hosts = set()       # its note is taken back too
        conn.execute("ROLLBACK TO uplink_one")
        del conn._after_commit[waiting:]
    conn.execute("RELEASE uplink_one")
    return {"status": status, "body": answer}


_forgot = float("-inf")


def forget(db):
    """Numbers are only needed while the order runs."""
    global _forgot
    if time.monotonic() - _forgot >= FORGET_S:
        _forgot = time.monotonic()
        db.run("""DELETE FROM uplink_seen WHERE NOT EXISTS (SELECT 1 FROM tasks
                  WHERE id=uplink_seen.task_id AND status IN ('leased','running'))""")


def write(s, wid, items):
    with s.db.conn.transaction():
        forget(s.db)
        s.db.renewed_hosts = set()
        try:
            return [_one(s, wid, item) for item in items]
        finally:
            s.db.renewed_hosts = None


# A commit waits for the disk. Not on the event loop: there every page and every other machine would wait with it.
# One thread, because the database takes one writer at a time anyway.
_WRITES = ThreadPoolExecutor(1, thread_name_prefix="uplink-write")


async def off_loop(call, *args):
    return await asyncio.get_running_loop().run_in_executor(_WRITES, contextvars.copy_context().run, call, *args)


_poll_ready = False


async def prepare_poll():
    """Starlette's first disconnect check lazily imports AnyIO's asyncio backend, including TLS."""
    global _poll_ready
    if not _poll_ready:
        # Use a fresh context: the ASGI host may itself have entered AnyIO.
        await asyncio.to_thread(contextvars.Context().run, anyio.run, anyio.sleep, 0)
        _poll_ready = True


async def _unpack(request):
    raw = bytearray()
    async for part in request.stream():
        raw += part
        if len(raw) > MAX_PACKED:
            raise HTTPException(413, {"error_code": "TOO_LARGE"})
    if request.headers.get("content-encoding", "").lower() == "gzip":
        unpack = zlib.decompressobj(31)
        try:
            raw = unpack.decompress(bytes(raw), MAX_BODY)
        except zlib.error:
            raise HTTPException(400, {"error_code": "INVALID_BODY"})
        if unpack.unconsumed_tail:
            raise HTTPException(413, {"error_code": "TOO_LARGE"})
        if not unpack.eof:
            raise HTTPException(400, {"error_code": "INVALID_BODY"})
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list) or len(data["tasks"]) > MAX_ORDERS:
        raise HTTPException(400, {"error_code": "INVALID_BODY"})
    return data


class _Unpacked(Request):
    """The same request for the ordinary worker authentication, which reads worker_id from the body."""
    data = None

    async def json(self):
        return self.data


def endpoint(s):
    async def events_batch(request: Request):
        if not switched_on(SWITCHES[BATCH]):
            raise HTTPException(404, {"error_code": "NOT_FOUND"})     # the worker goes back to one request per order
        try:
            data = await _unpack(request)
        except ClientDisconnect:
            return Response(status_code=204)
        seen = _Unpacked(request.scope)
        seen.data = data
        await s.worker_auth(seen, request.headers.get("authorization"))
        VIEW.loop = asyncio.get_running_loop()
        wid = data["worker_id"]
        results = await off_loop(write, s, wid, data["tasks"])
        return JSONResponse({"ok": True, "results": results, **watched(wid)})
    return events_batch


# ---------------------------------------------------------------- heartbeat

def _leases(s, body):
    """{order: the renewal the heartbeat asks for}. `retrying` (0.5.64, also from worker/beat.py) is always honoured."""
    wanted = {}
    if switched_on(SWITCHES[RENEW]) and isinstance(body.leases, dict):
        for tid, value in list(body.leases.items())[:MAX_ORDERS]:
            try:
                wanted[tid] = s.RenewIn(**{**value, "worker_id": body.worker_id, "usage_reconnect": False})
            except (TypeError, ValidationError):
                continue
    for tid, owner in body.retrying.items():
        if owner.worker_id == body.worker_id:
            wanted.setdefault(tid, owner)
    return wanted


def renew_leases(s, body):
    """Renew every order the heartbeat names. Part of its answer: {order: status}, as /renew would have said."""
    out = {}
    for tid, owner in _leases(s, body).items():
        if s.db.one("SELECT 1 FROM tasks WHERE id=?", tid):
            answer = s._renew(tid, owner)
            out[tid] = 200 if isinstance(answer, dict) else answer.status_code
        else:
            out[tid] = 404
    return {"leases": out} if body.leases is not None else {}


async def heartbeat(s, body):
    """All a heartbeat writes in one commit."""
    joined = switched_on(ONE_COMMIT)

    def once():
        try:
            with s.db.conn.transaction() if joined else nullcontext():
                return s._heartbeat(body)
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                # The worker did come to renew: the reaper waits, as after a busy /renew.
                machine = s.accounting_host(body.worker_id)
                for tid, owner in _leases(s, body).items() if machine else ():
                    if s.db.one("SELECT 1 FROM tasks WHERE id=?", tid) and s.owned_task(tid, owner):
                        s.db.busy_renewals[tid] = time.monotonic() + s.silence_limit(machine["host"])
            raise

    try:
        return await s.retry_busy(once)
    except (HTTPException, sqlite3.OperationalError):
        raise
    except Exception as exc:
        if not joined:
            raise
        # One bad section must not take the sign of life and the renewals with it: statement by statement, as before.
        print(f"heartbeat: not in one commit: {type(exc).__name__}", flush=True)
        return await off_loop(s._heartbeat, body)
