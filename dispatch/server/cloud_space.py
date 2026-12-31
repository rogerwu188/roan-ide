"""per-site cloud space for work machines (storage, capacity, upload, release, retrieval).

Each site has one space: state (off / active / readonly / closed), quota_bytes and used_bytes. `off` (the default)
changes nothing in the rest of the system. When active, a worker uploads what a finished task leaves behind
(deliverables, attachments, unpushed work as a rescue bundle, agent session records) through short-lived
presigned URLs; the storage credentials stay on the server. Object
keys are <prefix>/<site>/<random hex>: before signing, a row's key is checked to belong to this site's prefix.

Only a finished upload whose size and R2 multipart ETag match the worker manifest becomes `ready`. Uploads that never
finish are removed after 24 hours and their reservation released. used_bytes counts ready objects only; uploads
in progress reserve their announced size. Capacity is checked on registration: when the space is full, new
uploads are refused with CLOUD_SPACE_FULL while existing files stay readable. Crossing 80%, 95% and 100% records
one administrator alert each. `readonly` allows downloads only; `closed` allows neither reading nor writing.

The primary issues capacity through server.cloud_control. Only status is available offline.

Logs and errors carry codes, sizes and digests only: never a signed URL, a credential or file content.
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional


from common import cloud_git, config, signed_logs  # noqa: F401
from server import site_reset
from server import cloud_legacy, task_status
from common.object_store import S3, StorageError

SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_space(
 site TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'off',
 quota_bytes INTEGER NOT NULL DEFAULT 0, used_bytes INTEGER NOT NULL DEFAULT 0, updated_at TEXT);
CREATE TABLE IF NOT EXISTS cloud_objects(
 id TEXT PRIMARY KEY, site TEXT NOT NULL, project TEXT NOT NULL DEFAULT '', task TEXT,
 category TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
 key TEXT NOT NULL, status TEXT NOT NULL, source_machine TEXT,
 created_at TEXT NOT NULL, last_used_at TEXT, ready_at TEXT, upload_id TEXT, mime TEXT,
 members TEXT, deleted_at TEXT);
CREATE INDEX IF NOT EXISTS cloud_objects_site ON cloud_objects(site, status);
CREATE INDEX IF NOT EXISTS cloud_objects_task ON cloud_objects(site, task);
CREATE INDEX IF NOT EXISTS cloud_objects_key ON cloud_objects(site,key);
CREATE INDEX IF NOT EXISTS cloud_objects_project ON cloud_objects(site, project);
DROP INDEX IF EXISTS cloud_objects_ident;
CREATE UNIQUE INDEX IF NOT EXISTS cloud_objects_scope ON cloud_objects(
 site, project, COALESCE(task, ''), category, path, size, sha256) WHERE status IN ('uploading', 'ready');
CREATE TABLE IF NOT EXISTS cloud_snapshots(
 site TEXT NOT NULL, project TEXT NOT NULL, task TEXT NOT NULL, source_machine TEXT NOT NULL,
 generation TEXT NOT NULL, objects TEXT, updated_at TEXT NOT NULL,
 PRIMARY KEY(site,project,task));
CREATE TABLE IF NOT EXISTS cloud_alerts(
 site TEXT NOT NULL, level INTEGER NOT NULL, at TEXT NOT NULL,
 used_bytes INTEGER, quota_bytes INTEGER, PRIMARY KEY(site, level));
CREATE TABLE IF NOT EXISTS cloud_alert_seen(
 site TEXT NOT NULL, level INTEGER NOT NULL, member_id TEXT NOT NULL, seen_at TEXT NOT NULL,
 PRIMARY KEY(site,level,member_id));
CREATE TABLE IF NOT EXISTS cloud_purchases(
 id INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, actor TEXT NOT NULL, member_id TEXT,
 at TEXT NOT NULL, action TEXT NOT NULL, previous_quota_bytes INTEGER NOT NULL, quota_bytes INTEGER NOT NULL,
 delta_bytes INTEGER NOT NULL, purchased_bytes INTEGER NOT NULL, previous_state TEXT NOT NULL, state TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS cloud_purchases_site ON cloud_purchases(site,id);
"""

STATES = ("off", "active", "readonly", "closed")
THRESHOLDS = (80, 95, 100)
PART_SIZE = 32 * 1024 * 1024
MAX_PARTS = 10000
UPLOAD_URL_TTL = 900
DOWNLOAD_URL_TTL = 1800
STALE_UPLOAD_S = 24 * 3600
CATEGORIES = ("output", "attachment", "salvage", "session", "other", cloud_git.CATEGORY)
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class CloudError(Exception):
    """A refusal with a stable code; message is trusted text only (never a URL, key or body)."""

    def __init__(self, code: str, msg: str = "", status: int = 409):
        super().__init__(msg or code)
        self.code = code
        self.msg = msg or code
        self.status = status


