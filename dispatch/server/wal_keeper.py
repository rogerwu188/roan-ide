"""Moves committed pages from the write-ahead log into the database file on a thread of its own.

SQLite does this inside the commit that makes the log longer than 1000 pages: whoever commits, often the event loop,
waits until the disk has all of them. On a busy disk everybody waited for seconds. Commits stay as durable as before
(synchronous=FULL): each one still waits for its own pages in the log."""
import sqlite3
import threading
from contextlib import closing

from server import background

EVERY_S = 10
LIMIT_PAGES = 16000     # 64 MB: if this thread falls behind or has died, a commit does it after all


def keep(db, stop, every=EVERY_S):
    background.lower_priority()
    done = None
    with closing(sqlite3.connect(db.path, isolation_level=None)) as conn:
        while not stop.wait(every):
            try:
                changes = db.conn.changes()
                if changes != done:
                    # PASSIVE waits for nobody and nobody waits for it: what a reader still needs is left for next time.
                    busy, pages, moved = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    if not busy and pages == moved:
                        done = changes
            except sqlite3.Error as exc:
                print(f"write-ahead log: {type(exc).__name__}", flush=True)


def start(db, stop):
    if not db.path or db.path == ":memory:":
        return None
    db.conn.execute(f"PRAGMA wal_autocheckpoint={LIMIT_PAGES}")
    thread = threading.Thread(target=keep, args=(db, stop), name="wal-keeper", daemon=True)
    thread.start()
    return thread
