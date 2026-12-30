"""Admit one maintenance writer at a time, yielding to waiting application writes."""
import logging
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path


class _Admission:
    # The application already serializes its own connection. Do not serialize
    # foreground connections with each other, or involve any report readers.
    def __init__(self):
        self.condition = threading.Condition()
        self.foreground = 0
        self.maintaining = False

    @contextmanager
    def priority(self):
        with self.condition:
            self.foreground += 1
        try:
            with self.condition:
                self.condition.wait_for(lambda: not self.maintaining)
            yield
        finally:
            with self.condition:
                self.foreground -= 1
                self.condition.notify_all()

    def acquire(self):
        with self.condition:
            self.condition.wait_for(lambda: not self.foreground and not self.maintaining)
            self.maintaining = True

    def release(self):
        with self.condition:
            self.maintaining = False
            self.condition.notify_all()


WRITER = _Admission()
_LOG = logging.getLogger(__name__)


def _statement(sql):
    # Use only a static operation/table name, even for expanded SQL.
    word = sql.split()[0].upper()
    table = re.search(r"\b(?:INTO|UPDATE|FROM|TABLE IF NOT EXISTS|INDEX IF NOT EXISTS)\s+([a-z_]+)", sql, re.I)
    return word + (" " + table[1] if table else "")


class Connections:
    """Dedicated WAL reader, plus a writer reserved only from first DML through commit.

    The entry points use explicit transactions, SAVEPOINTs and occasional
    single-statement updates. A read inside a write transaction must see that
    transaction's changes. Outside it, cursors cannot pin the writer's snapshot.
    """
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.held = False
        self.commits = 0

    @property
    def in_transaction(self):
        return self.writer.in_transaction

    @property
    def yield_due(self):
        return self.held and (WRITER.foreground > 0 or time.monotonic() - self.started >= .010)

    def execute(self, sql, args=()):
        if not self.held and sql.lstrip().upper().startswith(("SELECT", "PRAGMA TABLE_INFO")):
            return self.reader.execute(sql, args)
        return self._write(self.writer.execute, sql, args)

    def executemany(self, sql, args):
        return self._write(self.writer.executemany, sql, args)

    def _write(self, call, sql, args):
        if not self.held:
            WRITER.acquire()
            self.held = True
            self.started = time.monotonic()
            self.operation = _statement(sql)
        elif self.operation in ("BEGIN", "SAVEPOINT"):
            self.operation = _statement(sql)
        try:
            cursor = call(sql, args)
            # Acquiring SQLite's writer may itself wait for foreground traffic.
            # Start the publication budget only once BEGIN IMMEDIATE succeeds.
            if sql.lstrip().upper().startswith("BEGIN IMMEDIATE"):
                self.started = time.monotonic()
            return cursor
        except sqlite3.Error as exc:
            # Never log bound parameters, expanded statements or task material.
            _LOG.error("maintenance %s failed at %s (%s)", threading.current_thread().name,
                       _statement(sql), getattr(exc, "sqlite_errorname", type(exc).__name__))
            raise
        finally:
            self._release()

    def _release(self):
        if self.held and not self.in_transaction:
            elapsed = time.monotonic() - self.started
            self.held = False
            WRITER.release()
            self.commits += 1
            if elapsed > .05:
                _LOG.warning("maintenance %s %s %.1f ms",
                             threading.current_thread().name, self.operation, elapsed * 1000)
            if self.commits % 24 == 0:
                self.writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
            # Yield even on long sequences of single-statement price repairs.
            time.sleep(.003)

    @contextmanager
    def transaction(self):
        if self.in_transaction:
            yield
            return
        with self:
            self.execute("BEGIN IMMEDIATE")
            yield

    def commit(self):
        try:
            self.writer.commit()
        finally:
            self._release()

    def rollback(self):
        try:
            self.writer.rollback()
        finally:
            self._release()

    def __enter__(self):
        return self

    def __exit__(self, typ, exc, tb):
        if typ is None:
            try:
                self.commit()
                return
            except BaseException:
                self.rollback()
                raise
        self.rollback()


@contextmanager
def connection(path):
    uri = Path(path).resolve().as_uri()
    with closing(sqlite3.connect(uri+"?mode=ro", uri=True, isolation_level=None)) as reader, \
            closing(sqlite3.connect(uri+"?mode=rw", uri=True, isolation_level=None)) as writer:
        reader.row_factory = writer.row_factory = sqlite3.Row
        reader.execute("PRAGMA query_only=ON")
        # Separate bounded page caches prevent cold lookups of the same
        # projection indexes during successive short publications.
        reader.execute("PRAGMA cache_size=-8192")
        writer.execute("PRAGMA cache_size=-16384")
        writer.execute("PRAGMA synchronous=NORMAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        conn = Connections(reader, writer)
        try:
            yield conn
        finally:
            conn.rollback()


def schedule(db):
    if not db.path or db.path == ":memory:":
        return
    jobs = ["prices", "members"]
    if db.defer_history:
        jobs.extend(("history", "answers"))
    with db.conn.transaction():
        db.run("DELETE FROM usage_jobs")
        for job in jobs:
            db.run("INSERT INTO usage_jobs VALUES(?)", job)


def finished(conn, job, stop):
    if not stop.is_set() and conn.execute("SELECT 1 FROM sqlite_master WHERE name='usage_jobs'").fetchone():
        conn.execute("DELETE FROM usage_jobs WHERE name=?", (job,))