def _now(offset: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---- configuration (server-side only; the worker never receives any of it)

_control = None


def bind(control):
    global _control
    _control = control


def site_id() -> str:
    # Workers and mirror settings cannot supply or override this identity.
    return _control.scope if _control else "main"


def storage() -> tuple[dict, S3]:
    client = _control.client if _control else None
    if not client:
        raise CloudError("STORAGE_NOT_READY", "R2 尚未就绪，等待主站同步", 503)
    return {"site": site_id()}, client


def new_key(site: Optional[str] = None) -> str:
    if site and site != site_id():
        raise CloudError("STORAGE_SCOPE", status=403)
    return f"cloud/{site_id()}/{secrets.token_hex(16)}"


def verify_key(key: str, site: Optional[str] = None) -> None:
    expected = f"cloud/{site_id()}/"
    if (site and site != site_id()) or not isinstance(key, str) or not re.fullmatch(
            re.escape(expected) + r"[0-9a-f]{32}", key):
        raise CloudError("STORAGE_SCOPE", "object key outside this site", 403)


# ---- space row and capacity

def _site(db, site: Optional[str]) -> str:
    return _check_name(site or site_id(), "site", SITE_RE)


def ensure_space(db, site: Optional[str] = None) -> dict:
    s = _site(db, site)
    row = db.one("SELECT * FROM cloud_space WHERE site=?", s)
    if row is None:
        db.run("INSERT OR IGNORE INTO cloud_space(site, state, quota_bytes, used_bytes, updated_at) VALUES(?,?,?,?,?)",
               s, "off", 0, 0, _now())
        row = db.one("SELECT * FROM cloud_space WHERE site=?", s)
    return dict(row)


def get_space(db, site: Optional[str] = None) -> dict:
    return ensure_space(db, site)


FEATURE = "cloud_space_v1"
UPLOAD_FEATURE = "cloud_upload_v1"


def feature_state(db) -> dict:
    row = db.one("SELECT state FROM cloud_space WHERE site=?", site_id())
    return {FEATURE: row["state"] if row else "off"}


def set_space(db=None, quota: Optional[int] = None, state: Optional[str] = None, *,
              quota_bytes: Optional[int] = None, site: Optional[str] = None, now_fn=_now,
              actor="server", member_id=None, activate=False) -> dict:
    """Trusted server entry point. HTTP callers supply an authenticated admin, never a body identity."""
    # Also support set_space(quota, state) inside the running scheduler.
    if db is None or type(db) is int:
        if type(db) is int:
            quota, state = db, quota if quota is not None else state
        from server import app
        db = app.db
    if quota_bytes is not None:
        quota = quota_bytes
    if quota is not None:
        if type(quota) is not int or not 0 <= quota < 2**63:
            raise CloudError("BAD_SPACE", "quota_bytes must be a non-negative integer", 400)
    if state is not None and state not in STATES:
        raise CloudError("BAD_SPACE", "state must be one of " + ", ".join(STATES), 400)
    s = _site(db, site)
    with db.conn.transaction():
        cur = ensure_space(db, s)
        new_quota = cur["quota_bytes"] if quota is None else quota
        new_state = cur["state"] if state is None else state
        if activate and cur["state"] == "off" and new_quota > 0:
            new_state = "active"
        delta = new_quota - cur["quota_bytes"]
        if delta or new_state != cur["state"]:
            ts = now_fn()
            action = ("purchase" if delta > 0 and not cur["quota_bytes"] else
                      "expand" if delta > 0 else "shrink" if delta < 0 else "state")
            db.run("UPDATE cloud_space SET state=?, quota_bytes=?, updated_at=? WHERE site=?",
                   new_state, new_quota, ts, s)
            db.run("""INSERT INTO cloud_purchases(site,actor,member_id,at,action,previous_quota_bytes,
                       quota_bytes,delta_bytes,purchased_bytes,previous_state,state)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                   s, actor, member_id, ts, action, cur["quota_bytes"], new_quota, delta, max(delta, 0),
                   cur["state"], new_state)
        return recalc(db, s, now_fn)


def purchase_history(db, limit, offset):
    site = site_id()
    rows = db.all("""SELECT * FROM cloud_purchases WHERE site=? ORDER BY id DESC LIMIT ? OFFSET ?""",
                  site, limit + 1, offset)
    return {"purchases": [dict(row) for row in rows[:limit]],
            "next_offset": offset + limit if len(rows) > limit else None}


def _ide_bytes(db, site, status):
    # Each scheduler owns one site's attachment ledger. Standalone cloud databases predate it.
    if site != site_id() or not db.one("SELECT 1 FROM sqlite_master WHERE name='ide_artifacts'"):
        return 0
    return db.one("SELECT COALESCE(SUM(size),0) AS n FROM attachments WHERE role='ide' AND status=?", status)["n"]


def _reserved(db, site: str, now_fn=_now) -> int:
    cutoff = now_fn(-STALE_UPLOAD_S)
    row = db.one("""SELECT COALESCE(SUM(size),0) AS n FROM cloud_objects
                    WHERE site=? AND status='uploading' AND created_at>?""", site, cutoff)
    return int(row["n"] or 0) + _ide_bytes(db, site, "uploading")


def recalc(db, site: str, now_fn=_now) -> dict:
    """Refresh used_bytes (ready only), reserved and the capacity alerts. Returns the space row."""
    ready = db.one("SELECT COALESCE(SUM(size),0) AS n FROM cloud_objects WHERE site=? AND status='ready'", site)
    used = int(ready["n"] or 0) + _ide_bytes(db, site, "ready")
    db.run("UPDATE cloud_space SET used_bytes=? WHERE site=?", used, site)
    row = db.one("SELECT * FROM cloud_space WHERE site=?", site)
    if row is not None:
        _alerts(db, site, used, int(row["quota_bytes"]), now_fn)
    return dict(row) if row else {}


def _alerts(db, site: str, used: int, quota: int, now_fn=_now) -> list:
    """Record each threshold once when verified usage reaches it."""
    if quota <= 0:
        return []
    for level in THRESHOLDS:
        if used * 100 >= quota * level:
            db.run("""INSERT OR IGNORE INTO cloud_alerts(site, level, at, used_bytes, quota_bytes)
                      VALUES(?,?,?,?,?)""", site, level, now_fn(), used, quota)
    return alert_rows(db, site)


def alert_rows(db, site: str) -> list:
    return [dict(level=r["level"], at=r["at"], used_bytes=r["used_bytes"], quota_bytes=r["quota_bytes"])
            for r in db.all("SELECT * FROM cloud_alerts WHERE site=? ORDER BY level", site)]


NOTICE_PREFIX = "cloud-space-"


def admin_notices(db, member_id):
    """Project the site's durable alerts into the current admin's private system inbox.

    There is no public task, project inbox or forwardable ticket. Removing a role
    immediately revokes access. Read receipts belong to one membership instance.
    """
    site = site_id()
    if not member_id:
        return []
    extra = db.cloud.notices(member_id) if hasattr(db, "cloud") else []
    if feature_state(db)[FEATURE] == "off":
        return extra
    rows = db.all("""SELECT a.*, r.seen_at FROM cloud_alerts a LEFT JOIN cloud_alert_seen r
                     ON r.site=a.site AND r.level=a.level AND r.member_id=?
                     WHERE a.site=? ORDER BY a.level""", member_id, site)
    return [{"id": f"{NOTICE_PREFIX}{site}-{r['level']}", "kind": "inbox", "system": True,
             "arrived": r["at"], "seen": r["seen_at"], "submitter": "云空间", "display_name": site,
             "title": f"站点云空间已使用 {r['level']}%" if r["level"] < 100 else "站点云空间已满",
             "prompt": f"全站已用 {r['used_bytes']} 字节，总容量 {r['quota_bytes']} 字节。请检查用量或调整容量。",
             "links": [], "can_close": False} for r in rows] + extra


def mark_notice_seen(db, member_id, notice_id, now_fn=_now):
    site = site_id()
    if member_id and hasattr(db, "cloud") and any(n["id"] == notice_id for n in db.cloud.events()):
        db.run("INSERT OR IGNORE INTO cloud_notice_reads VALUES(?,?,?)", notice_id, member_id, now_fn())
        return True
    for level in THRESHOLDS:
        if (member_id and notice_id == f"{NOTICE_PREFIX}{site}-{level}"
                and db.one("SELECT 1 FROM cloud_alerts WHERE site=? AND level=?", site, level)):
            db.run("""INSERT OR IGNORE INTO cloud_alert_seen(site,level,member_id,seen_at)
                      VALUES(?,?,?,?)""", site, level, member_id, now_fn())
            return True
    return False


def _capacity(db, row, now_fn):
    """All reservations and ready bytes draw from one site total, regardless of caller."""
    quota, used = int(row["quota_bytes"]), int(row["used_bytes"])
    reserved = _reserved(db, row["site"], now_fn)
    return {"state": row["state"], "quota_bytes": quota, "used_bytes": used,
            "reserved_bytes": reserved, "available_bytes": max(0, quota - used - reserved)}


def space_view(db, site: Optional[str] = None, *, admin=False, now_fn=_now) -> dict:
    """Project permissions constrain file listings only. A broad project grant is not an admin role."""
    s = _site(db, site)
    row = ensure_space(db, s)
    if not admin:
        return {key: row[key] for key in ("quota_bytes", "used_bytes")}
    dist = db.all("""SELECT project, SUM(size) AS bytes, COUNT(*) AS files
                     FROM cloud_objects WHERE site=? AND status='ready'
                     GROUP BY project ORDER BY bytes DESC, project""", s)
    return _capacity(db, row, now_fn) | {
        "site": s, "updated_at": row["updated_at"], "by_project": [dict(r) for r in dist],
        "alerts": alert_rows(db, s), "thresholds": list(THRESHOLDS),
    }


# ---- objects

def _check_name(value: str, what: str, pattern: re.Pattern) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise CloudError("BAD_REQUEST", f"invalid {what}", 400)
    return value


def _clean_path(path: str) -> str:
    """A relative path inside the task's own tree: no absolute path, no traversal, no NUL."""
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path or len(path) > 1024:
        raise CloudError("BAD_REQUEST", "invalid path", 400)
    p = path.replace("\\", "/")
    parts = p.split("/")
    if p.startswith("/") or any(x in ("", ".", "..") for x in parts):
        raise CloudError("BAD_REQUEST", "invalid path", 400)
    return p


def _state_guard(db, site: str, write: bool = False, read: bool = False) -> dict:
    row = ensure_space(db, site)
    state = row["state"]
    if write:
        if state == "off":
            raise CloudError("CLOUD_SPACE_OFF", "cloud space is off", 409)
        if state == "readonly":
            raise CloudError("CLOUD_SPACE_READONLY", "cloud space is read-only", 409)
        if state == "closed":
            raise CloudError("CLOUD_SPACE_CLOSED", "cloud space is closed", 409)
    if read:
        if state == "off":
            raise CloudError("CLOUD_SPACE_OFF", "cloud space is off", 409)
        if state == "closed":
            raise CloudError("CLOUD_SPACE_CLOSED", "cloud space is closed", 409)
    return row


def _object_view(row, with_members: bool = True) -> dict:
    out = {k: row[k] for k in ("id", "project", "task", "category", "path", "size", "sha256", "status",
                               "source_machine", "created_at", "last_used_at", "ready_at")}
    if with_members:
        try:
            out["members"] = json.loads(row["members"]) if row["members"] else None
        except (TypeError, ValueError):
            out["members"] = None
    return out


def _parts_for(size: int) -> int:
    return 1 if size <= PART_SIZE else -(-size // PART_SIZE)


def _get_row(db, oid: str, site: str) -> dict:
    row = db.one("SELECT * FROM cloud_objects WHERE id=? AND site=?", oid, site)
    if row is None:
        raise CloudError("CLOUD_NOT_FOUND", "no such object", 404)
    return dict(row)


def _queue_delete(db, row, now_fn=_now):
    """Claim before touching S3. A late verifier must never resurrect a deletion or delete a ready object."""
    with db.conn.transaction():
        changed = db.run("""UPDATE cloud_objects SET status='deleting', deleted_at=? WHERE site=? AND id=?
                            AND status='uploading'""", now_fn(), row["site"], row["id"])
        if changed.rowcount:
            recalc(db, row["site"], now_fn)
            return True
    return False


class HostedStore:
    """The mirror manages its files. Only the primary operates the platform bucket."""
    def call(self, action, key, **fields):
        from server import site_link_client
        try:
            return site_link_client.client().exchange(dict(op="cloud_object", action=action, key=key, **fields), wait=35)
        except (ValueError, OSError):
            raise StorageError("STORAGE_NOT_READY") from None

    def start_multipart(self, key, mime):
        return self.call("begin", key, mime=mime)["upload"]

    def abort_multipart(self, key, upload):
        self.call("abort", key, upload=upload)

    def complete_multipart(self, key, upload, parts):
        return self.call("finish", key, upload=upload, parts=parts)

    def presign(self, method, key, ttl, query=None):
        if method == "GET":
            return self.call("get", key, ttl=ttl)["url"]
        return self.call("part", key, ttl=ttl, upload=query["uploadId"], number=query["partNumber"])["url"]

    def delete(self, key):
        self.call("delete", key)


def hosted(control, site, message):
    """Fixed verbs, object namespace, TTL ceilings and permissions from the authenticated grant."""
    control.require_primary()
    action, key = message["action"], message["key"]
    fields = {"uploads": (), "head": (), "begin": ("mime",), "abort": ("upload",),
              "finish": ("upload", "parts"), "delete": (), "get": ("ttl",),
              "part": ("ttl", "upload", "number")}
    if (set(message) != {"op", "key", "action", *fields[action]}
            or not re.fullmatch("cloud/" + re.escape(site.name) + "/[0-9a-f]{32}", key)):
        raise ValueError
    with control.lock:
        state = control.grant(site)["state"]
        store = control.client
    if not store or not (state == "active" or state == "readonly" and action in ("get", "head")):
        raise ValueError
    if "upload" in message:
        upload = message["upload"]
        if not isinstance(upload, str) or not 1 <= len(upload) <= 2048 or not upload.isprintable():
            raise ValueError
    if action in ("get", "part"):
        ttl = message["ttl"]
        if type(ttl) is not int or not 0 < ttl <= (DOWNLOAD_URL_TTL if action == "get" else UPLOAD_URL_TTL):
            raise ValueError
        if action == "get":
            return {"url": store.presign("GET", key, ttl)}
        number = message["number"]
        if type(number) is not int or not 1 <= number <= 10000:
            raise ValueError
        return {"url": store.presign("PUT", key, ttl, {"partNumber": number, "uploadId": upload})}
    if action == "uploads":
        return {"uploads": list(_unrecorded_uploads(store, key))}
    if action == "head":
        return {"metadata": head_metadata(store, key)}
    if action == "begin":
        mime = message["mime"]
        if not isinstance(mime, str) or not 0 < len(mime) <= 255 or not mime.isprintable():
            raise ValueError
        return {"upload": store.start_multipart(key, mime)}
    if action == "finish":
        parts = message["parts"]
        if (not isinstance(parts, list) or not 1 <= len(parts) <= 10000
                or any(type(n) is not int or n != i or not re.fullmatch(r'"[0-9a-f]{32}"', tag)
                       for i, (n, tag) in enumerate(parts, 1))):
            raise ValueError
        return {"etag": completion_etag(store.complete_multipart(key, upload, parts))}
    if action == "abort":
        store.abort_multipart(key, upload)
    else:
        store.delete(key)
    return {}


def _unrecorded_uploads(s3, key):
    """Recover an initiation whose HTTP response or database write was lost."""
    if isinstance(s3, HostedStore):
        yield from s3.call("uploads", key)["uploads"]
        return
    response = s3.request("GET", "", {"uploads": "", "prefix": key})
    if response.status_code != 200:
        raise StorageError("STORAGE_REJECTED")
    try:
        listing = ET.fromstring(response.content)
    except ET.ParseError:
        raise StorageError("STORAGE_REJECTED") from None
    for entry in listing.findall("{*}Upload"):
        uid = entry.findtext("{*}UploadId")
        if uid and entry.findtext("{*}Key") == key:
            yield uid


def _purge(db, row):
    verify_key(row["key"], row["site"])
    if db.one("""SELECT 1 FROM cloud_objects WHERE site=? AND key=? AND id<>?
                 AND status IN ('uploading','ready')""", row["site"], row["key"], row["id"]):
        db.run("DELETE FROM cloud_objects WHERE id=? AND site=? AND status='deleting'", row["id"], row["site"])
        return
    _, s3 = storage()
    try:
        if row["upload_id"]:
            s3.abort_multipart(row["key"], row["upload_id"])
        elif not row["ready_at"]:
            for uid in _unrecorded_uploads(s3, row["key"]):
                s3.abort_multipart(row["key"], uid)
        s3.delete(row["key"])
    except StorageError as e:
        raise CloudError(e.code, str(e), 503) from None
    db.run("DELETE FROM cloud_objects WHERE id=? AND site=? AND status='deleting'", row["id"], row["site"])


def reap_stale(db, site: Optional[str] = None, now_fn=_now) -> int:
    """Release reservations even during an outage. Retry the S3 operation until it succeeds."""
    s = _site(db, site)
    cutoff = now_fn(-STALE_UPLOAD_S)
    if not db.one("""SELECT 1 FROM cloud_objects WHERE site=? AND
                     (status='deleting' OR (status='uploading' AND created_at<=?)) LIMIT 1""", s, cutoff):
        return 0
    with db.conn.transaction():
        changed = db.run("""UPDATE cloud_objects SET status='deleting', deleted_at=?
                            WHERE site=? AND status='uploading' AND created_at<=?""", now_fn(), s, cutoff)
        if changed.rowcount:
            recalc(db, s, now_fn)
    for row in db.all("SELECT * FROM cloud_objects WHERE site=? AND status='deleting' ORDER BY deleted_at LIMIT 200", s):
        try:
            _purge(db, row)
        except CloudError:
            db.run("UPDATE cloud_objects SET deleted_at=? WHERE site=? AND id=?", now_fn(), s, row["id"])
    return changed.rowcount


# Bound the number of locks. Only requests for the same object need to serialize remote operations.
_transfers = [threading.Lock() for _ in range(127)]


def _transfer(oid):
    return _transfers[hash(oid) % len(_transfers)]


def _init_upload(db, row, now_fn, retry):
    verify_key(row["key"], row["site"])
    if row["status"] == "ready" or row["upload_id"]:
        return row
    with _transfer(row["id"]):
        row = _get_row(db, row["id"], row["site"])
        if row["status"] != "uploading" or row["upload_id"]:
            return row
        verify_key(row["key"], row["site"])
        _, s3 = storage()
        # Use UploadPart even for one small part. A replayed URL cannot overwrite a sealed object.
        try:
            uid = next(_unrecorded_uploads(s3, row["key"]), None) if retry else None
            uid = uid or s3.start_multipart(row["key"], row["mime"])
            changed = db.run("""UPDATE cloud_objects SET upload_id=? WHERE id=? AND status='uploading'
                                AND upload_id IS NULL AND created_at>?""", uid, row["id"], now_fn(-STALE_UPLOAD_S))
            if not changed.rowcount:
                s3.abort_multipart(row["key"], uid)
        except StorageError as e:
            raise CloudError(e.code, str(e), 503) from None
        return _get_row(db, row["id"], row["site"])


def register(db, site: Optional[str] = None, *, project: str, task: Optional[str], category: str, path: str,
             size: int, sha256: str, source_machine: Optional[str], mime: Optional[str] = None,
             members: Optional[list] = None, now_fn=_now) -> dict:
    """Reserve space for a new upload (or return the existing upload / ready object with the same identity)."""
    s = _site(db, site)
    _check_name(project, "project", PROJECT_RE)
    if task is not None and (not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", task)):
        raise CloudError("BAD_REQUEST", "invalid task", 400)
    if category not in CATEGORIES:
        raise CloudError("BAD_REQUEST", "invalid category", 400)
    path = _clean_path(path)
    if type(size) is not int or size < 0:
        raise CloudError("BAD_REQUEST", "invalid size", 400)
    sha = (sha256 or "").lower()
    if not SHA_RE.fullmatch(sha):
        raise CloudError("BAD_REQUEST", "invalid sha256", 400)
    if _parts_for(size) > MAX_PARTS:
        raise CloudError("BAD_REQUEST", "file too large", 413)
    mime = (mime or "").strip()[:100] or "application/octet-stream"
    if not re.match(r"^[\w.+-]+/[\w.+-]+$", mime):
        mime = "application/octet-stream"
    if members:
        if len(members) > 1000:
            raise CloudError("BAD_MEMBERS", status=400)
        names = set()
        for member in members:
            name = _clean_path(member.get("path"))
            if (name in names or set(member) != {"path", "sha256", "size", "category"}
                    or member["category"] != category or type(member["size"]) is not int
                    or not 0 <= member["size"] < (64 << 20) or not isinstance(member["sha256"], str)
                    or not SHA_RE.fullmatch(member["sha256"])):
                raise CloudError("BAD_MEMBERS", status=400)
            names.add(name)
    members_json = json.dumps(members, ensure_ascii=False) if members else None

    with db.conn.transaction():
        if (task and s == site_id() and db.one("SELECT 1 FROM sqlite_master WHERE name='task_deletions'")
                and db.one("SELECT 1 FROM task_deletions WHERE task_id=?", task)):
            raise CloudError("TASK_DELETED", status=410)
        if (task and s == site_id() and category == "session"
                and db.one("SELECT 1 FROM sqlite_master WHERE name='detached_transcripts'")
                and db.one("SELECT 1 FROM detached_transcripts WHERE task_id=?", task)):
            raise CloudError("CLOUD_STALE_SNAPSHOT", status=410)
        space = _state_guard(db, s, write=True)
        args = (s, project, task, category, path, size, sha)
        ident = """site=? AND project=? AND COALESCE(task,'')=COALESCE(?,'') AND category=?
                   AND path=? AND size=? AND sha256=?"""
        db.run(f"""UPDATE cloud_objects SET status='deleting',deleted_at=? WHERE {ident}
                   AND status='uploading' AND created_at<=?""", now_fn(), *args, now_fn(-STALE_UPLOAD_S))
        existing = db.one(f"SELECT * FROM cloud_objects WHERE {ident} AND status IN ('uploading','ready')", *args)
        if existing:
            row = dict(existing)
            if row["status"] == "uploading" and row["source_machine"] != source_machine:
                raise CloudError("CLOUD_UPLOAD_BUSY")
        else:
            quota = int(space["quota_bytes"])
            used = int(space["used_bytes"])
            reserved = _reserved(db, s, now_fn)
            if used + reserved + size > quota:
                raise CloudError("CLOUD_SPACE_FULL", "cloud space is full")
            oid = "c_" + uuid.uuid4().hex[:16]
            db.run("""INSERT INTO cloud_objects(id, site, project, task, category, path, size, sha256, key, status,
                      source_machine, created_at, last_used_at, mime, members)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   oid, *args, new_key(s), "uploading", source_machine, now_fn(), now_fn(), mime, members_json)
            row = _get_row(db, oid, s)
    return _init_upload(db, row, now_fn, bool(existing))


def upload_plan(row: dict, site: Optional[str] = None, ttl: int = UPLOAD_URL_TTL) -> dict:
    verify_key(row["key"], site)
    if row["status"] != "uploading" or not row["upload_id"]:
        raise CloudError("CLOUD_NOT_UPLOADING")
    return {"multipart": True, "part_size": PART_SIZE, "parts": _parts_for(row["size"]), "expires_in": ttl}


def part_urls(db, oid: str, numbers: list, site: Optional[str] = None, ttl: int = UPLOAD_URL_TTL) -> dict:
    s = _site(db, site)
    row = _get_row(db, oid, s)
    _state_guard(db, s, write=True)
    if row["status"] != "uploading" or row["created_at"] <= _now(-STALE_UPLOAD_S):
        raise CloudError("CLOUD_NOT_UPLOADING", "object is not uploading", 409)
    if not row.get("upload_id"):
        raise CloudError("NOT_MULTIPART", "not a multipart upload", 409)
    total = _parts_for(row["size"])
    if (not isinstance(numbers, list) or not numbers or len(numbers) > 100
            or any(type(n) is not int or not 1 <= n <= total for n in numbers)):
        raise CloudError("BAD_PARTS", f"part numbers 1..{total}, at most 100", 400)
    verify_key(row["key"], s)
    _, s3 = storage()
    try:
        urls = {str(n): s3.presign("PUT", row["key"], ttl, {"partNumber": n, "uploadId": row["upload_id"]})
                for n in sorted(set(numbers))}
    except StorageError as e:
        raise CloudError(e.code, str(e), 503) from None
    return {"urls": urls, "expires_in": ttl}


def multipart_etag(digests):
    raw = b"".join(bytes.fromhex(value) for value in digests)
    return hashlib.md5(raw, usedforsecurity=False).hexdigest() + "-" + str(len(digests))


def completion_etag(response):
    if isinstance(response, dict):
        return response["etag"]
    try:
        root = ET.fromstring(response.content)
        return (root.findtext("{*}ETag") or "").strip('"').lower()
    except ET.ParseError:
        return ""


def head_metadata(s3, key):
    # Never use head_size's GET fallback. Missing metadata cannot confirm a write.
    if isinstance(s3, HostedStore):
        found = s3.call("head", key)["metadata"]
        return tuple(found) if found is not None else None
    r = s3.request("HEAD", key, extra={"accept-encoding": "identity"})
    if r.status_code == 404:
        return None
    size = r.headers.get("content-length", "")
    if not size.isdigit() or r.headers.get("content-encoding"):
        raise CloudError("STORAGE_METADATA", "storage HEAD missing size", 502)
    return int(size), r.headers.get("etag", "").strip('"').lower()


def _manifest(parts, count):
    if not isinstance(parts, list) or len(parts) != count:
        raise CloudError("BAD_PARTS", status=400)
    digests = {}
    for part in parts:
        if not isinstance(part, dict):
            raise CloudError("BAD_PARTS", status=400)
        n, md5 = part.get("n"), part.get("md5")
        if (type(n) is not int or not 1 <= n <= count or n in digests
                or not isinstance(md5, str) or not re.fullmatch("[a-fA-F0-9]{32}", md5)):
            raise CloudError("BAD_PARTS", status=400)
        digests[n] = md5.lower()
    return [digests[n] for n in range(1, count + 1)]


def complete(db, oid: str, parts: Optional[list] = None, site: Optional[str] = None, now_fn=_now) -> dict:
    """Verify R2 multipart and HEAD metadata. SHA-256 stays end-to-end on the worker."""
    s = _site(db, site)
    with _transfer(oid):
        _state_guard(db, s, write=True)
        row = _get_row(db, oid, s)
        verify_key(row["key"], s)
        if row["status"] == "ready":
            return row
        if row["status"] != "uploading" or row["created_at"] <= now_fn(-STALE_UPLOAD_S):
            raise CloudError("CLOUD_NOT_UPLOADING")
        _, s3 = storage()
        hashes = _manifest(parts, _parts_for(row["size"]))
        expected = multipart_etag(hashes)
        try:
            # A previous Complete may have committed before the reply was lost.
            metadata = head_metadata(s3, row["key"])
            confirmed = None
            if metadata is None and row["upload_id"]:
                got = [(n, f'"{value}"') for n, value in enumerate(hashes, 1)]
                confirmed = completion_etag(s3.complete_multipart(row["key"], row["upload_id"], got))
                metadata = head_metadata(s3, row["key"])
        except StorageError as e:
            raise CloudError(e.code, str(e), 503) from None
        if metadata is None:
            raise CloudError("CLOUD_NOT_UPLOADED")
        size, etag = metadata
        if size != row["size"] or etag != expected or (confirmed is not None and confirmed != expected):
            if _queue_delete(db, row, now_fn):
                _purge(db, row)
            raise CloudError("CLOUD_SIZE_MISMATCH" if size != row["size"] else "CLOUD_CHECKSUM_MISMATCH")
        with db.conn.transaction():
            _state_guard(db, s, write=True)
            ts = now_fn()
            updated = db.run("""UPDATE cloud_objects SET status='ready', ready_at=?, last_used_at=?, upload_id=NULL
                                WHERE id=? AND site=? AND status='uploading' AND created_at>?""",
                             ts, ts, oid, s, now_fn(-STALE_UPLOAD_S))
            if not updated.rowcount:
                raise CloudError("CLOUD_NOT_UPLOADING")
            recalc(db, s, now_fn)
            return _get_row(db, oid, s)


def delete_object(db, oid: str, site: Optional[str] = None, now_fn=_now) -> bool:
    s = _site(db, site)
    with _transfer(oid):
        with db.conn.transaction():
            if ensure_space(db, s)["state"] == "readonly":
                raise CloudError("CLOUD_SPACE_READONLY")
            row = _get_row(db, oid, s)
            verify_key(row["key"], s)
            db.run("UPDATE cloud_objects SET status='deleting', deleted_at=? WHERE id=?", now_fn(), oid)
            recalc(db, s, now_fn)
        _purge(db, row)
    return True


def download_url(row: dict, site: Optional[str] = None, ttl: int = DOWNLOAD_URL_TTL) -> str:
    s = site or site_id()
    verify_key(row["key"], s)
    _, s3 = storage()
    try:
        return s3.presign("GET", row["key"], ttl)
    except StorageError as e:
        raise CloudError(e.code, str(e), 503) from None


def touch(db, ids: list, now_fn=_now) -> None:
    if not ids:
        return
    db.run("UPDATE cloud_objects SET last_used_at=? WHERE id IN (SELECT value FROM json_each(?))",
           now_fn(), json.dumps(ids))


# ---- member listing

def list_files(db, site: Optional[str] = None, *, project: Optional[str] = None, task: Optional[str] = None,
               status: Optional[str] = None, projects: Optional[list] = None, limit: int = 50, offset: int = 0,
               now_fn=_now) -> dict:
    """Paginated object list, optionally by project and task. projects: member scope (None = unrestricted)."""
    s = _site(db, site)
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where, args = ["site=?"], [s]
    if s == site_id() and db.one("SELECT 1 FROM sqlite_master WHERE name='task_deletions'"):
        where.append("NOT EXISTS (SELECT 1 FROM task_deletions WHERE task_id=cloud_objects.task)")
    if projects is not None:
        allowed = [p for p in projects if (project is None or p == project)]
        if not allowed:
            return {"files": [], "total": 0, "limit": limit, "offset": offset, "next_offset": None}
        where.append("project IN (" + ",".join("?" for _ in allowed) + ")")
        args.extend(allowed)
    elif project is not None:
        where.append("project=?")
        args.append(project)
    if task is not None:
        where.append("task=?")
        args.append(task)
    if status is not None:
        if status not in ("uploading", "ready", "deleting"):
            raise CloudError("BAD_REQUEST", "invalid status", 400)
        where.append("status=?")
        args.append(status)
    clause = " AND ".join(where)
    total = int(db.one(f"SELECT COUNT(*) AS n FROM cloud_objects WHERE {clause}", *args)["n"])
    rows = db.all(f"""SELECT * FROM cloud_objects WHERE {clause}
                      ORDER BY created_at DESC, id LIMIT ? OFFSET ?""", *args, limit, offset)
    nxt = offset + len(rows) if offset + len(rows) < total else None
    files = []
    for row in rows:
        view = _object_view(row)
        if row["category"] == "session":
            # Native session ids are private to the scheduler and the assigned worker.
            view.update(path="session/" + row["id"], members=None)
        files.append(view)
    return {"files": files, "total": total, "limit": limit, "offset": offset, "next_offset": nxt}


def for_page(db, listing, titles=False):
    """The names 存储 › 云端文件 reads, beside the stored ones. An order's title is for admins."""
    ids = sorted({f["task"] for f in listing["files"]}) if titles else []
    known = {r["id"]: r["title"] for r in db.all(
        f"SELECT id,title FROM tasks WHERE id IN ({','.join('?' * len(ids))})", *ids)} if ids else {}
    for f in listing["files"]:
        inside = f.get("members") or [f]     # small files travel as one package
        f.update(task_id=f["task"], bytes=f["size"], kind=f["category"], name=known.get(f["task"]) or f["task"],
                 count=len(inside), file=inside[0]["path"].rsplit("/", 1)[-1])
    return listing


# ---- worker-facing: fetch manifest for continuation / retry / another machine

class _SnapshotPending(CloudError):
    """Keep the old refusal code. Only known unpublished remote snapshots can be waited for."""

    def __init__(self, remote=()):
        super().__init__("CLOUD_SNAPSHOT_PENDING")
        self.remote = remote


def _owned(db, worker_id: str, tid: str, *, finished=False) -> dict:
    t = db.one("SELECT * FROM tasks WHERE id=? AND kind='run'", tid)
    if not t or (t["worker_id"] != worker_id and not (
            finished and tid in task_status.leased_tasks(db, worker_id, [tid]))):
        raise CloudError("NOT_YOUR_TASK", status=403)
    if finished and t["status"] not in task_status.TERMINAL:
        raise CloudError("CLOUD_TASK_NOT_FINISHED")
    return dict(t)


def _source(db, oid, worker_id):
    row = _get_row(db, oid, site_id())
    if row["source_machine"] != worker_id:
        raise CloudError("NOT_YOUR_TASK", status=403)
    _owned(db, worker_id, row["task"], finished=True)


def expect_snapshot(db, task, worker_id, now_fn=_now):
    """Inside result acceptance. A partial set of ready objects is never a restore point."""
    if task["status"] not in task_status.TERMINAL or task["worker_id"] != worker_id:
        return
    if feature_state(db)[FEATURE] == "off":
        return
    db.run("""INSERT INTO cloud_snapshots VALUES(?,?,?,?,?,NULL,?)
              ON CONFLICT(site,project,task) DO UPDATE SET generation=excluded.generation,
              source_machine=excluded.source_machine,objects=NULL,updated_at=excluded.updated_at
              WHERE cloud_snapshots.generation!=excluded.generation""",
           site_id(), task["project"] or "default", task["id"], worker_id, task["leased_at"] or "", now_fn())


def _git_receipt(db, task, snapshot):
    """Require the accepted result and this lease's independent start and final push events."""
    from server import code_delivery, continuation
    if (not task or not snapshot or task["kind"] != "run" or task["status"] != "succeeded" or task["error_code"]
            or task["id"] != snapshot["task"] or (task["project"] or "default") != snapshot["project"]
            or task["worker_id"] != snapshot["source_machine"] or task["leased_at"] != snapshot["generation"]
            or not task["repo"] or not task["push"]
            or not task["leased_at"] or not task["finished_at"] or task["lease_expires_at"]):
        return None
    tid, worker = task["id"], task["worker_id"]
    result = continuation.result(task)
    if (not result.get("push") or db.one("SELECT 1 FROM attachments WHERE task_id=?", tid)
            or db.one("SELECT 1 FROM task_resume WHERE task_id=?", tid)
            or db.one("SELECT 1 FROM delivery_runs WHERE tid=?", tid)
            or db.one("""SELECT 1 FROM cloud_objects WHERE site=? AND project=? AND task=? AND category!=?
                         LIMIT 1""", snapshot["site"], snapshot["project"], tid, cloud_git.CATEGORY)):
        return None
    rows = db.all("""SELECT kind,payload FROM events WHERE task_id=? AND ts BETWEEN ? AND ?
                     AND id >= (SELECT max(id) FROM events WHERE task_id=? AND kind='leased')
                     AND kind IN ('leased','started','push','attachment','requeued','lease_returned')
                     ORDER BY id""", tid, task["leased_at"], task["finished_at"], tid)
    if [r["kind"] for r in rows] != ["leased", "started", "push"]:
        return None
    lease, start, sent = (continuation.result({"result": r["payload"]}) for r in rows)
    repo = start.get("repo")
    if (lease.get("worker_id") != worker or lease.get("attempt") != task["attempt"]
            or lease.get("leased_at", task["leased_at"]) != task["leased_at"]
            or start.get("worker_id") != worker or start.get("resumed") is not False
            or not isinstance(repo, dict) or repo.get("dir") != "repo" or not isinstance(repo.get("checkout"), dict)
            or repo.get("commit") != result.get("base_commit") or sent != result["push"]
            or not code_delivery.allowed(task, sent.get("branch"))
            or (task["push"] == "1" and (result.get("branch") != sent["branch"]
                or not code_delivery.follows(task, sent["branch"], start.get("branch"))))):
        return None
    return cloud_git.receipt(dict(task, project=task["project"] or "default"), result, repo["checkout"].get("source"))


def _check_git(db, task, snapshot, rows):
    proof = _git_receipt(db, task, snapshot)
    if (not proof or len(rows) != 1 or rows[0]["source_machine"] != snapshot["source_machine"]
            or not cloud_git.matches(rows[0], proof)):
        raise CloudError("CLOUD_GIT_UNVERIFIED")
    return proof


def publish(db, tid, worker_id, ids, generation, *, check=False, now_fn=_now):
    """Atomically publish a complete set. Recheck that exact set before local eviction."""
    site = site_id()
    with db.conn.transaction():
        _state_guard(db, site, write=True)
        storage()  # After a mirror restart retain local copies until key delivery resumes.
        task = _owned(db, worker_id, tid, finished=True)
        project = task["project"] or "default"
        stamp = task["leased_at"] or ""
        if generation and stamp != generation:
            raise CloudError("CLOUD_STALE_TASK")
        if task["worker_id"] != worker_id:
            raise CloudError("NOT_YOUR_TASK", status=403)
        encoded = json.dumps(sorted(set(ids)))
        row = db.one("SELECT * FROM cloud_snapshots WHERE site=? AND project=? AND task=?", site, project, tid)
        if check and task["session_key"] and db.one(
                """SELECT 1 FROM tasks WHERE session_key=? AND COALESCE(project,'default')=?
                   AND status IN ('queued','leased','running') LIMIT 1""", task["session_key"], project):
            raise CloudError("CLOUD_SESSION_BUSY")
        if not ids and (check or task["repo"]):
            raise CloudError("CLOUD_SNAPSHOT_EMPTY")
        if check and (not row or row["objects"] != encoded or row["generation"] != stamp):
            raise CloudError("CLOUD_STALE_SNAPSHOT")
        counts = db.one("""SELECT COUNT(*) n, SUM(category=?) git FROM cloud_objects WHERE site=? AND project=?
                           AND task=? AND status='ready' AND id IN (SELECT value FROM json_each(?))""",
                        cloud_git.CATEGORY, site, project, tid, encoded)
        if counts["n"] != len(ids):
            raise CloudError("CLOUD_INCOMPLETE")
        if counts["git"]:
            if len(ids) != 1 or not generation or not row or row["objects"] not in (None, encoded):
                raise CloudError("CLOUD_STALE_SNAPSHOT")
            _check_git(db, task, row, [_get_row(db, ids[0], site)])
        if not check:
            db.run("INSERT OR REPLACE INTO cloud_snapshots VALUES(?,?,?,?,?,?,?)",
                   site, project, tid, worker_id, stamp, encoded, now_fn())
        return {"ready": True, "generation": stamp}


def _lineage(db, task, project, *, optional=False):
    from server import continuation
    # The caller supplies only its assigned task. Derive every predecessor from the scheduler.
    turns = {}
    t = task
    while t:
        if t["id"] in turns or len(turns) >= 64 or t["kind"] != "run":
            raise CloudError("CLOUD_SNAPSHOT_MISSING")
        if (t["project"] or "default") != project:
            raise CloudError("CLOUD_PROJECT_MISMATCH")
        # Keep identity and repository checks before skipping a failed turn or issuing any URL.
        if t["id"] != task["id"] and not task.get("psession") and "client_key_id" in task:
            if (continuation.identity(t) != continuation.identity(task)
                    or t.get("submitter_member_id") != task.get("submitter_member_id")
                    or (not continuation.identity(task) and continuation.admin_run_by_db(db, t)
                        != continuation.admin_run_by_db(db, task))):
                raise CloudError("CLOUD_PROJECT_MISMATCH", status=403)
            if (t.get("repo") or "") != (task.get("repo") or ""):
                raise CloudError("CLOUD_GIT_REPOSITORY")
            if optional and (t["session_key"] != task["session_key"] or t["status"] not in task_status.TERMINAL):
                raise CloudError("CLOUD_SNAPSHOT_MISSING")
        turns[t["id"]] = dict(t)
        if (optional and t["id"] != task["id"] and continuation.clean_turn(db, t["id"])
                and not continuation.before_launch(db, t)):
            turns[t["id"]]["continued_from"] = None
            break
        if t["continued_from"]:
            t = db.one("SELECT * FROM tasks WHERE id=?", t["continued_from"])
            if not t:
                raise CloudError("CLOUD_SNAPSHOT_MISSING")
        elif t["session_key"]:
            t = db.one("""SELECT * FROM tasks WHERE session_key=? AND COALESCE(project,'default')=?
                          AND finished_at IS NOT NULL AND finished_at<=? AND id!=?
                          ORDER BY finished_at DESC LIMIT 1""", t["session_key"], project, t["created_at"], t["id"])
        else:
            break
    return turns


def _explicit_ref(turn):
    # Only a recorded choice on a continuation edge can replace an inherited start.
    # So does the project's base when the line was on an inbox branch (server/inbox_base.py).
    if (turn["continued_from"] and (turn["base_ref_from"] == "explicit" or turn.get("base_replaced"))
            and (turn["base_ref"] or "").strip()
            and not turn["start_from"] and not turn["start_commit"]):
        from server import app, continuation
        checkpoint = continuation.checkpoint(app._json_list(turn["stops"]))
        return checkpoint["commit_sha"] if checkpoint and checkpoint["published"] else turn["base_ref"]


def _check_historical_start(db, turn, ref):
    """Check the lease that actually ran, without re-resolving a branch that may have moved."""
    from server import code_delivery, continuation
    tid = turn["id"]
    events = db.all("""SELECT kind,payload FROM events WHERE task_id=? AND kind IN ('leased','started')
                       AND id >= (SELECT max(id) FROM events WHERE task_id=? AND kind='leased')
                       ORDER BY id""", tid, tid)
    if [e["kind"] for e in events] != ["leased", "started"]:
        raise CloudError("CLOUD_GIT_UNVERIFIED")
    lease, start = (continuation.result({"result": e["payload"]}) for e in events)
    repo = start.get("repo")
    if (lease.get("start") or lease.get("worker_id") != turn["worker_id"] or lease.get("attempt") != turn["attempt"]
            or lease.get("leased_at", turn["leased_at"]) != turn["leased_at"]
            or start.get("worker_id") != turn["worker_id"] or not isinstance(repo, dict)
            or repo.get("base_ref", ref) != ref
            or (code_delivery.fixed_base(ref) and repo.get("commit") != ref.lower())):
        raise CloudError("CLOUD_GIT_UNVERIFIED")


def _git_starts(db, task, turns, objects):
    """Attest historical choices separately from the sealed receipts and the current lease."""
    present = {o.get("pending_local", o.get("task")) for o in objects}
    starts = {}
    seen = set()
    turn = task
    while parent := turn["continued_from"]:
        tid = turn["id"]
        seen.add(tid)
        if parent in seen or parent not in turns or parent not in present:
            raise CloudError("CLOUD_SNAPSHOT_MISSING")
        if tid != task["id"] and (ref := _explicit_ref(turn)):
            if (turn["kind"] != "run" or turn["repo"] != task["repo"] or not turn["leased_at"]
                    or turns[parent]["repo"] != task["repo"]):
                raise CloudError("CLOUD_GIT_UNVERIFIED")
            _check_historical_start(db, turn, ref)
            starts[tid] = dict(parent=parent, generation=turn["leased_at"], ref=ref)
        turn = turns[parent]
    return starts


def fetch_manifest(db, site: Optional[str] = None, *, task_id: str, worker_id: str,
                   ttl: int = DOWNLOAD_URL_TTL, now_fn=_now, local=False, complete_only=False,
                   restore_v1=None, enrollment=None) -> dict:
    site = _site(db, site)
    space = _state_guard(db, site, read=True)
    task = _owned(db, worker_id, task_id)
    project = task["project"] or "default"
    out, touched, remote = [], [], []
    # Legacy callers receive no new object shapes. Never sign a partial
    # ancestor listing as a complete restore when a turn has no snapshot.
    strict = complete_only and local and restore_v1 is not None
    from server import continuation
    mode = continuation.restore_mode(db, task_id)
    if mode == "clean":
        # Old workers interpret this as "nothing to restore" for a lease without continued_from.
        raise CloudError("CLOUD_SPACE_OFF")
    optional = mode == "restore"
    if optional:
        from server import app
        if (not strict or task["status"] not in app.ACTIVE or (task["lease_expires_at"] or "") <= now_fn()
                or any(restore_v1.get(k) != task[k] for k in ("attempt", "leased_at"))
                or not continuation.optional_restore(app, task)):
            raise CloudError("NOT_YOUR_TASK", status=403)
    turns = _lineage(db, task, project, optional=optional)
    if optional:
        # Rewire only this in-memory manifest. Never change the durable conversation or the parent
        # to which an explicit delivery, attachment grant or completion receipt was issued.
        newer = turns[task_id]
        for tid, turn in list(turns.items())[1:]:
            if continuation.before_launch(db, turn):
                newer["continued_from"] = turn["continued_from"]
                del turns[tid]
            else:
                newer = turn
        task = turns[task_id]
    elif strict:
        for tid, turn in turns.items():
            if tid != task_id and cloud_legacy.unstarted(db, turn):
                raise CloudError("CLOUD_TURN_UNSTARTED")
    gaps = []
    for tid, source in reversed(turns.items()):
        generation = source["leased_at"] or ""
        snapshot = db.one("SELECT * FROM cloud_snapshots WHERE site=? AND project=? AND task=?", site, project, tid)
        if (site == site_id() and (not snapshot or snapshot["objects"] is None)
                and db.one("SELECT 1 FROM sqlite_master WHERE name='detached_transcripts'")
                and db.one("SELECT 1 FROM detached_transcripts WHERE task_id=?", tid)):
            # Neither pending_local nor a legacy grant can filter an unpublished transcript.
            raise CloudError("CLOUD_SNAPSHOT_MISSING")
        expected = None
        if snapshot:
            if (snapshot["generation"] != generation or not source["worker_id"]
                    or snapshot["source_machine"] != source["worker_id"]):
                raise CloudError("CLOUD_STALE_TASK")
            if snapshot["objects"] is None:
                if local and snapshot["source_machine"] == worker_id:
                    pending = {"pending_local": tid, "generation": snapshot["generation"]}
                    if complete_only and source["repo"] == task["repo"]:
                        if proof := _git_receipt(db, source, snapshot):
                            pending["git"] = proof
                    out.append(pending)
                    continue
                if (complete_only and tid != task_id and generation and space["state"] == "active"
                        and snapshot["source_machine"] and snapshot["source_machine"] != worker_id):
                    # Check the rest of the chain too. A bad later generation or a missing
                    # published object must not be hidden behind an earlier pending upload.
                    remote.append(tid)
                    continue
                raise _SnapshotPending()
            try:
                ids = json.loads(snapshot["objects"])
                if not isinstance(ids, list) or len(ids) != len(set(ids)):
                    raise ValueError()
            except (TypeError, ValueError):
                raise CloudError("CLOUD_SNAPSHOT_MISSING") from None
            expected = set(ids)
            if complete_only and not expected:
                raise CloudError("CLOUD_SNAPSHOT_EMPTY")
        rows = db.all("""SELECT * FROM cloud_objects WHERE site=? AND project=? AND task=?
                         ORDER BY created_at,id""", site, project, tid)
        if strict and expected is None and any(r["status"] not in ("ready", "uploading") for r in rows):
            raise CloudError("CLOUD_SNAPSHOT_MISSING")
        if expected is not None:
            rows = [r for r in rows if r["id"] in expected]
            if len(rows) != len(expected) or any(r["source_machine"] != snapshot["source_machine"] for r in rows):
                raise CloudError("CLOUD_SNAPSHOT_MISSING")
        elif rows and (complete_only or tid != task_id or any(r["source_machine"] != worker_id for r in rows)):
            # Preserve a legacy worker's own listing. Loose objects are not a restore point.
            raise _SnapshotPending()
        if strict:
            for row in rows:
                if row["status"] not in ("ready", "uploading"):
                    raise CloudError("CLOUD_SNAPSHOT_MISSING")
                if row["members"] is not None:
                    members = _object_view(row)["members"]
                    if not isinstance(members, list) or not members:
                        raise CloudError("CLOUD_SNAPSHOT_MISSING")
        if any(r["status"] != "ready" for r in rows):
            raise _SnapshotPending()
        if complete_only and tid != task_id and not rows:
            gaps.append((source, snapshot is not None))
        if any(r["category"] == cloud_git.CATEGORY for r in rows):
            if source["repo"] != task["repo"]:
                raise CloudError("CLOUD_GIT_REPOSITORY")
            proof = _check_git(db, source, snapshot, rows)
            out.append(dict(rows[0], git=proof))
        else:
            out.extend(map(dict, rows))
    git_chain = complete_only and any("git" in row for row in out)
    if gaps and strict:
        prior, empty = gaps[-1]
        if empty:
            raise CloudError("CLOUD_SNAPSHOT_EMPTY")
        # A local grant can replace only the direct parent's absent row. An
        # older hole in a Git chain invalidates the historical start itself.
        if git_chain and any(t["id"] != task["continued_from"] for t, _ in gaps):
            raise CloudError("CLOUD_SNAPSHOT_MISSING")
        proof = cloud_legacy.proof(getattr(_control, "app", None), db, task, prior, turns,
                                   restore_v1, enrollment) if len(gaps) == 1 and site == site_id() else None
        if not proof:
            raise CloudError("CLOUD_SNAPSHOT_ABSENT")
        out.append({"pending_local": prior["id"], "generation": prior["leased_at"], "legacy": proof})
    elif gaps and (out or remote):
        raise CloudError("CLOUD_SNAPSHOT_MISSING")
    if remote:
        for row in out:
            if "pending_local" not in row:
                verify_key(row["key"], site)
        raise _SnapshotPending(remote)
    starts = _git_starts(db, task, turns, out) if git_chain else {}
    if (strict and not gaps and site == site_id() and task["continued_from"]
            and restore_v1.get("pending_session") is True):
        for row in out:
            if row.get("pending_local") == task["continued_from"]:
                proof = cloud_legacy.proof(getattr(_control, "app", None), db, task, turns[task["continued_from"]],
                                           turns, restore_v1, enrollment, pending_site=site)
                if proof:
                    row["pending_proof"] = proof
    # Don't sign or touch earlier objects on every poll of an unfinished chain.
    for i, row in enumerate(out):
        if "pending_local" in row:
            continue
        url = download_url(row, site, ttl)
        touched.append(row["id"])
        out[i] = _object_view(row) | {"url": url, "url_expires_at": now_fn(ttl), "expires_in": ttl}
        if "git" in row:
            out[i].update(git=row["git"], generation=row["git"]["generation"])
        elif row["task"] in starts:
            out[i]["generation"] = turns[row["task"]]["leased_at"]
    if complete_only and (ref := _explicit_ref(task)):
        for row in out:
            if "git" in row:
                row["explicit_base"] = dict(task=task_id, parent=task["continued_from"], ref=ref)
    touch(db, touched, now_fn)
    manifest = {"state": space["state"], "objects": out, "expires_in": ttl}
    if starts:
        manifest["git_starts"] = starts
    return manifest


# ---- FastAPI routes (installed by server.app)

def control(db):
    """This process's control of the capacity. The start-up attaches it; a request that comes sooner is told so."""
    if not hasattr(db, "cloud"):
        from fastapi import HTTPException
        raise HTTPException(503, {"error_code": "STARTING", "error_msg": "服务正在启动，请稍后再试"})
    return db.cloud


def install(s) -> object:
    from fastapi import APIRouter, Depends, HTTPException, Query, Request
    from pydantic import BaseModel
    from server.cloud_control import Application

    db = lambda: s.db
    now_fn = s.now

    def fail(e: CloudError):
        return HTTPException(e.status, {"error_code": e.code, "error_msg": e.msg})

    class WorkerIn(BaseModel):
        worker_id: str

    class ObjectIn(WorkerIn):
        project: str
        task: Optional[str] = None
        category: str = "other"
        path: str
        size: int
        sha256: str
        mime: Optional[str] = None
        members: Optional[list[dict]] = None

    class PartsIn(WorkerIn):
        numbers: list[int]
        expires_in: int = UPLOAD_URL_TTL

    class CompleteIn(WorkerIn):
        parts: Optional[list[dict]] = None

    class FetchIn(WorkerIn):
        task_id: str
        local: bool = False
        complete_only: bool = False  # opt in to strict snapshots and explicit pending_remote refusals
        restore_v1: Optional[dict] = None  # current lease only, never a caller-selected parent

    class PublishIn(FetchIn):
        ids: list[str]
        generation: Optional[str] = None
        check: bool = False

    r = APIRouter()

    @r.get("/v1/cloud-space")
    def cloud_space_view(user: dict = Depends(s.api_auth)):
        return control(db()).view(s._admin_role(user))

    @r.post("/v1/cloud-space/request")
    def cloud_space_request(body: Application, user: dict = Depends(s.admin_auth)):
        return control(db()).request(s.pool_actor(user), body.tb, body.note)

    @r.get("/v1/cloud-space/purchases", dependencies=[Depends(s.admin_auth)])
    def cloud_space_purchases(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        try:
            return purchase_history(db(), limit, offset)
        except CloudError as e:
            raise fail(e) from None

    @r.get("/v1/cloud-space/files", dependencies=[Depends(s.api_auth)])
    def cloud_space_files(project: Optional[str] = None, task: Optional[str] = None, status: Optional[str] = None,
                          limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                          user: dict = Depends(s.api_auth)):
        allowed = s.allowed_projects(user)
        try:
            with site_reset.display(db()):
                return for_page(db(), list_files(db(), project=project, task=task, status=status, projects=allowed,
                                                 limit=limit, offset=offset, now_fn=now_fn), titles=s._admin_role(user))
        except CloudError as e:
            raise fail(e) from None

    @r.delete("/v1/cloud-space/files/{oid}", dependencies=[Depends(s.admin_auth)])
    def cloud_space_delete(oid: str):
        try:
            delete_object(db(), oid, now_fn=now_fn)
            return {"ok": True}
        except CloudError as e:
            raise fail(e) from None

    @r.post("/w/cloud-space/status", dependencies=[Depends(s.worker_auth)])
    def cloud_worker_status(body: WorkerIn):
        s.require_worker(body.worker_id)
        try:
            return _capacity(db(), get_space(db()), now_fn)
        except CloudError as e:
            raise fail(e) from None

    @r.post("/w/cloud-space/objects", dependencies=[Depends(s.worker_auth)], status_code=201)
    def cloud_worker_register(body: ObjectIn):
        s.require_worker(body.worker_id)
        try:
            _state_guard(db(), site_id(), write=True)
            storage()  # do not reserve any space before first successful credential sync
            t = _owned(db(), body.worker_id, body.task, finished=True)
            if s.task_project(t) != body.project:
                raise CloudError("CLOUD_PROJECT_MISMATCH", status=403)
            if body.category == cloud_git.CATEGORY:
                snapshot = db().one("SELECT * FROM cloud_snapshots WHERE site=? AND project=? AND task=?",
                                    site_id(), body.project, body.task)
                _check_git(db(), t, snapshot, [dict(category=body.category, path=body.path, size=body.size,
                                                     sha256=body.sha256, members=body.members,
                                                     source_machine=body.worker_id)])
            row = register(db(), project=body.project, task=body.task, category=body.category, path=body.path,
                           size=body.size, sha256=body.sha256, source_machine=body.worker_id, mime=body.mime,
                           members=body.members, now_fn=now_fn)
            view = _object_view(row)
            if row["status"] == "ready":
                view["ready"] = True
            else:
                view["upload"] = upload_plan(row, ttl=UPLOAD_URL_TTL)
            return view
        except CloudError as e:
            raise fail(e) from None

    @r.post("/w/cloud-space/objects/{oid}/parts", dependencies=[Depends(s.worker_auth)])
    def cloud_worker_parts(oid: str, body: PartsIn):
        s.require_worker(body.worker_id)
        try:
            _source(db(), oid, body.worker_id)
            return part_urls(db(), oid, body.numbers, ttl=max(60, min(STALE_UPLOAD_S, body.expires_in)))
        except CloudError as e:
            raise fail(e) from None

    @r.post("/w/cloud-space/objects/{oid}/complete", dependencies=[Depends(s.worker_auth)])
    def cloud_worker_complete(oid: str, body: CompleteIn):
        s.require_worker(body.worker_id)
        try:
            _source(db(), oid, body.worker_id)
            row = complete(db(), oid, body.parts, now_fn=now_fn)
            return _object_view(row) | {"ready": True}
        except CloudError as e:
            raise fail(e) from None

    @r.post("/w/cloud-space/fetch", dependencies=[Depends(s.worker_auth)])
    def cloud_worker_fetch(body: FetchIn, request: Request):
        s.require_worker(body.worker_id)
        try:
            return fetch_manifest(db(), task_id=body.task_id, worker_id=body.worker_id, now_fn=now_fn,
                                  local=body.local, complete_only=body.complete_only, restore_v1=body.restore_v1,
                                  enrollment=getattr(request.state, "enrollment", None))
        except CloudError as e:
            error = fail(e)
            if body.complete_only and isinstance(e, _SnapshotPending):
                error.detail["pending_remote"] = e.remote
            raise error from None

    @r.post("/w/cloud-space/publish", dependencies=[Depends(s.worker_auth)])
    def cloud_worker_publish(body: PublishIn):
        s.require_worker(body.worker_id)
        try:
            return publish(db(), body.task_id, body.worker_id, body.ids, body.generation,
                           check=body.check, now_fn=now_fn)
        except CloudError as e:
            raise fail(e) from None

    @r.post("/w/cloud-space/accepted", dependencies=[Depends(s.worker_auth)])
    def cloud_worker_accepted(body: FetchIn):
        s.require_worker(body.worker_id)
        try:
            t = _owned(db(), body.worker_id, body.task_id, finished=True)
            return {"project": s.task_project(t), "generation": t["leased_at"], "accepted": True,
                    "finished_at": t["finished_at"]}
        except CloudError as e:
            raise fail(e) from None

    return r


# ---- CLI and standalone connection

class _Raw:
    def __init__(self, conn: sqlite3.Connection):
        self._c = conn

    @contextlib.contextmanager
    def transaction(self):
        self._c.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._c.commit()
        except BaseException:
            self._c.rollback()
            raise


class _Conn:
    def __init__(self, path: str):
        self._c = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._c.row_factory = sqlite3.Row
        self.conn = _Raw(self._c)
        self._c.executescript(SCHEMA)

    def one(self, sql, *args):
        row = self._c.execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql, *args):
        return self._c.execute(sql, args).fetchall()

    def run(self, sql, *args):
        return self._c.execute(sql, args)


def _db_path(value: Optional[str]) -> str:
    return value or config.get("AGENT_RUNTIME_DB")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.cloud_space")
    parser.add_argument("cmd", choices=("status",))
    parser.add_argument("--db", default=None)
    args = parser.parse_args(argv)
    config.load_env()
    path = Path(_db_path(args.db)).expanduser()
    if not path.is_file() or path.stat().st_uid != os.geteuid():
        print("ADMIN_ONLY", file=sys.stderr)
        return 2
    db = _Conn(str(path))
    cached = db.one("SELECT site FROM cloud_space ORDER BY updated_at DESC LIMIT 1")
    print(json.dumps(space_view(db, site=cached["site"] if cached else "main", admin=True),
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
