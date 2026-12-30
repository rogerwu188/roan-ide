import asyncio
import logging
import threading
from asyncio import sleep
from dataclasses import dataclass, field
from time import monotonic

from server import settlement_transfer as transfer


_ACTIVE = 1
_IDLE = 15
_MAX_RETRY = 300
_log = logging.getLogger(__name__)


@dataclass
class _State:
    lock: threading.Lock = field(default_factory=threading.Lock)
    after: str = ""


async def _drain(work):
    # Cancelling a to_thread awaiter cannot stop SQLite or socket IO. Leave
    # the single-run guard in place until all already submitted work ends.
    future = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        raise


async def _run(app, *, once):
    db = app.db
    if db.settlement_site is None:
        return 0
    if db.conn._transaction_owner == threading.get_ident():
        raise RuntimeError("settlement sync requires its own transactions")
    state = vars(db).setdefault("_settlement_sync", _State())
    if not state.lock.acquire(blocking=False):
        raise RuntimeError("settlement sync already running")
    failures = {}
    retry = _IDLE
    try:
        while app.db is db:
            try:
                result = await _drain(asyncio.to_thread(transfer.send_once, db, app.PRIMARY_HOST))
                active = bool(result)
                retry_all = result is None
            except Exception as exc:
                _log.warning("settlement sync failed (%s)", type(exc).__name__)
                result = None
                retry_all = True
            if once:
                return result
            if retry_all:
                delay = retry
                retry = min(2 * retry, _MAX_RETRY)
            else:
                delay = _ACTIVE if active else _IDLE
                retry = _IDLE
            await sleep(delay)
    finally:
        state.lock.release()




async def run(app):
    """Run until cancelled. Use one job per db and await its shutdown."""
    await _run(app, once=False)
