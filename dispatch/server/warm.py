"""After a restart of the machine the database file is not in memory, and the first ordinary questions each stood
still for 1 to 2.5 s on hundreds of single page reads. This reads the pages they need once, many at a time.

It runs as a process of its own (`python warm.py DB SECONDS`), for two reasons: it reads the file directly, and closing
such a descriptor inside the server would drop the locks SQLite holds on that file; and it must not take the
interpreter from the requests. Nothing is written, no content leaves it, and it ends after LIMIT_S whatever the disk.
"""
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

LIMIT_S = 9.0
SMALL = 32 << 20            # a database of this size is read in no time anyway
RECENT = 3000               # orders: what the workers still have on disk and ask about
READERS = 6
# Read whole, with all their indexes: every worker request, every lease and the pages pass through these.
TABLES = ("worker_tokens", "workers", "worker_meta", "removed_workers", "machine_info", "machines", "machine_leases",
          "adapter_usage", "disk_policy", "projects", "project_repos", "project_sessions", "members", "member_projects",
          "client_keys", "meta", "sessions", "delivery_runs", "wb_turns", "lease_replies", "usage_owner_pass")
# Only the indexes of these: their rows are many or wide.
INDEXED = ("tasks", "attachments", "task_progress", "task_resume", "usage_part_worker", "events")
LIFECYCLE = "('leased','started','push','requeued','lease_returned','succeeded','failed','cancelled')"
# One order's rows, each with the overflow pages of its last column.
ROWS = ("SELECT total(length(stops)+length(result)) FROM tasks WHERE id=?",
        f"""SELECT total(length(e.payload)),count(l.host) FROM events e INDEXED BY events_kind
            LEFT JOIN token_leases l ON l.event_id=e.id WHERE e.task_id=? AND e.kind IN {LIFECYCLE}""",
        "SELECT total(length(status)) FROM attachments WHERE task_id=?")


class _Pages:
    def __init__(self, path, size, until):
        self.fd, self.size, self.until = os.open(path, os.O_RDONLY), size, until
        self.count = 0

    def late(self):
        return time.monotonic() >= self.until

    def ahead(self, pages):
        """Ask the kernel for all of them at once, neighbours in one piece."""
        start = last = None
        for page in [*pages, None]:
            if last is not None and page == last + 1:
                last = page
                continue
            if start is not None and hasattr(os, "posix_fadvise"):
                os.posix_fadvise(self.fd, (start - 1) * self.size, (last - start + 1) * self.size,
                                 os.POSIX_FADV_WILLNEED)
            start = last = page

    def read(self, pages):
        pages = sorted(pages)
        for i in range(0, len(pages), 256):
            if self.late():
                return
            part = pages[i:i + 256]
            self.ahead(part)
            for page in part:
                yield os.pread(self.fd, self.size, (page - 1) * self.size)
            self.count += len(part)

    def tree(self, root):
        """All pages of one table or index, level by level. A page changed meanwhile at worst names a wrong one."""
        level, seen, top = {root}, set(), os.fstat(self.fd).st_size // self.size
        while level and not self.late():
            seen |= level
            below = set()
            for data in self.read(level):
                if len(data) < self.size or data[0] not in (2, 5):
                    continue        # a leaf
                cells = int.from_bytes(data[3:5], "big")
                below.add(int.from_bytes(data[8:12], "big"))
                for i in range(12, min(12 + 2 * cells, self.size - 1), 2):
                    at = int.from_bytes(data[i:i + 2], "big")
                    below.add(int.from_bytes(data[at:at + 4], "big"))
            level = {n for n in below if 1 < n <= top} - seen


def _connect(path, until):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None,
                           check_same_thread=False)
    conn.execute("PRAGMA query_only=1")
    conn.execute("PRAGMA busy_timeout=1000")
    conn.set_progress_handler(lambda: time.monotonic() >= until, 1000)
    return conn


def _rows(path, ids, until):
    try:
        conn = _connect(path, until)
        for tid in ids:
            for sql in ROWS:
                conn.execute(sql, (tid,)).fetchone()
        conn.close()
    except sqlite3.Error:
        pass    # out of time, or an older schema


def _indexes(conn, path, until):
    pages = _Pages(path, conn.execute("PRAGMA page_size").fetchone()[0], until)
    roots = {}
    for kind, table, name, root in conn.execute(
            "SELECT type,tbl_name,name,rootpage FROM sqlite_master WHERE rootpage>1").fetchall():
        roots.setdefault(table, []).append((kind, name, root))
    for table in (*TABLES, *INDEXED):
        for kind, name, root in roots.get(table, ()):
            # By task and kind: the one way to an order's events that all of these take.
            if name == "events_kind" if table == "events" else kind == "index" or table in TABLES:
                pages.tree(root)
    return pages.count


def run(path, seconds=LIMIT_S):
    began = time.monotonic()
    until = began + seconds
    conn = _connect(path, until)
    count, ids = 0, []
    try:
        count = _indexes(conn, path, until)
        ids = [r[0] for r in conn.execute("SELECT id FROM tasks ORDER BY rowid DESC LIMIT ?", (RECENT,))]
    except sqlite3.OperationalError:
        pass    # out of time
    conn.close()
    readers = [threading.Thread(target=_rows, args=(path, ids[i::READERS], until)) for i in range(READERS)]
    for t in readers:
        t.start()
    for t in readers:
        t.join()
    return dict(seconds=round(time.monotonic() - began, 2), pages=count, orders=len(ids),
                complete=time.monotonic() < until)


def start(path):
    """Never waited for. A new or small database is left alone."""
    try:
        if not path or path == ":memory:" or os.path.getsize(path) < SMALL:
            return
    except OSError:
        return

    def wait():
        # A reader without the right to write cannot make the -shm file; the server is just opening the database.
        until = time.monotonic() + 10
        while not os.path.exists(path + "-shm") and time.monotonic() < until:
            time.sleep(.02)
        try:
            done = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), path, str(LIMIT_S)],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=LIMIT_S + 1, text=True)
            print(f"warm: {done.stdout.strip() or 'failed'}", flush=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"warm: {type(exc).__name__}", flush=True)

    thread = threading.Thread(target=wait, name="warm", daemon=True)
    thread.start()
    return thread


if __name__ == "__main__":
    try:
        os.nice(19)  # just this separate reader and its threads
    except (AttributeError, OSError):
        pass
    print(run(sys.argv[1], float(sys.argv[2])))
