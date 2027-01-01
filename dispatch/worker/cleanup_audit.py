"""Per-operation cleanup receipts. Both cleaner generations use the same private outbox."""
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

from adapters.base import own_secrets

ACTIVE = ContextVar("cleanup_journal", default=None)
NESTED = ContextVar("cleanup_nested", default=False)
PAGE = 128


def database(worker, create=False, wait=2):
    root = Path(worker.work_root)
    base = root / ".state" / "cleanup-audit"
    if not create and not base.is_dir():
        return None
    if base.resolve() != base or not root.is_absolute():
        raise OSError("invalid audit root")
    if create:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OSError("invalid audit directory")
    worker_id = getattr(worker, "worker_id", None) or "local"
    path = base / (hashlib.sha256(worker_id.encode()).hexdigest() + ".sqlite")
    if not create and not path.exists():
        return None
    if os.path.lexists(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise OSError("invalid audit outbox")
    db = sqlite3.connect(path, timeout=wait, check_same_thread=False, isolation_level=None)
    if create:
        db.execute("CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    return db


def pending(worker):
    """Never let a busy or unavailable queue prevent lease renewal."""
    if not getattr(worker, "work_root", None):
        return
    try:
        db = database(worker)
        if db is not None:
            with closing(db):
                rows = db.execute("SELECT payload FROM pending ORDER BY rowid LIMIT ?", (PAGE,)).fetchall()
            if rows:
                return [json.loads(row[0]) for row in rows]
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        logging.warning("cleanup: 清单队列暂时无法读取")


def acknowledge(worker, sent, ack):
    # An operation may have finished while its 'started' record was in flight.
    if not sent or ack != sent[-1]["id"]:
        return
    try:
        db = database(worker)
        if db is None:
            return
        with closing(db):
            db.execute("BEGIN")
            db.executemany("DELETE FROM pending WHERE id=? AND payload=?",
                           [(r["id"], json.dumps(r, ensure_ascii=False)) for r in sent])
            db.commit()
    except (OSError, RuntimeError, sqlite3.Error):
        logging.warning("cleanup: 清单回执未能落盘，下次重送")


class Journal:
    def __init__(self, worker, kind):
        self.run = uuid.uuid4().hex
        self.kind = kind
        self.lock = threading.RLock()
        self.secrets = own_secrets()
        # The worker reads the same queue beside the round: on a busy disk it can hold it for longer than 2 s.
        self.db = database(worker, create=True, wait=10)
        self.removed = set()
        self.plans = {}

    def record(self, path, action, reason, size=None, freed=0, *, event=None, receipt=None, branch=None, program=None):
        from worker.dedicated_guard import secret
        label = str(path)
        if (any(secret(p) for p in Path(label).parts) or any(v in label for v in self.secrets)
                or re.search(r"[\x00-\x1f\ud800-\udfff]|://|[?#]", label) or len(label) > 4096):
            label = "[已隐藏]"
        row = dict(id=event or uuid.uuid4().hex, run=self.run, scope=self.kind, at=int(time.time()),
                   path=label, action=action, reason=reason, bytes=size, freed_bytes=freed)
        if receipt:
            row["receipt"] = receipt
        if branch:
            row["branch"] = branch
        if program:
            row["program"] = program
        with self.lock:
            self.db.execute("INSERT INTO pending VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                            (row["id"], json.dumps(row, ensure_ascii=False)))
            if action == "deleted":
                self.removed.add(str(path))
        return row["id"]

    def retained(self, policy):
        kept = getattr(policy, "finished", {}).get("_kept", getattr(policy, "kept_codes", {}))
        # These rows describe the completed round. Commit together, without
        # imposing a separate disk sync per retained directory.
        with self.lock, self.db:
            self.db.execute("BEGIN")
            for path, code in kept.items():
                if path not in self.removed:
                    program = policy.open_programs.get(Path(path)) if code == "directory_open" else None
                    self.record(path, "kept", code, policy.sizes.get(Path(path)), program=program)


@contextmanager
def sweep(worker, kind, policy=None):
    if policy and policy.dry_run:
        yield
        return
    journal = Journal(worker, kind)
    token = ACTIVE.set(journal)
    event = None
    try:
        event = journal.record("", "started", "sweep")
        yield journal
        try:
            if policy:
                journal.retained(policy)
            result = "interrupted" if policy and (policy.timed_out or policy.failures or policy.missed) else "finished"
            journal.record("", result, "sweep", event=event)
        except sqlite3.OperationalError:
            # Every removal has its own record already. The round's receipt must not be lost with this list.
            logging.warning("cleanup: 本轮保留清单未能落盘，回执照常上报")
    except BaseException:
        if event:
            journal.record("", "interrupted", "sweep", event=event)
        raise
    finally:
        ACTIVE.reset(token)
        journal.db.close()


@contextmanager
def removal(path, reason="rebuildable", size=None, **where):
    """Audit a logical root, never the private rename or each child of a recursive unlink."""
    journal = ACTIVE.get()
    if not journal or NESTED.get():
        yield
        return
    from worker import cleanup
    reason, size = journal.plans.pop(path, (reason, size))
    event = journal.record(path, "started", reason, size, **where)
    token = NESTED.set(True)
    try:
        with cleanup.count_removed() as count:
            try:
                yield
            except BaseException:
                journal.record(path, "partial" if count(entries=True) else "failed", reason, size, count(), event=event, **where)
                raise
            else:
                journal.record(path, "deleted", reason, count() if size is None else size, count(), event=event, **where)
    finally:
        NESTED.reset(token)


def unlink(path, reason):
    if not ACTIVE.get() or NESTED.get():
        return path.unlink()
    from worker import cleanup
    info = path.lstat()
    with removal(path, reason, info.st_size):
        path.unlink()
        cleanup._add_removed(info)


def note(path, action, reason, size=None, freed=0, **where):
    if journal := ACTIVE.get():
        journal.record(path, action, reason, size, freed, **where)
