"""Answers read from the database that stay right until one of the tables they came from is written.

For what every worker request asks again: is this token valid, may this submitter still use that project. The tables are
taken from the statements themselves, on both sides: `get` notes what its reads name, and a committed write drops every
answer that read its table (or a table one of its triggers writes). A statement nobody can place drops all of them.

Nothing uncommitted is ever kept, and a thread that reads one older state (_LockedConn.reading) neither uses nor adds
answers. Another connection's commit shows in PRAGMA data_version, looked at once a second."""
import re
import threading
import time

WORD = re.compile(r"[A-Za-z_]\w*")
TARGET = re.compile(r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|DELETE\s+FROM|UPDATE(?:\s+OR\s+\w+)?)\s+[\"\[`]?(\w+)", re.I)
SCHEMA = re.compile(r"\s*(?:CREATE|ALTER|DROP)\b", re.I)
LOOK_S, BLIND_S = 1, 5       # other connections: look this often; without a look for this long, read again
KEPT, STATEMENTS = 4096, 4096


class Facts:
    def __init__(self, conn):
        self.conn = conn                # the _LockedConn
        self.here = threading.local()
        self.known = None               # names of the tables and views
        self.values, self.reads, self.writes = {}, {}, {}
        self.clock, self.changed, self.all_changed = 0, {}, 0
        self.dirty, self.dirty_all, self.stale_schema = set(), False, False
        self.outside, self.looked = None, 0.0
        self.on_change = {}   # committed table -> refresh a snapshot while still holding the writer lock

    def ready(self):
        """Once the tables exist. Until then nothing is kept. Holds the connection's lock."""
        with self.conn._lock:
            rows = self.conn._c.execute("SELECT type,lower(name),lower(tbl_name),sql FROM sqlite_master").fetchall()
            names = {r[1] for r in rows if r[0] in ("table", "view")}
            views = {r[1]: {w.lower() for w in WORD.findall(r[3])} & names for r in rows if r[0] == "view"}
            after = {}
            for kind, _, table, sql in rows:
                if kind == "trigger":
                    body = re.split(r"\bBEGIN\b", sql, maxsplit=1, flags=re.I)[-1]
                    after.setdefault(table, set()).update({t.lower() for t in TARGET.findall(body)} & names)
            self.values, self.reads, self.writes = {}, {}, {}
            self.clock += 1
            self.all_changed = self.clock       # the clock never goes back: an answer may be on its way
            self.stale_schema = False
            self.read_as = {n: self._closure(n, views) for n in names}
            self.write_as = {n: self._closure(n, after) for n in names}
            self.known = names

    @staticmethod
    def _closure(name, edges):
        found, todo = {name}, [name]
        while todo:
            for n in edges.get(todo.pop(), ()):
                if n not in found:
                    found.add(n)
                    todo.append(n)
        return frozenset(found)

    # ---- writes: called by _LockedConn, which holds its lock

    def wrote(self, sql):
        """A statement on the shared connection changed something, or may have."""
        if self.known is None:
            return
        tables = self.writes.get(sql)
        if tables is None:
            names = {t.lower() for t in TARGET.findall(sql)} - {"set"}
            if not names or not names <= self.known or SCHEMA.match(sql):
                tables = False
            else:
                tables = frozenset().union(*(self.write_as[n] for n in names))
            if len(self.writes) >= STATEMENTS:
                self.writes = {}
            self.writes[sql] = tables
        if tables is False:
            self.dirty_all = True
            self.stale_schema = self.stale_schema or bool(SCHEMA.search(sql))
        else:
            self.dirty |= tables

    def committed(self):
        if self.dirty_all or self.dirty:
            clock = self.clock + 1
            if self.dirty_all:
                self.all_changed = clock
            for table in self.dirty:
                self.changed[table] = clock
            self.clock = clock
            changed = self.dirty
            self.dirty, self.dirty_all = set(), False
            if self.stale_schema:
                self.ready()
            for table, refresh in self.on_change.items():
                if table in changed:
                    refresh()

    def rolled_back(self):
        self.dirty, self.dirty_all, self.stale_schema = set(), False, False

    # ---- reads

    def read(self, sql):
        """Every statement of this thread, while an answer is being found."""
        found = getattr(self.here, "tables", None)
        if found is None:
            return
        tables = self.reads.get(sql)
        if tables is None:
            names = {w.lower() for w in WORD.findall(sql)} & self.known
            tables = frozenset().union(*(self.read_as[n] for n in names))
            if len(self.reads) >= STATEMENTS:
                self.reads = {}
            self.reads[sql] = tables
        found |= tables

    def _usable(self):
        conn = self.conn
        if self.known is None or getattr(conn._here, "reader", None) is not None:
            return False
        if conn._transaction_owner == threading.get_ident():
            if self.dirty_all:
                return False
        elif conn._transaction_owner is None and conn._c.in_transaction:
            return False                # a bare SAVEPOINT
        late = time.monotonic() - self.looked
        if late > LOOK_S:
            if conn._lock.acquire(blocking=False):
                try:
                    version = conn._c.execute("PRAGMA data_version").fetchone()[0]
                    if version != self.outside:
                        self.outside = version
                        self.clock += 1
                        self.all_changed = self.clock
                    self.looked = time.monotonic()
                finally:
                    conn._lock.release()
            elif late > BLIND_S:
                return False
        return True

    def _own(self):
        """Tables this thread has written in the transaction it is in. All others are as committed: nobody else writes."""
        return self.dirty if self.conn._transaction_owner == threading.get_ident() else frozenset()

    def get(self, key, find):
        """`find()`, or what it answered before. The caller must not change the answer; what depends on the time or the
        settings belongs in `key` or outside."""
        if not self._usable():
            return find()
        entry = self.values.get(key)
        outer = getattr(self.here, "tables", None)
        if entry is not None:
            value, clock, tables = entry
            changed = self.changed
            if (clock >= self.all_changed and all(changed.get(t, 0) <= clock for t in tables)
                    and not self._own().intersection(tables)):
                if outer is not None:
                    outer |= tables
                return value
        clock = self.clock              # before the first read: a commit from here on makes the answer old
        self.here.tables = tables = set()
        try:
            value = find()
        finally:
            self.here.tables = outer
            if outer is not None:
                outer |= tables
        own = self._own()
        if own.intersection(tables) or own is self.dirty and self.dirty_all:
            return value                # from its own writes, which may still be rolled back
        if len(self.values) >= KEPT:
            self.values = {}
        self.values[key] = (value, clock, tuple(tables))
        return value
