"""Site-local, content-free access history for scheduler clients. Never sent to the platform.

One ASGI scope follows a call across routing, validation and streaming. Exchanges
share their existing transactions. Other endpoints batch only metadata, never
a request, a response body or a credential.
"""
import asyncio
import csv
import io
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from common import config, dispatch_tools
from server import channel_display, i18n, mailer, regions, source_policy, usage_report

LOG = logging.getLogger(__name__)
KEEP_DAYS = 90
BASE = "/v1/admin/openai-entry/access"
# No request bodies, raw client identifiers or credentials enter a write batch.
LOGIN = {"/v1/auth/verify", "/v1/auth/accept-invite", "/v1/trial/verify"}
CONNECT = {"/v1/connect/claim", "/v1/connect/ide/exchange", "/v1/connect/mobile/exchange"}
PROTOCOLS = ("/openai/v1/", "/anthropic/v1/", "/v1/openai/", "/v1/anthropic/")
# Stable wire values shared by access history and the safety log. Only the
# authenticated credential and the server route determine API enforcement.
ACCESS_METHODS = {
    "api": "对外 API", "roan_ide": "ROAN IDE", "claude": "Claude", "codex": "Codex",
    "mcp": "其他 MCP 工具", "program": "程序调用", "web": "网页登录", "mobile": "手机端",
    "worker": "终端（工位）", "automation": "自动化",
}
METHODS = {*ACCESS_METHODS, "other"}
CLIENT_APPS = {
    "Claude": "claude", "Claude 桌面": "claude", "Claude Code": "claude", "Claude Desktop": "claude",
    "Codex": "codex", "Codex 桌面": "codex", "Codex CLI": "codex", "Codex Desktop": "codex",
    "ROAN IDE": "roan_ide", "ar.py": "program", "cURL": "program",
}
MODELS = {"/openai/v1/models", "/anthropic/v1/models", "/anthropic/v1/v1/models", "/v1/openai/models",
          "/v1/anthropic/models", "/v1/anthropic/v1/models", "/v1/media/models"}
SUBMIT = re.compile(
    r"/(?:(?:openai/v1|v1/openai)/(?:chat/completions|responses)"
    r"|(?:anthropic/v1|v1/anthropic)(?:/v1)?/messages(?:/batches)?"
    r"|v1/live|v1/assist|v1/me/local-snapshot/turns|v1/automations/[^/]+/run"
    r"|v1/(?:mobile/)?tasks(?:/[^/]+/(?:messages|append|rerun-previous|redirect|switch-type))?|v1/media/(?:image|video|speech))")
TABLE = """
CREATE TABLE IF NOT EXISTS entry_access(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, ip TEXT NOT NULL, key_tail TEXT,
  request_id TEXT, mode TEXT, key_id TEXT,
  country TEXT, model TEXT, resolved_model TEXT, adapter TEXT, task_id TEXT,
  machine TEXT, worker_id TEXT, account TEXT, channel_id TEXT,
  status INTEGER, error TEXT, blocked TEXT);"""
# NULLs keep pre-upgrade rows readable as individual public API calls.
EXTRA = {"access_method": "TEXT", "member_ref": "TEXT", "login_mask": "TEXT",
         "first_at": "TEXT", "hits": "INTEGER", "failures": "INTEGER", "blocks": "INTEGER",
         "new_region": "INTEGER", "account_label": "TEXT"}
INDEXES = """
CREATE INDEX IF NOT EXISTS access_queries ON entry_access(
  ip,access_method,key_id,member_ref,at) WHERE mode='query';
CREATE INDEX IF NOT EXISTS access_worker ON entry_access(worker_id,at,id) WHERE mode='worker';
CREATE INDEX IF NOT EXISTS access_member_region ON entry_access(member_ref,country,at) WHERE member_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_key_region ON entry_access(key_id,country,at) WHERE country IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_method_time ON entry_access(access_method,at,id,ip) WHERE access_method IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_at ON entry_access(at,id,ip);
CREATE INDEX IF NOT EXISTS access_ip ON entry_access(
  ip,at,id,key_id,country,blocked,status,machine,channel_id,key_tail,request_id,
  access_method,mode,member_ref,login_mask,account_label,account,new_region,hits,blocks,failures,first_at);
CREATE INDEX IF NOT EXISTS access_key ON entry_access(key_id,at,id,ip);
CREATE INDEX IF NOT EXISTS access_machine ON entry_access(machine,at,id,ip) WHERE machine IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_channel ON entry_access(channel_id,at,id,ip) WHERE channel_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_task ON entry_access(task_id) WHERE task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_request ON entry_access(request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_bad ON entry_access(ip,at) WHERE key_tail IS NOT NULL;
CREATE INDEX IF NOT EXISTS access_pending ON entry_access(status) WHERE status IS NULL AND request_id IS NOT NULL;
"""
CURRENT = ContextVar("entry_access", default=None)


# The primary admin's "other site" tester calls the public API directly
# from the browser. Neither Origin nor a caller-supplied flag is proof of
# that. Only the public verifier travels over the existing trusted site link.
_PROBE_KEY = Ed25519PrivateKey.generate()
PROBE_PUBLIC = _PROBE_KEY.public_key().public_bytes_raw().hex()


def _probe_message(host, stamp):
    return f"entry-probe:{host}:{stamp}".encode()


def _admin_probe(s, request):
    tag = request.headers.get("x-request-id", "")
    if not tag.startswith("probe.") or not re.fullmatch(r"probe\.[0-9]{10}\.[a-f0-9]{128}", tag):
        return False
    _, stamp, proof = tag.split(".")
    if not -5 <= time.time() - int(stamp) <= 180:
        return False
    try:
        if s.onboard.primary_site():
            host = request.url.hostname
            allowed = config.get("AGENT_RUNTIME_PUBLIC_HOST")
            if allowed and host not in {v.strip().lower() for v in allowed.split(",")}:
                return False
            verifier = _PROBE_KEY.public_key()
        else:
            mirror = getattr(s.db, "mirror_models", None)
            if not getattr(mirror, "probe_public", None):
                return False
            host = mirror.site.hostname
            verifier = Ed25519PublicKey.from_public_bytes(bytes.fromhex(mirror.probe_public))
        verifier.verify(bytes.fromhex(proof), _probe_message(host, stamp))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def _warn(exc):
    LOG.warning("Access history unavailable (%s)", type(exc).__name__)


