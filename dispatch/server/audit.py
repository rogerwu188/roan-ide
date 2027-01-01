"""Administrator-only audit reads and maintenance, independent of task retention."""
import asyncio
import csv
import io
import json
import logging
import socket
import sqlite3
import threading
import time
from contextlib import AsyncExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from common import audit_log as log
from server import audit_events, site_models

BASE = "/v1/admin/audit"
PRIVATE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
BATCH = 256
logger = logging.getLogger(__name__)


def filters(actor: str = "", action: str = "", object: str = "", start: str = "", end: str = ""):
    clauses, args = [], []
    for key, text in (("actor", actor), ("object", object), ("action", action)):
        if text := text.strip():
            if len(text) > 320:
                raise HTTPException(400, "INVALID_FILTER")
            if key == "action":
                clauses.append("action=?")
            else:
                clauses.append(f"instr(lower({key}),lower(?))>0")
            args.append(text)
    # Inclusive dates on the page. Timestamps are interpreted in UTC and end is exclusive.
    for bound, value in ((">=", start), ("<", end)):
        if value:
            try:
                date = datetime.fromisoformat(value.removesuffix("Z"))
                if not date.tzinfo:
                    date = date.replace(tzinfo=timezone.utc)
                if bound == "<" and len(value) == 10:
                    date += timedelta(days=1)
                stamp = date.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            except (ValueError, OverflowError):
                raise HTTPException(400, "INVALID_DATE") from None
            clauses.append("at" + bound + "?")
            args.append(stamp)
    return " AND ".join(clauses or ["1"]), args


def public(row):
    item = dict(row)
    for name in ("before", "after"):
        try:
            item[name] = json.loads(item[name])
        except (TypeError, ValueError):
            item[name] = None
    return item


def listing(db, query, cursor=None, limit=50):
    where, args = query
    if cursor is not None:
        where += " AND id<?"
        args = [*args, cursor]
    with db.conn.reading() as conn:
        # Substring filters cannot seek into a text index. Walk the compact covering
        # index in reverse id order, fetching full payloads only for the visible page.
        index = "INDEXED BY audit_search" if "instr(" in where else ""
        rows = conn.execute(f"""SELECT * FROM audit_log WHERE id IN (
            SELECT id FROM audit_log {index} WHERE {where} ORDER BY id DESC LIMIT ?)
            ORDER BY id DESC""", (*args, limit + 1)).fetchall()
        state = conn.execute("SELECT days,destination!='' enabled,failed,head-sent pending FROM audit_state").fetchone()
    return dict(items=[public(row) for row in rows[:limit]], settings=dict(state),
                next=rows[limit-1]["id"] if len(rows) > limit else None)


