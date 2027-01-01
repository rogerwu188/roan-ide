"""Cloud terminal control. Only the primary owns provider state. Enrollment stays at the originating site."""
import asyncio
import calendar
import json
import re
import secrets
import time
import uuid
from datetime import date, timedelta

from fastapi import Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from common import config
from server import cloud_startup, i18n, key_vault, site_link_wire as wire
from server import site_models, site_relay, site_identity, upgrade_alert

SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_local(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, digest TEXT UNIQUE, issued INTEGER DEFAULT 0,
 worker TEXT, token TEXT, joined TEXT, expired INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS cloud_worker ON cloud_local(worker);
CREATE TABLE IF NOT EXISTS cloud_sweeps(
 id TEXT PRIMARY KEY, sweep TEXT, asked TEXT, saved INTEGER DEFAULT 0);
"""
BASE = "/v1/cloud-hosts"

PENDING = ("queued", "booting", "installing")
END = ("failed", "deleted")
def primary(s):
    return False


def local(s):
    if primary(s):
        return site_identity.Site("main", s.PRIMARY_HOST, "main")
    site = s.db.settlement_site
    if not site or site.name == "main":
        raise PermissionError
    return site


def name(row):
    return "roan-" + row["id"]


def exchange(s, action, **data):
    message = dict(op=wire.HOSTS, action=action, **data)
    site = local(s)
    return site_relay._exchange(message, 2 << 20, wait=35)


def start(s, site, row):
    code = "enr_" + secrets.token_urlsafe(32)
    digest = s.code_hash(code)
    ticket = cloud_startup.seal(s, code)
    script = cloud_startup.cloud_startup_script(site.hostname, ticket, name(row))
    with s.db.conn.transaction():
        previous = s.db.one("""SELECT l.*,e.created_at FROM cloud_local l
                               LEFT JOIN enroll_codes e ON e.code_hash=l.digest WHERE l.id=?""", row["id"])
        if previous:
            # Two schedulers may overlap during an upgrade. Do not invalidate a live
            # enrollment because the second scheduler still has an old queue snapshot.
            if (previous["issued"] or previous["worker"] or previous["expired"] or
                    (previous["created_at"] and previous["created_at"] > s.now(-60))):
                return
            s.db.run("DELETE FROM enroll_codes WHERE code_hash=? AND used_at IS NULL", previous["digest"])
        s.db.run("""INSERT OR REPLACE INTO cloud_local(id,owner,digest) VALUES(?,?,?)""",
                 row["id"], site_models.owner(site), digest)
        s.db.run("INSERT INTO enroll_codes(code_hash,created_at,expires_at,note) VALUES(?,?,?,?)",
                 digest, s.now(), s.now(s.ENROLL_TTL_SECONDS), f"云主机 {row['seq']}")  # i18n-skip
    return exchange(s, "launch", id=row["id"], script=script)


def redeemed(db, digest, wid, token):
    db.run("UPDATE cloud_local SET worker=?,token=? WHERE digest=?", wid, token, digest)


def registering(s, request, wid):
    pair = s._req_enrollment(request)
    if not pair:
        return
    with s.db.conn.transaction():
        row = s.db.one("""SELECT l.* FROM cloud_local l JOIN worker_tokens w ON w.token_hash=l.token
                          WHERE w.worker_id=? AND w.rowid=? AND w.created_at=?""", wid, *pair)
        if row:
            if row["expired"]:
                raise HTTPException(403)
            s.db.run("UPDATE cloud_local SET joined=? WHERE id=? AND joined IS NULL", s.now()[:10], row["id"])


def managed(db, host):
    return db.one("""SELECT l.* FROM cloud_local l JOIN workers w ON w.id=l.worker
                     WHERE w.host=? AND l.joined IS NOT NULL AND NOT l.expired""", host)


def expire_unused(s, entry):
    with s.db.conn.transaction():
        if not s.db.run("UPDATE cloud_local SET expired=1 WHERE id=? AND joined IS NULL", entry["id"]).rowcount:
            return
        s.db.run("DELETE FROM enroll_codes WHERE code_hash=? AND used_at IS NULL", entry["digest"])
        s.db.run("UPDATE worker_tokens SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                 s.now(), entry["token"])
    exchange(s, "unused", id=entry["id"])


def cleanup_result(db, worker, report, enrollment):
    if (not enrollment or not report or report.get("cloud_saved") is not True
            or not isinstance(report.get("request_id"), str)):
        return
    db.run("""UPDATE cloud_sweeps SET saved=1 WHERE id IN
              (SELECT id FROM cloud_local WHERE worker=? AND joined IS NOT NULL AND token IN
               (SELECT token_hash FROM worker_tokens WHERE rowid=? AND created_at=? AND revoked_at IS NULL))
              AND sweep=?""",
           worker, *enrollment, report.get("request_id"))


def draining(db, worker):
    return db.one("SELECT 1 FROM cloud_local JOIN cloud_sweeps USING(id) WHERE worker=?", worker)


def retire(s, entry):
    # Stop admitting work before requesting a fresh sweep. An offline worker, a missing
    # receipt or an unresolved upload keeps the machine intact, without another charge.
    db, ident, wid = s.db, entry["id"], entry["worker"]
    if not entry["joined"] or not wid:
        return
    with db.conn.transaction():
        host = db.one("SELECT host FROM workers WHERE id=?", wid)
        if not entry["expired"]:
            if not host or not db.one("SELECT 1 FROM worker_tokens WHERE token_hash=? AND revoked_at IS NULL", entry["token"]):
                return
            host = host["host"]
            if db.one("SELECT 1 FROM workers WHERE host=? AND id!=?", host, wid):
                return
            if s.pool_policy(host)["state"] != "offline":
                s.record_pool(host, "offline", [], "cloud")
            if db.one("SELECT 1 FROM tasks WHERE worker_id=? AND status IN ('leased','running')", wid):
                return
            if not entry["saved"]:
                if entry["asked"] and entry["asked"] > s.now(-300):
                    return
                sweep = "cloud_" + uuid.uuid4().hex
                db.run("INSERT OR IGNORE INTO disk_policy(host) VALUES(?)", host)
                if not db.run("UPDATE disk_policy SET pending=? WHERE host=? AND pending IS NULL", sweep, host).rowcount:
                    return
                db.run("DELETE FROM disk_cleanup_requests WHERE id=? AND host=?", entry["sweep"], host)
                db.run("INSERT INTO disk_cleanup_requests VALUES(?,?,?)", sweep, host, "[]")
                db.run("INSERT OR REPLACE INTO cloud_sweeps(id,sweep,asked) VALUES(?,?,?)", ident, sweep, s.now())
                return
            db.run("UPDATE worker_tokens SET revoked_at=? WHERE token_hash=?", s.now(), entry["token"])
            db.run("INSERT OR REPLACE INTO removed_workers VALUES(?,?)", wid, s.now())
            db.run("DELETE FROM workers WHERE id=?", wid)
            db.run("DELETE FROM machines WHERE host=?", host)
            db.run("UPDATE cloud_local SET expired=1 WHERE id=?", ident)
            s.record_pool(host, "removed", [], "cloud")
            db.conn.after_commit(lambda: db.live.revoke(wid))
            db.pages.clear()
    exchange(s, "saved", id=ident)


def sync(s):
    site = local(s)
    for row in exchange(s, "list")["hosts"]:
        if row["state"] == "queued" and row["created"] >= s.now(-1200):
            start(s, site, row)
        elif row["state"] in (*PENDING, "saving"):
            entry = s.db.one("""SELECT * FROM cloud_local LEFT JOIN cloud_sweeps USING(id)
                                WHERE id=? AND owner=?""", row["id"], site_models.owner(site))
            if not entry:
                continue
            if row["state"] == "saving":
                retire(s, entry)
            elif entry["joined"]:
                exchange(s, "joined", id=row["id"], day=entry["joined"])
            elif row["created"] < s.now(-1200):
                expire_unused(s, entry)


def tick(s, audit=False):
    if not s.db.one("SELECT 1 FROM meta WHERE key='cloud_host_sync'"):
        return
    sync(s)


async def run(s):
    next_check = 0
    while True:
        try:
            due = time.monotonic() >= next_check
            if due:
                next_check = time.monotonic() + 600
            await asyncio.to_thread(tick, s, due)
        except Exception as exc:
            # A peer may be offline. Never log request fields, response bodies or exceptions.
            print("cloud host sync:", type(exc).__name__, flush=True)
        await asyncio.sleep(10)


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch: str = Field(pattern="^[0-9a-f]{32}$")
    count: StrictInt = Field(ge=1, le=100)


class Stop(BaseModel):
    until: str = Field(pattern="^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    stop: StrictBool


def mount(s):
    @s.app.get(BASE, dependencies=[Depends(s.admin_auth)])
    def listing():
        try:
            result = exchange(s, "list")
        except Exception:
            raise HTTPException(503) from None
        for row in result["hosts"]:
            detail = s.db.one("""SELECT m.host,m.note FROM cloud_local l JOIN workers w ON w.id=l.worker
                               JOIN machines m ON w.host=m.host WHERE l.id=? AND l.owner=?""",
                              row["id"], site_models.owner(local(s)))
            if detail:
                row.update(detail)
        return result

    @s.app.post(BASE, dependencies=[Depends(s.admin_auth)])
    def order(body: Order):
        try:
            if not primary(s):
                s.db.run("INSERT OR IGNORE INTO meta VALUES('cloud_host_sync','1')")
            result = exchange(s, "reserve", **body.model_dump())
            for row in result.get("hosts", []):
                s.db.run("INSERT OR IGNORE INTO cloud_local(id,owner) VALUES(?,?)",
                         row["id"], site_models.owner(local(s)))
            return result
        except Exception:
            raise HTTPException(503) from None

    @s.app.put(BASE + "/{ident}", dependencies=[Depends(s.admin_auth)])
    def stop(ident: str, body: Stop):
        if not re.fullmatch("[0-9a-f]{32}", ident):
            raise HTTPException(404)
        result = exchange(s, "stop", id=ident, **body.model_dump())
        if result.get("error"):
            raise HTTPException(404 if result["error"] == "missing" else 409)
        return result

    @s.app.post("/install/cloud-ticket", response_class=PlainTextResponse)
    async def ticket(request: Request):
        try:
            if not 1 <= int(request.headers["content-length"]) <= 512:
                raise ValueError
            code = cloud_startup.unseal(s, await request.body())
            if not s.db.run("""UPDATE cloud_local SET issued=1 WHERE issued=0 AND expired=0 AND digest=?
                               AND owner=? AND digest IN (SELECT code_hash FROM enroll_codes
                               WHERE used_at IS NULL AND expires_at>?)""", s.code_hash(code),
                            site_models.owner(local(s)), s.now()).rowcount:
                raise ValueError
            return PlainTextResponse(code + "\n", headers=s.KEY_SECRET_HEADERS)
        except Exception:
            raise HTTPException(403) from None