def init(db):
    """Upgrade the initial access table without retaining test calls or client metadata."""
    with db.conn.transaction():
        old = db.one("SELECT 1 FROM pragma_table_info('entry_access') WHERE name='source'")
        if old:
            db.run("ALTER TABLE entry_access RENAME TO entry_access_old")
        db.run(TABLE)
        if old:
            cols = ",".join(r["name"] for r in db.all("PRAGMA table_info(entry_access)"))
            db.run(f"""INSERT INTO entry_access({cols}) SELECT {cols} FROM entry_access_old
                       WHERE (source='api' AND key_id IS NOT NULL AND key_id!='admin-key')
                          OR (source IS NULL AND key_tail!='')""")
            db.run("DROP TABLE entry_access_old")
        existing = {r["name"] for r in db.all("PRAGMA table_info(entry_access)")}
        for name, kind in EXTRA.items():
            if name not in existing:
                db.run(f"ALTER TABLE entry_access ADD COLUMN {name} {kind}")
        # Keep the per-IP rollup covering. Random table reads for every matching
        # request become expensive when a terminal serves many different IPs.
        columns = {r["name"] for r in db.all("PRAGMA index_info(access_ip)")}
        if columns and "access_method" not in columns:
            db.run("DROP INDEX access_ip")
        db.conn.executescript(INDEXES)
        db.run("""UPDATE entry_access SET status=500,error='server_restarted'
                  WHERE status IS NULL AND request_id IS NOT NULL""")


def prune(s):
    flush_polls(s.db)
    try:
        cutoff = s.now(-KEEP_DAYS * 86400)
        while s.db.one("SELECT 1 FROM entry_access WHERE at<? LIMIT 1", cutoff):
            if s.db.run("""DELETE FROM entry_access WHERE id IN
                      (SELECT id FROM entry_access WHERE at<? ORDER BY at LIMIT 1000)""", cutoff).rowcount < 1000:
                break
    except Exception as exc:
        _warn(exc)


@lru_cache(1024)
def normalize(value):
    try:
        if value and "%" not in value:
            return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        pass
    return ""


def client_ip(request, s, receive):
    headers = request.headers
    ips = headers.getlist("cf-connecting-ip")
    if len(ips) == 1 and (ip := normalize(ips[0])):
        return ip
    peer = request.client.host if request.client else ""
    # Uvicorn's default proxy middleware may already have replaced scope.client
    # from XFF. Recover the socket peer in that case, including in embedded servers.
    # Uvicorn passes the bound receive method through Starlette intact.
    if "x-forwarded-for" in headers:
        transport = s._connection_transport(request.scope, receive)
        if transport and (address := transport.get_extra_info("peername")):
            peer = address[0]
    return normalize(peer)


def _token(request):
    scheme, space, value = request.headers.get("authorization", "").strip().partition(" ")
    # REST also accepts the bare token as the Authorization value.
    bearer = value.strip() if scheme.lower() == "bearer" else ("" if space else scheme)
    api = request.headers.get("x-api-key", "").strip()
    return (api or bearer) if "anthropic" in request.scope["path"] else (bearer or api)


def _label(value):
    # A model identifier is caller-controlled. Reject prose, URLs and credentials.
    if isinstance(value, str) and re.fullmatch(r"[\w./:+-]{1,120}", value):
        if not re.search(r"(?i)roan-oe-|ark_[cd]_|\bsk-|eyJ[\w-]{10,}|[a-z0-9_]{32,}|://", value):
            return value