def csv_safe(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@contextmanager
def snapshot(db):
    # StreamingResponse may resume a sync iterator in a different thread. Never
    # keep the scheduler's thread-local reader or writer lock across a yield.
    if db.path == ":memory:":
        yield db.conn
        return
    conn = sqlite3.connect(Path(db.path).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def export(db, query, fmt, until):
    where, args = query
    first = True
    with snapshot(db) as conn:
        rows = conn.execute(f"SELECT * FROM audit_log WHERE id<? AND {where} ORDER BY id", (until, *args))
        buf = io.StringIO()
        writer = csv.writer(buf)
        if fmt == "csv":
            buf.write("\ufeff")
            writer.writerow(log.FIELDS)
        else:
            buf.write("[")
        for count, row in enumerate(rows, 1):
            if fmt == "csv":
                writer.writerow(map(csv_safe, row))
            else:
                buf.write(("" if first else ",") + log.encode(public(row)))
                first = False
            if count % BATCH == 0:
                yield buf.getvalue().encode()
                buf.seek(0)
                buf.truncate()
        if fmt == "json":
            buf.write("]")
        yield buf.getvalue().encode()


def prune(db, now=None):
    """Only advance over an intact, consecutive expired prefix. One small transaction per batch."""
    now = now or datetime.now(timezone.utc)
    with db.conn.transaction():
        anchor, previous, days, head, end = db.conn.execute(
            "SELECT anchor,anchor_digest,days,head,head_digest FROM audit_state").fetchone()
        cutoff = (now - timedelta(days=days)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        last = anchor
        for row in db.conn.execute("SELECT * FROM audit_log ORDER BY id LIMIT ?", (BATCH+1,)):
            if log.mismatch(row, last + 1, previous):
                return 0
            if row["at"] >= cutoff or last - anchor == BATCH:
                break
            last, previous = row["id"], row["digest"]
        else:
            if last != head or end != previous:
                return 0
        if last == anchor:
            return 0
        db.run("DELETE FROM audit_log WHERE id<=?", last)
        db.run("UPDATE audit_state SET anchor=?,anchor_digest=?,sent=max(sent,?)", last, previous, last)
        log.append(db.conn, "audit.expire", "audit", anchor + 1, last, who=log.SYSTEM)
        return last - anchor


class Settings(BaseModel, extra="forbid"):
    days: int = Field(strict=True, ge=1, le=36500)
    destination: Optional[str] = Field(default=None, max_length=2048)


def validate(address, primary):
    try:
        url = urlsplit(address)
        host = (url.hostname or "").lower().rstrip(".")
        if (not host or url.username is not None or url.fragment or url.port == 0 or "\\" in address
                or host == primary or host.endswith("." + primary) or "%" in host
                or url.scheme not in ("https", "http", "syslog")
                or any(c.isspace() or ord(c) < 32 for c in address)
                or url.scheme == "syslog" and (url.path or url.query)):
            raise ValueError
        if url.scheme != "syslog" and httpx.URL(address).host.lower().rstrip(".") != host:
            raise ValueError
        return url
    except (ValueError, httpx.InvalidURL):
        raise HTTPException(400, "INVALID_DESTINATION") from None


def configure(db, body, primary):
    dest = body.destination
    if dest:
        validate(dest, primary)
    with db.conn.transaction():
        days, address = db.conn.execute("SELECT days,destination FROM audit_state").fetchone()
        if days != body.days:
            db.run("UPDATE audit_state SET days=?", body.days)
            log.append(db.conn, "audit.retention", "audit", days, body.days)
        if dest is not None and address != dest:
            # A new receiver only gets events after the administrator enabled it.
            db.run("UPDATE audit_state SET destination=?,sent=head,failed=0", dest)
            log.append(db.conn, "audit.forward", "audit", after="modified")


def syslog(url, row):
    header = f"<134>1 {row['at']} - scheduler - audit - "
    address = socket.getaddrinfo(url.hostname, url.port or 514, type=socket.SOCK_DGRAM)[0]
    with socket.socket(*address[:3]) as sock:
        sock.settimeout(2)
        sock.sendto((header + log.encode(public(row))).encode(), address[4])


def _outbox(db):
    # Persist only a cursor. The log itself is the ordered, durable retry queue.
    with db.conn.reading() as conn:
        address, sent, failed = conn.execute("SELECT destination,sent,failed FROM audit_state").fetchone()
        rows = conn.execute("SELECT * FROM audit_log WHERE id>? ORDER BY id LIMIT 64", (sent,)).fetchall() if address else []
        return address, sent, failed, rows


async def forward(db, primary, client, *, open_client=None):
    # Opening a cold SQLite reader can itself wait for the disk or a writer.
    address, sent, failed, rows = await asyncio.to_thread(_outbox, db)
    if not rows:
        return 1
    upto, error = sent, 0
    try:
        url = validate(address, primary)
        if url.scheme != "syslog" and client is None:
            client = await open_client()
        for row in rows:
            if url.scheme == "syslog":
                await asyncio.to_thread(syslog, url, row)
            else:
                # Avoid putting webhook URLs into HTTP transport diagnostics.
                with site_models.private_transport():
                    async with client.stream("POST", address, json=public(row),
                                             headers={"Idempotency-Key": row["digest"]}) as response:
                        response.raise_for_status()
            upto = row["id"]
    except (httpx.HTTPError, httpx.InvalidURL, HTTPException, OSError, ValueError):
        error = 1
    if upto != sent or error != failed:
        await asyncio.to_thread(db.run, "UPDATE audit_state SET sent=?,failed=? WHERE destination=? AND sent=?",
                                upto, error, address, sent)
    return 10 if error else 0.05


def _stamp(db, column, kind, settings, *, saved=False):
    """Only compare configuration and file metadata. Never read credentials into the audit log."""
    path = Path(settings["creds"])
    try:
        stat = path.stat()
        version = [stat.st_ino, stat.st_mtime_ns, stat.st_size]
    except OSError:
        version = None
    stamp = log.digest([settings | {"creds": str(path)}, version])
    with db.conn.transaction():
        old = db.conn.execute(f"SELECT {column} FROM audit_state").fetchone()[0]
        if saved or stamp != old:
            db.run(f"UPDATE audit_state SET {column}=?", stamp)
            if saved or old is not None:
                log.append(db.conn, "settings." + kind, kind, after="modified", who=None if saved else log.SYSTEM)


# Serialize the periodic check with a web save, without holding the database writer during file I/O.
_mail_lock = threading.Lock()


def save_smtp(s, settings):
    with _mail_lock:
        s.smtp_mail.save(settings)
        _stamp(s.db, "mail_stamp", "mail", {"creds": s.smtp_mail.path()}, saved=True)


def stamps(s):
    with _mail_lock:
        mail = {"creds": s.smtp_mail.path()} if s.smtp_mail.enabled() else s.mailer.settings()
        _stamp(s.db, "mail_stamp", "mail", mail)
    storage = s.storage_conf()
    if s.config.self_managed():
        storage.update(store=s.config.get(s.attachment_store.SWITCH),
                       directory=s.config.get("AGENT_RUNTIME_LOCAL_DIR"),
                       reserve=s.config.get("AGENT_RUNTIME_LOCAL_RESERVE_MB"))
    _stamp(s.db, "store_stamp", "storage", storage)


async def maintain(s):
    clean = inspect = 0
    client = None

    async def open_client():
        # No TLS setup on startup for sites without queued HTTPS deliveries.
        nonlocal client
        new = await asyncio.to_thread(httpx.AsyncClient, timeout=3, follow_redirects=False, trust_env=False)
        client = await stack.enter_async_context(new)
        return client

    async with AsyncExitStack() as stack:
        while True:
            try:
                if time.monotonic() >= clean:
                    count = await asyncio.to_thread(prune, s.db)
                    clean = time.monotonic() + (0.2 if count == BATCH else 300)
                if time.monotonic() >= inspect:
                    inspect = time.monotonic() + 60
                    await asyncio.to_thread(stamps, s)
                delay = await forward(s.db, s.PRIMARY_HOST, client, open_client=open_client)
            except Exception as exc:
                logger.warning("Audit maintenance: %s", type(exc).__name__)
                delay = 10
            await asyncio.sleep(delay)


def install(s):
    @s.app.get(BASE)
    def page(user=Depends(s.admin_auth), query=Depends(filters),
             cursor: Optional[int] = Query(None, ge=1, le=2**63-1), limit: int = Query(50, ge=1, le=200)):
        return JSONResponse(listing(s.db, query, cursor, limit), headers=PRIVATE)

    @s.app.get(BASE + "/verify")
    def verify(user=Depends(s.admin_auth)):
        with s.db.conn.reading() as conn:
            return JSONResponse(log.verify(conn), headers=PRIVATE)

    @s.app.get(BASE + "/export")
    def download(format: Literal["csv", "json"], user=Depends(s.admin_auth), query=Depends(filters)):
        until = audit_events.record(s.db, "data.export", "audit." + format)
        return StreamingResponse(export(s.db, query, format, until),
                                 media_type="text/csv" if format == "csv" else "application/json",
                                 headers=PRIVATE | {"Content-Disposition": f'attachment; filename="audit.{format}"'})

    @s.app.put(BASE + "/settings")
    def settings(body: Settings, user=Depends(s.admin_auth)):
        configure(s.db, body, s.PRIMARY_HOST)
        return {"ok": True}

    @s.app.post("/v1/attachments/{aid}/download-request")
    def input_link(aid: str, user=Depends(s.api_auth)):
        # Input links go directly to object storage. The site can attest to
        # requesting the link, not receipt of bytes by the remote browser.
        row = s.db.one("SELECT task_id FROM attachments WHERE id=? AND role='input' AND status='ready'", aid)
        if not row or s.get_task(row["task_id"], user).get("redacted"):
            raise HTTPException(404, "NOT_FOUND")
        audit_events.record(s.db, "file.download", aid, result="requested")
        return {"ok": True}

    @s.app.post(BASE + "/remote/{worker_id}")
    def remote(worker_id: str, user=Depends(s.admin_auth)):
        row = s.db.one("SELECT rustdesk FROM workers WHERE id=?", worker_id)
        if not row or not s.remote_view(row["rustdesk"])["rustdesk"].get("id"):
            raise HTTPException(404, "NOT_FOUND")
        audit_events.record(s.db, "terminal.remote", worker_id, result="requested")
        return {"ok": True}
