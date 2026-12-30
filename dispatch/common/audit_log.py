"""Site-local audit chain. Also used from the standard-library-only deployment tools."""
import contextvars
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

# The head detects a missing tail, the anchor is the last *verified* expired row.
# Neither is reconstructed from the remaining rows on restart.
SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log(
 id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
 ip TEXT NOT NULL, method TEXT NOT NULL, action TEXT NOT NULL, object TEXT NOT NULL,
 before TEXT NOT NULL, after TEXT NOT NULL, result TEXT NOT NULL,
 previous TEXT NOT NULL, digest TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_at ON audit_log(at,id);
CREATE INDEX IF NOT EXISTS audit_action ON audit_log(action,id);
CREATE INDEX IF NOT EXISTS audit_search ON audit_log(id,actor,object,action,at);
CREATE TABLE IF NOT EXISTS audit_state(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), anchor INTEGER NOT NULL DEFAULT 0,
 anchor_digest TEXT NOT NULL DEFAULT '', head INTEGER NOT NULL DEFAULT 0,
 head_digest TEXT NOT NULL DEFAULT '', days INTEGER NOT NULL DEFAULT 365,
 destination TEXT NOT NULL DEFAULT '', sent INTEGER NOT NULL DEFAULT 0,
 failed INTEGER NOT NULL DEFAULT 0, mail_stamp TEXT, store_stamp TEXT, platform INTEGER);
INSERT OR IGNORE INTO audit_state(singleton) VALUES(1);
"""
FIELDS = "id at actor role ip method action object before after result previous digest".split()
SYSTEM = ("system", "system", "", "system")
principal = contextvars.ContextVar("audit_principal", default=SYSTEM)


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def digest(values):
    return hashlib.sha256(encode(values).encode()).hexdigest()


def append(conn, action, target, before=None, after=None, result="success", *, who=None, at=None):
    """Caller holds the write transaction (or the triggering SQLite statement)."""
    head, previous = conn.execute("SELECT head,head_digest FROM audit_state").fetchone()
    values = (head + 1, at or utc(), *(who or principal.get()), action, str(target),
              encode(before), encode(after), result, previous)
    signature = digest(values)
    conn.execute("INSERT INTO audit_log VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (*values, signature))
    conn.execute("UPDATE audit_state SET head=?,head_digest=?", (head + 1, signature))
    return head + 1


def mismatch(row, expected, previous):
    fields = tuple(row)
    return (fields[0] != expected or fields[-2] != previous or
            any(not isinstance(v, str) for v in fields[1:]) or fields[-1] != digest(fields[:-1]))


def verify(conn):
    anchor, previous, head, end = conn.execute(
        "SELECT anchor,anchor_digest,head,head_digest FROM audit_state").fetchone()
    last = anchor
    for row in conn.execute("SELECT * FROM audit_log ORDER BY id"):
        if mismatch(row, last + 1, previous) or row[0] > head:
            return {"ok": False, "first_bad": last + 1}
        last, previous = row[0], row[-1]
    if last != head or previous != end:
        return {"ok": False, "first_bad": last + 1 if last < head else last}
    return {"ok": True, "checked": head - anchor, "through": head}


def deployed(path, action, result="success"):
    """Older releases and non-scheduler snapshot sources have no audit tables."""
    if not path.is_file():
        return
    with closing(sqlite3.connect(path, timeout=5)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_state'").fetchone():
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                append(conn, action, "site", result=result, who=SYSTEM)


def restore_history(current, replacement):
    """Run on the private replacement before rename. Keep the current site's chain
    and delivery configuration, even when restoring a backup from before audit.
    """
    if not current.is_file():
        return
    with closing(sqlite3.connect(replacement, uri=True)) as conn:
        conn.execute("ATTACH DATABASE ? AS live", (current.resolve().as_uri() + "?mode=ro",))
        if not conn.execute("SELECT 1 FROM live.sqlite_master WHERE type='table' AND name='audit_state'").fetchone():
            return
        conn.executescript(SCHEMA)
        with conn:
            for table in ("audit_state", "audit_log"):
                conn.execute(f"DELETE FROM main.{table}")
                conn.execute(f"INSERT INTO main.{table} SELECT * FROM live.{table}")