@dataclass
class Visit:
    at: str
    ip: str
    country: str
    request_id: str = field(default_factory=lambda: "st_" + secrets.token_hex(12))
    mode: str = "task"
    key_id: str | None = None
    model: str | None = None
    tasks: list = field(default_factory=list)
    error: str | None = None
    provider_block: bool = False
    exchange: bool = False
    access_method: str | None = None
    member_ref: str | None = None
    login_mask: str | None = None
    worker_id: str | None = None
    app: str | None = None
    client: str | None = None
    mcp: bool = False
    tool_status: int | None = None
    protocol: bool = False
    hits: int = 1
    first_at: str | None = None

    def blocked(self):
        if self.error in ("safety_policy", "safety_paused", "safety_limited"):
            return "site"
        if self.provider_block or self.error in ("executor_unsafe", "safety_provider"):
            return "provider"
        return None

    def identify(self, db):
        if self.access_method:
            return  # fixed at the check, before enrichment, including rejected calls
        k = db.one("""SELECT owner_member_id,client_type,client_label,client,app,connect_id
                      FROM client_keys WHERE id=?""", self.key_id) if self.key_id else None
        if k:
            self.member_ref = k["owner_member_id"] or self.member_ref
        user = {"via": "key"} if self.key_id == "admin-key" else {}
        self.access_method = access_method(user, k or {}, "mcp" if self.mcp else self.mode, self)

    def first_region(self, db, since):
        if not self.country or self.country in ("XX", "T1"):
            return False
        for column, value in (("key_id", self.key_id), ("member_ref", self.member_ref)):
            if value and not db.one(f"""SELECT 1 FROM entry_access
                    WHERE {column}=? AND country=? AND at>=? LIMIT 1""", value, self.country, since):
                return True
        return False

    def save(self, db, status):
        since = db.conn.display_since or ""
        machine = None
        if self.mode == "worker":
            # Consult durable state on a cache miss, including after HA promotion.
            last = db.one("""SELECT at,ip FROM entry_access WHERE mode='worker' AND worker_id=?
                             AND at>=? ORDER BY at DESC,id DESC LIMIT 1""", self.worker_id, since)
            if last and last["at"] > self.at:
                return False
            if last and last["at"][:10] == self.at[:10] and last["ip"] == self.ip:
                return True
            w = db.one("""SELECT m.num,w.owner_member_id FROM workers w
                          LEFT JOIN machines m ON m.host=w.host WHERE w.id=?""", self.worker_id)
            if w:
                machine = str(w["num"]) + "#" if w["num"] is not None else "unnumbered"
                self.member_ref = w["owner_member_id"] or None
        elif self.mode == "model":
            self.access_method = "api"
        else:
            self.identify(db)
        blocked = self.blocked()
        failed = self.hits if status and status >= 400 and not blocked else 0
        blocks = self.hits if blocked else 0
        if self.mode == "query":
            # Serialize the lookup and increment in the same writer transaction.
            # A reset mid-hour starts a fresh row instead of reviving hidden hits.
            start, end = self.at[:13], self.at[:13] + "Z"
            if since > self.at:
                end = min(end, since)
            else:
                start = max(start, since)
            last = db.one("""SELECT id,at,country FROM entry_access WHERE mode='query' AND ip=? AND access_method=?
                             AND key_id IS ? AND member_ref IS ? AND at>=? AND at<?
                             ORDER BY at DESC,id DESC LIMIT 1""",
                          self.ip, self.access_method, self.key_id, self.member_ref, start, end)
            if last:
                # A missing country on the first request must not suppress a later region notice.
                country = last["country"]
                if self.country not in ("", "XX", "T1") and self.at >= last["at"]:
                    country = self.country
                new_region = country != last["country"] and self.first_region(db, since)
                db.run("""UPDATE entry_access SET hits=hits+?, failures=failures+?, blocks=blocks+?,
                          first_at=min(first_at,?), country=?, new_region=max(new_region,?),
                          status=CASE WHEN at<=? THEN ? ELSE status END,
                          error=CASE WHEN at<=? THEN ? ELSE error END, at=max(at,?) WHERE id=?""",
                       self.hits, failed, blocks, self.first_at or self.at, country, new_region,
                       self.at, status, self.at, self.error, self.at, last["id"])
                return True
        new_region = self.first_region(db, since)
        # Only a poll can move its last timestamp. For individual calls the
        # detail, export and summary readers already use at as both endpoints.
        first_at = (self.first_at or self.at) if self.mode == "query" else None
        # A batch has one HTTP request id and a separate route per task.
        for tid, model in self.tasks or [(None, self.model)]:
            inserted = db.run("""INSERT INTO entry_access(at,ip,request_id,mode,key_id,country,
                      model,task_id,status,error,blocked,access_method,member_ref,login_mask,
                      worker_id,machine,first_at,hits,failures,blocks,new_region)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   self.at, self.ip, self.request_id, self.mode, self.key_id, self.country,
                   _label(model), tid, status, self.error, blocked, self.access_method, self.member_ref,
                   self.login_mask, self.worker_id, machine, first_at, self.hits, failed, blocks, new_region)
            new_region = False
            if tid:
                task_route(db, tid, inserted_id=inserted.lastrowid)
        return True


def login(email, member=None):
    if (v := CURRENT.get()) and v.mode == "login":
        v.login_mask = mailer.mask(email)
        v.member_ref = member


def client_info(client, app, identify=None):
    if v := CURRENT.get():
        if identify and app not in CLIENT_APPS:
            app = identify(app)[1]
        if app in CLIENT_APPS:
            v.app = app
        if client in ("desktop", "cli", "program", "mobile"):
            v.client = client


def task_call(append=False):
    if v := CURRENT.get():
        v.mode = "append" if append else "task"


def key(kid):
    if v := CURRENT.get():
        v.key_id = kid


def canonical_method(method):
    if not method:
        return "api"  # before the access_method column all rows described public API calls
    if method == "ide":
        return "roan_ide"
    return method if method in METHODS else "other"


def method_filter(value):
    """Share compatibility, validation and bound parameters across both histories."""
    if not value:
        return "1", []
    if value == "api":
        return "(access_method IS NULL OR access_method IN ('','api'))", []
    if value in ("roan_ide", "ide"):
        return "access_method IN ('roan_ide','ide')", []
    if value == "other":
        known = [*ACCESS_METHODS, "ide", ""]
        return f"access_method NOT IN ({','.join('?' * len(known))})", known
    if value not in METHODS:
        raise HTTPException(422, "Invalid access method")
    return "access_method=?", [value]


def access_method(user, credential, route, visit=None):
    """Classify once per request. Application hints never select a safety policy."""
    if user.get("_automation"):
        return "automation"
    if user.get("dispatch_parent") or user.get("via") == "worker":
        return "worker"
    if route == "mobile" or (credential.get("client") or user.get("client")) == "mobile":
        return "mobile"
    if user.get("via") == "session":
        return "web"
    kind = credential.get("client_type")
    if (credential.get("client_label") or credential.get("app") == "ROAN IDE"
            or kind == "roan_ide" or kind == "agent" and credential.get("connect_id")):
        return "roan_ide"
    if route != "mcp" and (credential.get("external") or visit and visit.protocol):
        return "api"
    # An agent may use different tools concurrently. Ignore its last stored app.
    app = visit and visit.app
    client = visit and visit.client
    if kind not in ("agent", "personal"):
        app = credential.get("app") or app
        client = credential.get("client") or client
    app = app or user.get("app")
    client = client or user.get("client")
    label = CLIENT_APPS.get(app)
    if label in ("claude", "codex", "roan_ide"):
        return label
    if route == "mcp":
        return "mcp"
    if label == "program" or client == "program" or user.get("via") == "key" or not app and route == "api":
        return "program"
    return "other"


def task_request(model=None):
    if v := CURRENT.get():
        if isinstance(model, str):
            v.model = model
        return v.request_id
    return "st_" + secrets.token_hex(12)


def submitted(task, model=None):
    if (v := CURRENT.get()) and (tid := task.get("task_id") or task.get("id")):
        if task.get("appended") or task.get("addition"):
            v.mode = "append"
        elif v.mode == "query":
            v.mode = "task"
        v.tasks.append((tid, model or v.model or task.get("model")))


def batch(tasks, requests):
    if v := CURRENT.get():
        models = {entry["custom_id"]: entry["params"].get("model") for entry in requests
                  if isinstance(entry, dict) and isinstance(entry.get("custom_id"), str)
                  and isinstance(entry.get("params"), dict)}
        for custom, task in tasks:
            v.tasks.append((task["id"], models.get(custom)))


def error(code, *, tool_status=None):
    if v := CURRENT.get():
        if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,80}", code):
            v.error = code
        if v.mcp and tool_status:
            # JSON-RPC reports an unsuccessful tool in an HTTP 200 response.
            v.tool_status = tool_status


def provider_error(grant, data):
    """A provider's policy flag can be lost when the gateway normalizes an error."""
    if not (v := CURRENT.get()) or grant.get("request_id") != v.request_id:
        return
    try:
        from common import content_block
        obj = data.get("response") if isinstance(data.get("response"), dict) else data
        if content_block.blocked_message(obj.get("error")) or (
                isinstance(obj.get("error"), dict) and obj["error"].get("code") == "ResponsibleAIPolicyViolation"):
            v.provider_block = True
    except Exception as exc:
        _warn(exc)


def begin(db, x):
    v = CURRENT.get()
    if not v or x.key["id"].startswith("assist:"):
        return
    v.exchange = True
    v.request_id, v.mode, v.key_id = x.id, "model", x.key["id"]
    try:
        v.save(db, None)
    except Exception as exc:
        _warn(exc)


def _route(source, machine, worker, account):
    if source and source.startswith("ch:"):
        return machine if worker else None, worker, None, source_policy.split(source)[2]
    if worker:
        kind = "relay" if (account or "").startswith("relay") else (
            "subscription" if not account or account.endswith("subscription") else account)
        return machine, worker, kind, None
    return None, None, None, None


def account_label(db, host, adapter):
    try:
        r = db.one("SELECT account_note FROM adapter_usage WHERE host=? AND adapter=?", host, adapter)
        name = r and r["account_note"]
        if (name and re.fullmatch(r"[\w .()-]{1,60}", name)
                and not re.search(r"(?i)key|token|secret|password|密钥|密码|sk-|ark_|roan-oe-|[a-z0-9_-]{24,}", name)):
            return name
    except Exception as exc:
        _warn(exc)


def finish(db, x, status, code):
    if not (v := CURRENT.get()) or v.request_id != x.id:
        return
    try:
        job = x.job
        route = _route(job.source, x.machine(), job.worker_id, job.channel) if job else (None,) * 4
        v.error = code
        db.run("""UPDATE entry_access SET model=?,resolved_model=?,adapter=?,machine=?,worker_id=?,account=?,channel_id=?,
                  status=?,error=?,blocked=?,account_label=? WHERE request_id=?""",
               _label(x.asked or None), job and _label(job.model), job and job.adapter, *route,
               status, code, v.blocked(), getattr(job, "access_account", None) if route[1] else None, x.id)
    except Exception as exc:
        _warn(exc)


def task_route(db, tid, *, completed=False, inserted_id=None):
    """Freeze the assignment at lease time. Also handles a lease before HTTP completion."""
    try:
        if not inserted_id and not db.one("SELECT 1 FROM entry_access WHERE task_id=? LIMIT 1", tid):
            return
        t = db.one("""SELECT t.worker_host,t.worker_id,t.adapter,t.source_id,t.task_model,t.error_code,
                     m.num,j.provider_id,j.model FROM tasks t LEFT JOIN machines m ON m.host=t.worker_host
                     LEFT JOIN media_jobs j ON j.task_id=t.id WHERE t.id=?""", tid)
        if not t:
            return
        # A provider can reject a single addition. Never mark every other turn as blocked.
        refused = t["error_code"] == "CONTENT_BLOCKED"
        if refused:
            event = db.one("""SELECT request_id FROM safety_events WHERE task_id=? AND action='provider'
                              ORDER BY at DESC LIMIT 1""", tid)
            if event:
                db.run("""UPDATE entry_access SET blocked='provider',error='CONTENT_BLOCKED'
                          WHERE task_id=? AND request_id=?""", tid, event["request_id"])
                refused = False
        if completed and not (t["source_id"] or "").startswith("ch:"):
            # Renumbering a terminal or changing its account after the lease
            # cannot change who handled this request.
            if refused:
                db.run("""UPDATE entry_access SET blocked='provider',error=COALESCE(error,'CONTENT_BLOCKED')
                          WHERE task_id=?""", tid)
            return
        machine = str(t["num"]) + "#" if t["num"] is not None else "unnumbered"
        account = db.token_account(t["worker_host"], t["adapter"]) if t["worker_id"] else None
        route = _route(t["source_id"], machine, t["worker_id"], account)
        # An idempotent replay creates a new access. It must not rewrite
        # the original terminal number or account after a configuration change.
        label = account_label(db, t["worker_host"], t["adapter"]) if route[2] else None
        model = _label(t["model"] or t["task_model"])
        error_code = "CONTENT_BLOCKED" if refused else None
        where = "id=?" if inserted_id else "task_id=?"
        db.run(f"""UPDATE entry_access SET machine=?,worker_id=?,account=?,channel_id=COALESCE(?,?),
                  account_label=?,model=COALESCE(model,?),resolved_model=?,adapter=?,error=COALESCE(error,?),
                  blocked=CASE WHEN ? IS NOT NULL THEN 'provider' ELSE blocked END WHERE {where}""",
               *route, t["provider_id"], label, model, model, t["adapter"], error_code, error_code, inserted_id or tid)
    except Exception as exc:
        _warn(exc)


def _worker_stamp(db, v):
    return db.conn.display_since, v.at[:10], v.ip


def _known_worker(db, v):
    return getattr(db, "access_workers", {}).get(v.worker_id) == _worker_stamp(db, v)


def _flush(db, rows):
    try:
        with db.conn.transaction():
            for v, status, tail, cutoff in rows:
                try:
                    if tail is not None:
                        # A rolling minute, across restarts and every alias. NULL on all other columns.
                        db.run("""INSERT INTO entry_access(at,ip,key_tail) SELECT ?,?,? WHERE NOT EXISTS
                                  (SELECT 1 FROM entry_access WHERE ip=? AND at>=? AND key_tail IS NOT NULL
                                   LIMIT 1 OFFSET 19)""", v.at, v.ip, tail, v.ip, cutoff)
                    else:
                        if v.save(db, status) and v.mode == "worker":
                            cache = vars(db).setdefault("access_workers", {})
                            stamp = _worker_stamp(db, v)
                            db.conn.after_commit(lambda k=v.worker_id, val=stamp: cache.update({k: val}))
                except Exception as exc:
                    _warn(exc)
    except Exception as exc:
        _warn(exc)


class Polls:
    """Bound write amplification from bursts. Store only counters and sanitized metadata.
    Each first contact is synchronous. Flush repeats before a read, reset or clean stop.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = {}
        self.count = 0
        self.timer = self.loop = None
        self.recent = {}

    def add(self, db, visit, status):
        key = (visit.key_id, visit.member_ref, visit.ip, visit.country, visit.access_method,
               visit.client, visit.app, visit.protocol, visit.mcp, visit.at[:13], db.conn.display_since)
        with self.lock:
            if key not in self.recent:
                if len(self.recent) >= 1024:
                    self.recent.pop(next(iter(self.recent)))
                self.recent[key] = True
                return "write"
            result = (key, status, visit.error)
            item = self.pending.get(result)
            if item:
                item.first_at = min(item.first_at, visit.at)
                item.at = max(item.at, visit.at)
                item.hits += 1
            else:
                visit.first_at = visit.at
                self.pending[result] = visit
            self.count += 1
            loop = asyncio.get_running_loop()
            if not self.timer or self.timer.cancelled() or self.loop.is_closed():
                self.loop = loop
                self.timer = loop.call_later(0.25, loop.run_in_executor, None, flush_polls, db, context=Context())
            return "flush" if self.count >= 50 else "buffered"


def flush_polls(db):
    polls = getattr(db, "access_polls", None)
    if not polls or not polls.count:
        return
    try:
        # Take the writer lock before detaching the batch so a simultaneous
        # display read/reset cannot miss an in-flight increment.
        with db.conn.transaction():
            with polls.lock:
                if not polls.count:
                    return
                rows = [(v, status, None, None) for (_, status, _), v in polls.pending.items()]
                polls.pending.clear()
                polls.count = 0
                if polls.timer:
                    polls.timer.cancel()
                    polls.timer = None
            _flush(db, rows)
    except Exception as exc:
        _warn(exc)


async def _batch(db, row):
    # Coalesce responses ready in the same loop tick. The history is readable
    # by the time the client receives its response, even on a short-lived loop.
    loop = asyncio.get_running_loop()
    batches = vars(db).setdefault("access_batches", {})
    if loop not in batches:
        async def commit():
            rows, _ = batches.pop(loop)
            await loop.run_in_executor(None, _flush, db, rows)
        batches[loop] = ([], loop.create_task(commit()))
    rows, pending = batches[loop]
    rows.append(row)
    await asyncio.shield(pending)


class Audit:
    def __init__(self, app, scheduler):
        self.app, self.s = app, scheduler

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        method = scope["method"]
        mcp = path == "/mcp"
        worker = path.startswith("/w/")
        protocol = path.startswith(PROTOCOLS)
        sign_in = method == "POST" and path in LOGIN
        individual = (method == "GET" and path in MODELS or
                      method == "POST" and (SUBMIT.fullmatch(path) or protocol))
        # The console's own admin/test endpoints, health probes, internal
        # gateways and site relays are outside the scheduler client surface.
        query = (path.startswith("/v1/") and not path.startswith(
            ("/v1/admin/", "/v1/auth/", "/v1/settings/", "/v1/internal/", "/v1/relay/", "/v1/site-move/"))
            and (method == "GET" or path in CONNECT or path.startswith(("/v1/tasks/", "/v1/events/", "/v1/mobile/"))))
        if path.endswith(("/health", "/healthz")) or not (
                sign_in or individual or query or protocol or worker or mcp):
            return await self.app(scope, receive, send)
        request = Request(scope)
        if (path in ("/openai/v1/models", "/openai/v1/chat/completions", "/anthropic/v1/messages")
                and _admin_probe(self.s, request)):
            request.state.admin_probe = True
            return await self.app(scope, receive, send)
        credential = _token(request)
        try:
            country = request.headers.get("cf-ipcountry", "").upper()
            v = Visit(self.s.now(), client_ip(request, self.s, receive),
                      country if re.fullmatch(r"[A-Z]{2}|T1", country) else "",
                      mode="login" if sign_in else "append" if path.endswith("/append") else
                           "task" if individual else "query",
                      protocol=protocol or path.startswith("/v1/media/"), mcp=mcp)
        except Exception as exc:
            _warn(exc)
            return await self.app(scope, receive, send)

        async def record(status, headers):
            status = v.tool_status or status
            user = getattr(request.state, "user", {})
            via = user.get("via")
            tail = None
            if sign_in:
                if path == "/v1/trial/verify" and status < 400 and not v.member_ref:
                    return  # successful trial registration without a login
                v.access_method = "web"
            elif (worker or via == "worker") and v.access_method is None:
                wid = getattr(request.state, "access_worker", None) or user.get("worker_id")
                if not wid or status >= 400:
                    return
                v.worker_id, v.access_method, v.mode = wid, "worker", "worker"
                if _known_worker(self.s.db, v):
                    return
            elif via == "session" and not mcp:
                v.access_method = v.access_method or "web"
                v.member_ref = v.member_ref or getattr(request.state, "access_member", None)
            elif via in ("key", "client", "session", "worker"):
                v.key_id = "admin-key" if via == "key" else user.get("client_id")
                if user.get("dispatch_parent"):
                    v.access_method = "worker"
                    v.member_ref = self.s.member_instance(user.get("agent_owner") or user.get("email"))
                if not v.app and (not user.get("personal") or user.get("app") not in (None, "主控 agent")):
                    client_info(user.get("client"), user.get("app"))
            elif not v.key_id:
                if not credential or not (individual or mcp):
                    return
                # FastAPI can reject malformed JSON before auth dependencies run.
                if status != 401 and credential.startswith(self.s.CLIENT_KEY_PREFIX):
                    k = self.s.db.one("SELECT id FROM client_keys WHERE key_hash=? AND revoked_at IS NULL",
                                      self.s.token_hash(credential))
                    if k:
                        v.key_id = k["id"]
                if not v.key_id:
                    # Malformed JSON and some authorization failures precede
                    # request.state.user. Check actual credentials, not a
                    # spoofable token prefix or the browser's Origin.
                    if any(secrets.compare_digest(credential.encode(), config.get(name).encode())
                           for name in ("AGENT_RUNTIME_WORKER_TOKEN", "AGENT_RUNTIME_API_KEY")):
                        return
                    if self.s.db.one("SELECT 1 FROM worker_tokens WHERE token_hash=?", self.s.token_hash(credential)):
                        return
                    tail = credential[-4:] if len(credential) > 4 and not dispatch_tools.TOKEN.fullmatch(credential) else ""
            if path == "/openai/v1/models":
                v.mode = "model"
            if rid := headers.get(b"x-roan-request-id"):
                v.request_id = rid.decode("ascii")
            if status >= 400 and not v.error:
                v.error = "http_" + str(status)
            if v.mode == "query" and tail is None:
                db = self.s.db
                polls = getattr(db, "access_polls", None) or vars(db).setdefault("access_polls", Polls())
                action = polls.add(db, v, status)
                if action == "flush":
                    await asyncio.get_running_loop().run_in_executor(None, flush_polls, db)
                if action != "write":
                    return
            await _batch(self.s.db, (v, status, tail, self.s.now(-60) if tail is not None else None))

        started = None

        async def tracked(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = message["status"]
                # Assistant streams decide whether to answer, create or append after
                # sending HTTP 200. Record their final outcome once, at stream close.
                if not v.exchange and path != "/v1/assist":
                    try:
                        await record(message["status"], dict(message.get("headers", ())))
                    except Exception as exc:
                        _warn(exc)
            await send(message)

        token = CURRENT.set(v)
        try:
            return await self.app(scope, receive, tracked)
        finally:
            try:
                if not v.exchange and (started is None or path == "/v1/assist"):
                    await record(started or 500, {})
            except Exception as exc:
                _warn(exc)
            finally:
                CURRENT.reset(token)


def recent(db, rows, key="id"):
    if rows:
        by_id = {item["request_id"]: item for item in db.all(
            "SELECT request_id,ip,channel_id FROM entry_access WHERE request_id IN (SELECT value FROM json_each(?))",
            json.dumps([row[key] for row in rows]))}
        channels = channel_display.Channels(db.conn) if any(r.get("platform") for r in rows) else None
        for row in rows:
            route = by_id.get(row[key], {})
            row["ip"] = route.get("ip")
            if row.get("platform") and channels.missing(route.get("channel_id"), row["platform"], row["at"]):
                row.update(platform=None, channel_deleted=True)


def key_origins(s, keys):
    for k in keys:
        row = s.db.one("""SELECT ip FROM entry_access WHERE key_id=? AND ip!=''
                          ORDER BY at DESC,id DESC LIMIT 1""", k["id"])
        k["last_ip"] = row and row["ip"]


def _utc(raw, end=False):
    try:
        t = datetime.fromisoformat(raw.removesuffix("Z"))
        if end and len(raw) == 10:
            t += timedelta(days=1)
        if t.tzinfo:
            t = t.astimezone(timezone.utc).replace(tzinfo=None)
        return t.isoformat(timespec="microseconds") + "Z"
    except (ValueError, OverflowError):
        raise HTTPException(422, "Invalid UTC timestamp") from None


def filters(start: str = "", end: str = "", machine: str = "", channel_id: str = "",
            key_id: str = "", ip: str = "", access_method: str = "",
            status: Literal["all", "success", "blocked", "failed"] = "all"):
    clauses, args = [], []
    if start:
        clauses.append("at>=?")
        args.append(_utc(start))
    if end:
        clauses.append("at<?")
        args.append(_utc(end, True))
    if ip and not (ip := normalize(ip)):
        raise HTTPException(422, "Invalid IP")
    if machine.isdecimal():
        machine += "#"
    for col, value in (("machine", machine), ("channel_id", channel_id), ("key_id", key_id), ("ip", ip)):
        if value:
            clauses.append(col + "=?")
            args.append(value)
    if access_method:
        clause, params = method_filter(access_method)
        clauses.append(clause)
        args.extend(params)
    if status != "all":
        clauses.append(f"({COUNTS[status]})>0")
    return " AND ".join(clauses) or "1", args, status


# Query rows can include multiple results. Filter the counts as well as the rows.
COUNTS = {
    "all": "COALESCE(hits,1)",
    "success": """CASE WHEN mode='query' THEN hits-failures-blocks
                       ELSE blocked IS NULL AND status BETWEEN 200 AND 299 END""",
    "blocked": "CASE WHEN mode='query' THEN blocks ELSE blocked IS NOT NULL END",
    "failed": """CASE WHEN mode='query' THEN failures
                      ELSE blocked IS NULL AND (status>=400 OR key_tail IS NOT NULL) END""",
}


def _members(db):
    # Resolve by immutable membership, including removed accounts. Never
    # substitute the name of a later member who reused the same address.
    return {r["id"]: r["name"] or mailer.mask(r["email"] or "") for r in db.all("""
            SELECT instance_id id,name,email FROM members
            UNION ALL SELECT member_id,name,email FROM removed_members""")}


def safety_details(s, rows):
    """Enrich a single page within the site's display window. A batch can share one request ID."""
    from server import mirror_models
    if not rows:
        return
    db = s.db
    visits = db.all("""SELECT request_id,task_id,ip,member_ref,key_id,machine,worker_id,adapter,
                              account,account_label,channel_id
                       FROM entry_access WHERE request_id IN (SELECT value FROM json_each(?))""",
                    json.dumps([r["request_id"] for r in rows]))
    routes = {(v["request_id"], v["task_id"]): v for v in visits}
    by_request = {}
    for visit in visits:
        by_request.setdefault(visit["request_id"], []).append(visit)
    members, names = _members(db), _names(db)
    channels = {r["id"]: r["name"] for r in db.all("SELECT id,name FROM media_providers")}
    mirror = not s.primary_site() or getattr(db, "mirror_models", None)
    for row in rows:
        rid = row["request_id"]
        route = routes.get((rid, row["task_id"]), {})
        matching = by_request.get(rid, [])
        if not row["task_id"] and len(matching) == 1:
            # Observations precede task creation. Only a single route is unambiguous.
            route = matching[0]
            row["task_id"] = route["task_id"]
        row["ip"] = matching[0]["ip"] if matching else None
        row["access_method"] = canonical_method(row["access_method"])
        row["member_id"] = row["member_id"] or route.get("member_ref")
        row["member_name"] = members.get(row["member_id"])
        if row["key_id"].startswith(("member:", "assist:")):
            # Internal counters are not keys. Never expose their member/email fallback as a key label.
            row["key_id"] = route.get("key_id")
            row["key_name"] = names.get(row["key_id"])
        # Preserve the number seen at lease time, and the provider that actually refused the request.
        row["machine"] = route.get("machine") or row["machine"]
        for field in ("worker_id", "adapter", "channel_id", "account", "account_label"):
            row[field] = row.get(field) or route.get(field)
        cid = row["channel_id"]
        row["channel_name"] = channels.get(cid)
        if cid and cid not in channels:
            row.update(channel_id=None, channel_deleted=True, source=None, account=None, account_label=None)
        if mirror:
            # Legacy provider origins may contain private upstream names or addresses.
            if row["source"] not in ("rule", "classifier", "review", "review_unavailable"):
                row["source"] = None
            if row["account"] not in ("subscription", "api", "relay"):
                row["account"] = None
            if mirror_models.managed_id(cid):
                row.update(channel_name=None, account_label=None, model=None)


def _detail(row, names, members):
    from server import mirror_models

    if mirror_models.managed_id(row["channel_id"]):
        row.update(resolved_model=None, account=None, account_label=None)
    row["key_name"] = names.get(row["key_id"])
    ref = row.pop("member_ref")
    row["member_name"] = row["login_mask"] if row["mode"] == "login" else members.get(ref)
    row["access_method"] = canonical_method(row["access_method"])
    row["first_at"] = row["first_at"] or row["at"]
    row["last_at"] = row["at"]
    row["new_region"] = bool(row["new_region"])
    row["proxy_exit"] = regions.proxy_exit(row["ip"])
    for field in ("hits", "blocks", "failures"):
        row.pop(field)


def _names(db):
    return {r["id"]: r["name"] for r in db.all("""SELECT id,name FROM openai_entry_keys
            UNION ALL SELECT id,name FROM client_keys""")}


def _page(rows, page, limit):
    return dict(items=rows[:limit], page=page, limit=limit, has_more=len(rows) > limit)


def _with_names(result):
    """The fixed names in all four languages, once per code: the page can switch without asking again."""
    result["regions"] = regions.names(row["country"] for row in result["items"])
    return result


def listing(db, query, page, limit, summary=False):
    flush_polls(db)
    where, args, status = query
    count = COUNTS[status]
    blocked = COUNTS["blocked"] if status in ("all", "blocked") else "0"
    with db.conn.reading(display=True):
        names, members = _names(db), _members(db)
        live = {r["id"] for r in db.all("SELECT id FROM media_providers")}
        if summary:
            # Page by most recent visit. The extra IP only establishes has_more:
            # aggregating its history can cost an entire busy terminal's traffic.
            candidates = db.all(f"""SELECT DISTINCT ip FROM entry_access
                   WHERE {where} ORDER BY at DESC,id DESC LIMIT ? OFFSET ?""",
                   *args, limit + 1, (page - 1) * limit)
            result = _page(candidates, page, limit)
            ips = [row["ip"] for row in result["items"]]
            if not ips:
                return result
            # Keep absent metadata out of the DISTINCT sets. A NULL method,
            # unlike a missing member or account, represents a legacy API call.
            rows = db.all(f"""SELECT ip, MAX(country) country, GROUP_CONCAT(DISTINCT key_id) keys,
                          GROUP_CONCAT(DISTINCT machine) machines,
                          GROUP_CONCAT(DISTINCT channel_id) FILTER (WHERE channel_id IS NOT NULL) channel_ids,
                          JSON_GROUP_ARRAY(DISTINCT access_method) access_methods,
                          JSON_GROUP_ARRAY(DISTINCT member_ref)
                            FILTER (WHERE member_ref IS NOT NULL AND mode!='login') members,
                          JSON_GROUP_ARRAY(DISTINCT login_mask) FILTER (WHERE login_mask IS NOT NULL) masks,
                          JSON_GROUP_ARRAY(DISTINCT COALESCE(account_label,account))
                            FILTER (WHERE channel_id IS NULL OR channel_id NOT GLOB 'sm_*') accounts,
                          MAX(new_region) new_region,
                          COUNT(DISTINCT COALESCE(request_id,id)) + SUM(({count})-1) requests,
                          COUNT(DISTINCT COALESCE(request_id,id)) FILTER (WHERE ({blocked})>0)
                            + SUM(MAX(0,({blocked})-1)) blocked,
                          MIN(COALESCE(first_at,at)) first_at, MAX(at) last_at FROM entry_access INDEXED BY access_ip
                          WHERE ip IN ({','.join('?' * len(ips))}) AND {where} GROUP BY ip""", *ips, *args)
            rank = {ip: i for i, ip in enumerate(ips)}
            rows.sort(key=lambda r: rank[r["ip"]])
            for row in rows:
                labels = {members.get(ref) for ref in json.loads(row["members"])}
                labels.update(json.loads(row.pop("masks")))
                row["members"] = sorted(labels - {None, ""})
                row["accounts"] = sorted(set(json.loads(row["accounts"])) - {None, ""})
                row["new_region"] = bool(row["new_region"])
                row["proxy_exit"] = regions.proxy_exit(row["ip"])
                row["access_methods"] = sorted({canonical_method(m) for m in json.loads(row["access_methods"])})
                for field in ("machines", "channel_ids", "keys"):
                    row[field] = sorted(row[field].split(",")) if row[field] else []
                if set(row["channel_ids"]) - live:
                    row["channel_deleted"] = True
                    row["channel_ids"] = [cid for cid in row["channel_ids"] if cid in live]
                row["keys"] = [dict(id=k, name=names.get(k)) for k in row["keys"]]
            result["items"] = rows
            return _with_names(result)
        else:
            rows = db.all(f"""SELECT *,({count}) requests,({blocked}) blocked_count FROM entry_access WHERE {where}
                          ORDER BY at DESC,id DESC LIMIT ? OFFSET ?""", *args, limit + 1, (page - 1) * limit)
            for row in rows:
                _detail(row, names, members)
                if row["channel_id"] and row["channel_id"] not in live:
                    row.update(channel_id=None, channel_deleted=True)
        return _with_names(_page(rows, page, limit))


EXPORT_LIMIT = 100000
COLUMNS = ("at", "request_id", "mode", "key_id", "key_name", "key_tail", "ip", "country",
           "model", "resolved_model", "adapter", "task_id", "machine", "worker_id", "account",
           "channel_id", "status", "error", "blocked", "access_method", "member_name",
           "account_label", "requests", "blocked_count", "first_at", "last_at", "new_region",
           "country_name", "proxy_exit")


def export(db, query, lang="zh"):
    flush_polls(db)
    where, args, status = query
    count = COUNTS[status]
    blocked = COUNTS["blocked"] if status in ("all", "blocked") else "0"
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(COLUMNS)
    yield "\ufeff" + buf.getvalue()
    # Never keep a thread-local reader or the writer lock across an ASGI yield.
    remaining, cursor = EXPORT_LIMIT, None
    since = db.conn.display_since
    while remaining and since == db.conn.display_since:
        after = "AND (at,id)<(?,?)" if cursor else ""
        with db.conn.reading(display=True):
            if not cursor:
                names, members = _names(db), _members(db)
                live = {r["id"] for r in db.all("SELECT id FROM media_providers")}
            rows = db.all(f"""SELECT *,({count}) requests,({blocked}) blocked_count FROM entry_access WHERE {where} {after}
                           ORDER BY at DESC,id DESC LIMIT ?""", *args, *(cursor or ()), min(remaining, 500))
        if not rows:
            break
        buf.seek(0)
        buf.truncate()
        for row in rows:
            _detail(row, names, members)
            if row["channel_id"] and row["channel_id"] not in live:
                row["channel_id"] = "已删除的通道"
            row["country_name"] = regions.name(row["country"], lang)
            writer.writerow(usage_report.csv_field(row[k]) for k in COLUMNS)
        yield buf.getvalue()
        remaining -= len(rows)
        cursor = rows[-1]["at"], rows[-1]["id"]


def install(s):
    @s.app.get("/v1/admin/openai-entry/probe")
    def probe(response: Response, host: str = Query(max_length=253, pattern=r"^[a-z0-9.-]+$"),
              user=Depends(s.admin_auth)):
        if user.get("via") != "session" or not s.onboard.primary_site():
            raise HTTPException(403, "Administrator session required")
        response.headers["Cache-Control"] = "no-store"
        stamp = str(int(time.time()))
        signature = _PROBE_KEY.sign(_probe_message(host, stamp))
        return {"id": f"probe.{stamp}.{signature.hex()}"}

    @s.app.get(BASE)
    def access(user=Depends(s.admin_auth), query=Depends(filters), page: int = Query(1, ge=1, le=1000000),
               limit: int = Query(50, ge=1, le=200)):
        return listing(s.db, query, page, limit)

    @s.app.get(BASE + "/summary")
    def summary(user=Depends(s.admin_auth), query=Depends(filters), page: int = Query(1, ge=1, le=1000000),
                limit: int = Query(20, ge=1, le=100)):
        return listing(s.db, query, page, limit, True)

    @s.app.get(BASE + "/export")
    def download(user=Depends(s.admin_auth), query=Depends(filters)):
        return StreamingResponse(export(s.db, query, i18n.asked.get()), media_type="text/csv",
                                 headers={"Cache-Control": "no-store",
                                          "Content-Disposition": 'attachment; filename="access.csv"'})
