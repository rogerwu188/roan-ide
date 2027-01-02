"""direct answers in OpenAI and Anthropic formats (docs/openai-entry.md).

  GET  /openai/v1/models             POST /openai/v1/chat/completions      an entry key only
  POST /anthropic/v1/messages, /openai/v1/responses (compat_api routes by key)
  GET  /openai/v1/health             no key, says nothing about the pool
  /v1/admin/openai-entry/*           keys, model names, recent requests, hourly numbers (administrators)
  POST /w/openai/lease, /w/openai/{id}/events                              workers (worker/openai_entry.py)

A request never becomes a row in `tasks` and never waits in the dispatch queue. An enabled text channel
can answer directly, without any station. CLI requests still need an idle executor. The dispatch code is only read (eligible, pick_adapter,
the 非编程类 policy row, slots, load); /w/lease is not involved. Live requests are held in this process, the table
openai_requests is the record. No prompt or answer is stored."""
import asyncio
import contextlib
import functools
import hashlib
import hmac
import json
import math
import re
import secrets
import statistics
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from common import config
from common.entry_output import GPTText, OutputConflict
from common.entry_prompt import VERBOSITY, split_messages
from server import retention
from server import channel_budget, entry_access, release_calls, settlement_admission, site_reset
from server import (attach, compat_api, compat_formats, dispatch_policy, mirror_models, source_policy, entry_images, entry_sessions, entry_usage, entry_wire,
                    model_gateway, model_policy, safety_policy, site_brand, task_models, usage_costs, usage_report)

SCHEMA = """
CREATE TABLE IF NOT EXISTS openai_entry_keys(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, hint TEXT NOT NULL,
  concurrency INT NOT NULL, created_by TEXT, created_at TEXT NOT NULL, disabled_at TEXT NULL);
CREATE TABLE IF NOT EXISTS openai_requests(
  id TEXT PRIMARY KEY, at TEXT NOT NULL, key_id TEXT NOT NULL, model TEXT, adapter TEXT NULL, worker_id TEXT NULL,
  machine TEXT NULL, stream INT, queue_ms INT NULL, first_ms INT NULL, total_ms INT NULL,
  input_tokens INT NULL, output_tokens INT NULL, estimated INT, status INT NULL, error TEXT NULL);
CREATE INDEX IF NOT EXISTS openai_requests_at ON openai_requests(at);
CREATE INDEX IF NOT EXISTS openai_requests_key_at ON openai_requests(key_id,at);
CREATE TABLE IF NOT EXISTS openai_entry_stalls(
  host TEXT PRIMARY KEY, last_at TEXT NOT NULL, demote_until TEXT);
CREATE TABLE IF NOT EXISTS public_task_usage(
  key_id TEXT PRIMARY KEY, day TEXT NOT NULL, requests INTEGER NOT NULL, last_used_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS openai_entry_models(
  name TEXT PRIMARY KEY, target TEXT NOT NULL, updated_by TEXT, updated_at TEXT NOT NULL);
"""
PREFIX = {"codex": "codex", "claude": "claude_code", "gemini": "gemini"}
CLI = ("codex", "claude_code")     # Gemini: through an API channel only, never anyone's personal subscription
PUBLIC = {v: k for k, v in PREFIX.items()}
KEEP_DAYS = 3
# A metered request can include both split and total-only invocations. The
# receipt is always the last response, never a synthetic aggregate receipt.
REQUEST_TOKENS = """COALESCE(metered_tokens,input_tokens+output_tokens,
    CASE WHEN json_valid(usage_receipt) THEN json_extract(usage_receipt,'$.total_only') END)"""
KEY_PREFIX = "roan-oe-"
DEFAULT_CONCURRENCY = 5
MAX_BODY = 4 * 1024 * 1024
POLL_S = 25
SEEN_S = 60            # a worker is on this lane while its last poll is at most this old
ACK_S = 5.0            # an executor that does not report back this fast after the hand-over is passed over
REPORT_TIMEOUT_S = 15.0  # no report at all, including the worker's two-second empty reports
STALL_COOLDOWN_S = 30.0  # a worker that stopped reporting altogether
STALL_WINDOW_S = 3600
DEMOTE_S = 1800
STALLS = ("lost", "silent")
LOOK_S = 0.4           # while everything is busy: how often to look again
IDLE_S = 120.0         # nothing new for this long in the middle of an answer
TOTAL_S = 900.0        # a whole answer; with high reasoning effort LONG_S: a small game took ten minutes at ultra
COOLDOWN_S = 300.0     # after an executor said its quota / login is used up, for this lane only
TOOL_FIRST_S = 120.0   # tool declarations and a whole coding session come in front of every answer
USED = {"model", "stream", "stream_options", "user", "safety_identifier", "tools", "tool_choice"}
USED_BY = {entry_wire.CHAT: {"messages", "n", "reasoning_effort", "parallel_tool_calls", "functions", "function_call"},
           entry_wire.MESSAGES: {"messages", "system", "reasoning_effort"},
           entry_wire.RESPONSES: {"input", "instructions", "reasoning", "parallel_tool_calls", "store"}}
OUTPUT_LIMITS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
CLAUDE_COMPAT = 8192
# Messages output only. Use the existing API test client's 16k request for the site's
# explicitly listed 5.x models, without inferring a provider maximum from a price or context window.
CLAUDE_OUTPUT = {
    "claude-opus-5-6": 16000, "claude-opus-5-5": 16000, "claude-sonnet-5-6": 16000, "claude-fable-5-2": 16000,
    "claude-opus-4-6": 128000, "claude-sonnet-4-6": 64000,
    "claude-opus-4-5": 64000, "claude-sonnet-4-5": 64000, "claude-haiku-4-5": 64000,
}
# GPT thinks before the first word: the longer, the higher the reasoning effort. Meanwhile the caller gets a sign of life
# (BEAT_S), because proxies on the way (Cloudflare: 100 s) hang up on a silent answer.
FIRST_S = {"high": 180.0, "xhigh": 600.0, "ultra": 600.0}
LONG_S = {"high": 1800.0, "xhigh": 3600.0, "ultra": 3600.0}
KEEP = ": keep-alive\n\n"
EARLY_S = 40.0         # no word after this long: the response starts without one
BEAT_S = 20.0          # and gets something a reader skips this often: an SSE comment, white space before JSON
TRIAL_S = 1.0          # the test page shows at once who answers. Everybody else gets a status code while there can be one
TRIAL_PART_S = 35.0    # renew the browser connection before a one-minute proxy cut-off, even during continuous output
TRIAL_GRACE_S = 15.0   # how long an abandoned test can occupy its slot between connections
trials: dict = {}      # opaque continuation token -> live administrator's test, never a public API call

s = None                      # server.app
stations: dict = {}           # worker_id -> Station
jobs: dict = {}               # request id -> Job
key_load: dict = {}           # key id -> requests in progress
waiting_sessions = entry_sessions.Sessions()
cooldown: dict = {}           # (host, adapter) -> monotonic time
_pruned = 0.0


def seconds(name: str, default: float) -> float:
    try:
        value = float(config.get(name))
        return value if math.isfinite(value) and value >= 0 else default
    except (TypeError, ValueError):
        return default


def queue_s() -> float:
    return seconds("AGENT_RUNTIME_OPENAI_ENTRY_QUEUE_SECONDS", 5.0)


def first_token_s(effort=None) -> float:
    return seconds("AGENT_RUNTIME_OPENAI_ENTRY_FIRST_TOKEN_SECONDS", FIRST_S.get(effort, 60.0))


def gpt_effort(asked=None) -> str:
    """GPT's reasoning effort: what the caller asked for where this site allows it, else the site's own choice
    (设置 › 可用模型). Its administrator decides, so an effort that is switched off is not an error."""
    g = task_models.group(s, "codex")
    return asked if asked in g["allowed_efforts"] else g["default_effort"]


def init(db) -> None:
    db.conn.executescript(SCHEMA + entry_usage.SCHEMA + safety_policy.SCHEMA)
    safety_policy.upgrade(db)
    db.run("INSERT OR IGNORE INTO meta(key,value) VALUES('entry_safety_secret',?)", secrets.token_hex(32))
    db.entry_safety_secret = bytes.fromhex(db.one("SELECT value FROM meta WHERE key='entry_safety_secret'")["value"])
    entry_access.init(db)
    db.safety_windows = {}
    columns = {r["name"] for r in db.all("PRAGMA table_info(openai_entry_keys)")}
    for name, spec in (("allowed_models", "TEXT NOT NULL DEFAULT '[]'"), ("daily_tokens", "INTEGER NOT NULL DEFAULT 0"),
                       ("account", "TEXT NOT NULL DEFAULT 'all'"), ("last_used_at", "TEXT")):
        if name not in columns:
            db.run(f"ALTER TABLE openai_entry_keys ADD COLUMN {name} {spec}")
    if "last_used_at" not in columns:
        db.run("""UPDATE openai_entry_keys SET last_used_at=(
                   SELECT MAX(at) FROM openai_requests WHERE key_id=openai_entry_keys.id)""")
    if not db.one("SELECT 1 FROM pragma_table_info('openai_requests') WHERE name='usd'"):
        db.run("ALTER TABLE openai_requests ADD COLUMN usd REAL")
    if not db.one("SELECT 1 FROM pragma_table_info('openai_requests') WHERE name='platform'"):
        db.run("ALTER TABLE openai_requests ADD COLUMN platform TEXT")
    columns = {r["name"] for r in db.all("PRAGMA table_info(openai_requests)")}
    for name, spec in (("retry_from", "TEXT"), ("retry_machine", "TEXT"), ("retry_reason", "TEXT"),
                       ("retry_wait_ms", "INTEGER"), ("retry_kind", "TEXT"), ("retry_usage", "TEXT"),
                       ("max_event_gap_ms", "INTEGER"), ("reasoning_tokens", "INTEGER"),
                       ("usage_receipt", "TEXT"), ("metered_tokens", "INTEGER"), ("metered_hash", "TEXT")):
        if name not in columns:
            db.run(f"ALTER TABLE openai_requests ADD COLUMN {name} {spec}")
    if not db.one("SELECT 1 FROM pragma_table_info('openai_requests') WHERE name='usage_recorded'"):
        db.run("ALTER TABLE openai_requests ADD COLUMN usage_recorded INTEGER NOT NULL DEFAULT 0")
    db.run("""CREATE INDEX IF NOT EXISTS openai_metered_request ON openai_requests(metered_hash)
              WHERE metered_hash IS NOT NULL""")
    db.run("""CREATE INDEX IF NOT EXISTS openai_usage_pending ON openai_requests(at)
              WHERE status=200 AND usage_recorded=0""")
    db.run("""CREATE INDEX IF NOT EXISTS openai_interrupted_pending ON openai_requests(at)
              WHERE usage_receipt IS NOT NULL AND status IN (499,500,503,504)""")
    # a request lives in the process that took it: whatever an earlier process left open has ended
    db.run("UPDATE openai_requests SET status=500, error='server_restarted' WHERE status IS NULL")


def backfill_usage(db, stop=None):
    entry_usage.backfill(db, s.now(-KEEP_DAYS * 86400), stop)


def prune(force: bool = False) -> None:
    global _pruned
    if force or time.monotonic() - _pruned > 600:
        _pruned = time.monotonic()
        retention.prune(s.db, "openai_requests", "at<?", s.now(-KEEP_DAYS * 86400))
        if force:  # regular access retention runs off the request path in the reaper
            entry_access.prune(s)
        retention.prune(s.db, "openai_entry_stalls", "last_at<?", s.now(-STALL_WINDOW_S))
        try:
            safety_policy.prune(s)
        except Exception as exc:
            safety_policy.LOG.warning("Safety pruning failed (%s)", type(exc).__name__)


class Station:
    def __init__(self, wid: str, host: str):
        self.wid, self.host = wid, host
        self.adapters: dict = {}         # adapter -> models its CLI offers (None: whatever the catalog says)
        self.assist = False
        self.warm = set()
        self.images = False
        self.tools = False               # True or the adapters that hand on a caller's tools
        self.trial_isolation = False
        self.seen = 0.0
        self.used = 0.0
        self.waiter: Optional[asyncio.Future] = None


class Job:
    def __init__(self, rid: str, messages: list):
        self.id, self.messages = rid, messages
        self.worker_id = self.host = self.adapter = self.model = None
        self.q: asyncio.Queue = asyncio.Queue()
        self.acked = asyncio.Event()
        self.seq = 0
        self.last_report = self.cli_silent_s = None
        self.retry_from = None
        self.unavailable_hosts = set()
        self.retry_machine = self.retry_reason = self.retry_wait_ms = self.retry_kind = self.retry_usage = None
        self.restart_allowed = False
        self.model_seen = self.max_event_gap_ms = self.lease_at = None
        self.worker_usage = {}
        self.cancelled = False
        self.receipt = self.channel = self.site_factor = None
        self.direct = self.source = None
        self.direct_progress_at = None
        self.quota_member = None
        self.assist = self.effort = None
        self.source_counted, self.plan_version = False, None
        self.answer_plan = self.gateway_plan = None
        self.entry_key = self.digest = self.safety_identifier = self.refusal = None
        self.safety_request_id = rid
        self.prompt_size = None
        self.output_limits = {}
        self.daily_remaining = None
        self.stop_reason = "end_turn"
        self.beat_at = 0.0
        self.waiting = None     # the station session that made the calls this request brings results for
        self.tools = None       # entry_wire.Tools where this request needs a source that can relay tools

    def prompt_estimate(self, images=True):
        size = sum(estimate(entry_wire.message_text(m)) for m in self.messages)
        if images:
            size += sum(len(m.get("images", ())) for m in self.messages) * channel_budget.IMAGE_TOKENS
        return size + (estimate(self.tools.text()) if self.tools else 0)

    def claude_max_tokens(self, model):
        if self.assist:
            return CLAUDE_COMPAT
        limit = CLAUDE_OUTPUT.get(model_policy.canonical(model), CLAUDE_COMPAT)
        for name, value in self.output_limits.items():
            if value is None:
                raise Refuse(400, "invalid_request_error", f"{name} must be a positive integer below 2^53.")
            limit = min(limit, value)
        if self.daily_remaining is not None:
            # As with admission, this is a snapshot. Only the final receipt knows the exact prompt cost.
            prompt = self.prompt_estimate()
            if prompt >= self.daily_remaining:
                raise daily_token_limit(int(time.time()))
            limit = min(limit, self.daily_remaining - prompt)
        return limit

    @property
    def finish_reason(self):
        if self.stop_reason == "tool_use":
            return "function_call" if self.tools and self.tools.legacy else "tool_calls"
        return "length" if self.stop_reason != "end_turn" else "stop"

    def beat(self):
        """The source is at work without anything to show. Keeps the idle clock of a tool request honest."""
        now = time.monotonic()
        if now - self.beat_at > 1:
            self.beat_at = now
            self.q.put_nowait({"beat": True})

    def provider_block(self, category, origin):
        """Record at receipt, even if the caller disconnects before reading the error."""
        if self.refusal:
            return
        category = category if category in safety_policy.CATEGORIES else "illegal"
        try:
            machine, worker, account, channel = entry_access._route(
                self.source, self.machine(), self.worker_id, self.channel)
            key = self.entry_key | dict(machine=machine, worker_id=worker, adapter=self.adapter,
                                        account=account or origin, channel_id=channel)
            self.refusal = safety_policy.record(s, key, "model", self.safety_request_id, self.model, category,
                                                safety_policy.PROVIDER_RULE, "provider", digest=self.digest, origin=origin)
        except Exception as exc:
            safety_policy.LOG.warning("Provider block recording failed for %s (%s)", self.id, type(exc).__name__)
            self.refusal = safety_policy.Refusal(self.safety_request_id, category, "safety_provider")
        self.q.put_nowait({"refusal": self.refusal})

    def machine(self):
        if not self.worker_id:
            return None
        num = s.machine_row(self.host)["num"]
        return f"{num}#" if num is not None else "unnumbered"

    def release_worker(self, reason):
        # Old reports now get cancel, even while waiting for a replacement.
        self.retry_from = self.worker_id
        self.retry_machine = self.machine()
        self.retry_reason = reason
        self.retry_wait_ms = round((time.monotonic() - self.lease_at) * 1000)
        self.retry_usage = self.worker_usage
        if self.worker_usage:
            entry_usage.record_attempt(s.db, self.id, self.adapter, self.model, self.channel,
                                       self.worker_usage, self.worker_id)
        # Pre-upgrade workers already tried a second CLI. Never replay an unconfirmed loss locally.
        self.restart_allowed = not self.assist and reason == "silent" and self.model_seen is False
        self.worker_id = None
        self.last_report = self.cli_silent_s = None
        self.model_seen = None
        self.worker_usage = {}
        self.seq = 0
        self.q = asyncio.Queue()
        self.acked.clear()
        s.db.lease_wakeup.notify()


class Refuse(Exception):
    """reason: what the request record says when the caller is told less."""
    def __init__(self, status: int, code: str, message: str, retry: Optional[int] = None, reason: Optional[str] = None):
        super().__init__(message)
        self.status, self.code, self.retry, self.reason = status, code, retry, reason or code


ERROR_TYPE = {400: "invalid_request_error", 401: "authentication_error", 429: "rate_limit_error", 504: "timeout_error"}


def error_body(e: Refuse, anthropic=False) -> dict:
    return ({"type": "error"} if anthropic else {}) | {"error": {"message": str(e), "type": ERROR_TYPE.get(e.status, "api_error"), "code": e.code}}


def no_route(message: str, retry: int = 60, reason: Optional[str] = None) -> Refuse:
    return Refuse(503, "no_available_route", message, retry=retry, reason=reason)


def provider_error(rid: str, reason: str) -> Refuse:
    """A fault inside the pool. The caller gets the request id only; what happened is in the record."""
    return Refuse(424, "provider_error", f"Provider error (request id: {rid})", reason=reason)


def daily_token_limit(now: int) -> Refuse:
    return Refuse(429, "account_concurrency_limit", "Daily token limit reached. Resets at 00:00 UTC.",
                  retry=86400 - now % 86400, reason="daily_token_limit")


def check_member(mid):
    if mid:
        try:
            s.member_quota.require(s.db, mid)
        except HTTPException as exc:
            raise Refuse(exc.status_code, exc.detail["error_code"], exc.detail["error_msg"]) from None


def check_settlement(db) -> None:
    from server import site_plan
    if stopped := site_plan.admission(db):
        raise no_route(site_plan.words(stopped, db)[1], reason=stopped)
    reason = settlement_admission.balance_reason(db)
    if reason is None:
        return
    if reason == settlement_admission.INSUFFICIENT:
        raise Refuse(402, "settlement_balance_insufficient", "Insufficient balance.", reason=reason)
    # Only a confirmed shortfall is a billing error. Never forward diagnostic details.
    raise no_route("Service temporarily unavailable. Please try again later.", reason=reason)


def echo(request: Request) -> dict:
    """The caller's own request id, handed back as it came."""
    value = request.headers.get("x-request-id")
    return {"X-Request-Id": value} if value else {}


def error_response(e: Refuse, headers: Optional[dict] = None, anthropic=False) -> JSONResponse:
    h = dict(headers or {})
    if e.retry is not None:
        h["Retry-After"] = str(e.retry)
    return JSONResponse(error_body(e, anthropic), status_code=e.status, headers=h)


# ------------------------------------------------------------------ keys

MODEL_KEY_MESSAGE = "该密钥仅用于模型接口。Use this model key at /openai/v1/chat/completions, /openai/v1/responses or /anthropic/v1/messages."
TASK_KEY_MESSAGE = "该密钥仅用于提交任务。Use this task key at /v1/openai or /v1/anthropic."


def request_id() -> str:
    return "oe_" + uuid.uuid4().hex[:24]


def request_headers(request: Request) -> dict:
    return {"X-Roan-Request-Id": request_id(), "Cache-Control": "no-store", **echo(request)}


def entry_key(request: Request, anthropic=False) -> dict:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    values = (token if scheme.lower() == "bearer" else "", request.headers.get("x-api-key", ""))
    if anthropic:
        values = (compat_api.credential(request, True),)  # same precedence as alias routing
    for value in values:
        value = value.strip()
        if value.startswith(KEY_PREFIX) and (row := s.db.one(
                "SELECT * FROM openai_entry_keys WHERE token_hash=? AND disabled_at IS NULL", s.token_hash(value))):
            entry_access.key(row["id"])
            return row
    if any(v.strip().startswith(s.CLIENT_KEY_PREFIX) for v in values):
        raise Refuse(401, "authentication_error", TASK_KEY_MESSAGE)
    raise Refuse(401, "authentication_error", "Missing, unknown or disabled entry key.")


def enabled() -> bool:
    return bool(s.db.one("SELECT 1 FROM openai_entry_keys WHERE disabled_at IS NULL LIMIT 1")) or s.assist.enabled(s.db)


# ------------------------------------------------------------------ the request

def parse(body: Any, anthropic=False, shape=None) -> dict:
    """{model, messages, tools, stream, include_usage, ignored} or Refuse(400). Only what would change the answer and
    cannot be done is refused. Everything else a client sends is listed in X-Roan-Ignored."""
    shape = shape or (entry_wire.MESSAGES if anthropic else entry_wire.CHAT)
    if not isinstance(body, dict):
        raise Refuse(400, "invalid_request_error", "The request body must be a JSON object.")
    n = body.get("n")
    if shape == entry_wire.CHAT and n is not None and (type(n) is not int or n != 1):
        raise Refuse(400, "unsupported_parameter", "n must be 1.")
    if shape == entry_wire.CHAT and isinstance(body.get("modalities"), list) and "text" not in body["modalities"]:
        raise Refuse(400, "unsupported_parameter", "modalities: only text is supported.")
    if body.get("stream") is not None and not isinstance(body["stream"], bool):
        raise Refuse(400, "invalid_request_error", "stream must be a boolean.")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise Refuse(400, "invalid_request_error", "model is required.")
    try:
        messages, tools = entry_wire.parse(body, shape)
    except entry_wire.Bad as exc:
        raise Refuse(400, exc.code, str(exc)) from None
    if not any(m["role"] == "tool" or m["role"] == "user" and m["content"].strip() for m in messages):
        raise Refuse(400, "invalid_request_error", "messages needs a user message with text.")
    options = body.get("stream_options")
    # Keep only validated integers or an invalid marker. Only a direct Claude route
    # consumes these parameters. Other routes still list them in X-Roan-Ignored.
    limits = {k: n if type(n) is int and 0 < n < 2**53 else None
              for k in OUTPUT_LIMITS if (n := body.get(k)) is not None}
    harmless = {k for k in ("logprobs", "modalities") if body.get(k) in (False, ["text"])}
    ignored = sorted(k for k, v in body.items() if k not in USED | USED_BY[shape] | harmless and v is not None)
    effort = body.get("reasoning_effort")
    if shape == entry_wire.RESPONSES:
        effort = body["reasoning"].get("effort") if isinstance(body.get("reasoning"), dict) else None
    return {"model": model, "messages": messages, "stream": bool(body.get("stream")),
            "tools": tools, "relay": entry_wire.active(messages, tools),
            "effort": effort if isinstance(effort, str) else None, "output_limits": limits,
            "include_usage": isinstance(options, dict) and options.get("include_usage") is True,
            "ignored": list(dict.fromkeys(tools.ignored)) + ignored}


def ignored_header(names: list) -> dict:
    clean = [n for n in names if re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", n)][:20]
    return {"X-Roan-Ignored": ", ".join(clean)} if clean else {}


async def read_json(request: Request, image_limit: int) -> tuple[Any, int]:
    # Reserve base64 space only for validated image blocks. Non-image content still has the original limit.
    limit = MAX_BODY + 4 * ((image_limit + 2) // 3) * attach.MAX_IMAGES
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise Refuse(400, "invalid_request_error", "Request exceeds the inline image limit.")
    try:
        return json.loads(raw), len(raw)
    except (ValueError, RecursionError):
        raise Refuse(400, "invalid_request_error", "The request body is not valid JSON.") from None


# ------------------------------------------------------------------ which executor (reads the dispatch rules only)

API, OTHER = source_policy.API, "other"   # which policy an answer follows: a caller's 对外 API, the site's own assistant 其他任务


def lane(job) -> str:
    return OTHER if job.assist else API


def entry_trial(key):
    return s.auto_open.trial_member(s.db, s.own_dispatch.entry_member(s, key)) if key else False


def probe_task(adapter: Optional[str], *, policy=None, kind="other", entry_key=None) -> dict:
    """A 非编程类 order without repository, session or project, as the dispatch helpers read one. Never stored.
    kind "api": the same order, with the policy of 对外 API where it has its own."""
    api, kind = kind == API, OTHER if kind == API else kind
    t = {r["name"]: None for r in s.db.all("SELECT name FROM pragma_table_info('tasks')")}
    policy = policy or dispatch_policy.for_order(s.db, s.DEFAULT_PROJECT)
    plan = dispatch_policy.freeze_plan(policy, kind)
    version, scope, items = dispatch_policy.freeze(s.db, s.DEFAULT_PROJECT, kind, policy=policy)
    t.update(id="openai-entry", kind="run", status="queued", title="", prompt="", adapter=adapter, task_type=kind,
             policy_items=items, policy_plan=plan, resource_class="light", resource_class_from="explicit", attempt=0, priority=5)
    if entry_key:
        t["submitter_member_id"] = s.own_dispatch.entry_member(s, entry_key)
    if s.own_dispatch.active(s.db):
        # Keys predating membership bindings may still use a direct channel.
        # Never pool their debt with other keys or infer an owner from a name.
        mid = s.own_dispatch.entry_member(s, entry_key)
        t["_own_member"] = mid or "entry:" + str((entry_key or {}).get("id") or "unbound")
    if api:
        t.update(dispatch_policy.api_order(s.db, policy), lane=API)
    return t


def running(worker_id: Optional[str] = None, host: Optional[str] = None, adapter: Optional[str] = None) -> int:
    return sum(1 for j in tuple(jobs.values()) if j.worker_id and (worker_id is None or j.worker_id == worker_id)
               and (host is None or j.host == host) and (adapter is None or j.adapter == adapter))


def offers(st: Station, adapter: str, model: Optional[str]) -> bool:
    if adapter not in st.adapters or cooldown.get((st.host, adapter), 0) > time.monotonic():
        return False
    models = st.adapters[adapter]
    if model is None:
        return auto_model(st, adapter) is not None
    return models is None or model in models


def relays(st: Station, adapter: str) -> bool:
    return st.tools if isinstance(st.tools, bool) else adapter in st.tools


def auto_model(st: Station, adapter: str) -> Optional[str]:
    """What a request that names no model runs on here: the site's default, else the backup. Never another one."""
    models, g = st.adapters[adapter], task_models.group(s, adapter) or {}
    if not g.get("default"):
        return None
    return next((m for m in (g["default"], g["backup"]) if m and (models is None or m in models)), None)


def usable(adapter: Optional[str], model: Optional[str] = None, skip: frozenset = frozenset(), *,
           api_only=False, images=False, tools=False, assist=None, entry_key=None) -> list:
    """[(sort key, idle, station, adapter, the executors that could start it now)] for every machine that could answer: online, open for this lane, in
    the public pool, account not used up. Sorted by policy, then the machine's load, then who waited longest."""
    t, out, cache = probe_task(adapter, kind=OTHER if assist else API, entry_key=entry_key), [], {}
    own = t.get("policy_kind") == API
    if s.own_dispatch.active(s.db):
        t["_own_host"] = s.own_dispatch.entry_host(s, entry_key)
        if not t["_own_host"]:
            return []
    trial = s.auto_open.trial_member(s.db, t.get("submitter_member_id"))
    for wid, st in list(stations.items()):
        if trial and not getattr(st, "trial_isolation", False):
            continue
        if wid in skip or time.monotonic() - st.seen > SEEN_S or (images and not st.images):
            continue
        w = s.db.one("SELECT * FROM workers WHERE id=?", wid)
        if (not w or w["status"] == "offline" or w.get("maintenance_at") or not s.worker_online(w)
                or s.worker_token_kind(wid) == "revoked"):
            continue
        if "_own_host" in t and w["host"] != t["_own_host"]:
            continue
        if s.site_plan.block(s.db, w["host"]):
            continue
        # The entry CLI lane does not receive a task lease or a gateway bearer.
        w["_gateway_poll"] = False
        st.host = w["host"]
        names = [a for a in s.adapters_of(w) if offers(st, a, model) and (not tools or relays(st, a))
                 and (not api_only or s.paid_account(st.host, a))]
        if s.has_feature(w, "slots"):
            slots = s.host_slots(w["host"], names)
            names = [a for a in names if slots[a] > 0]
        mine = w | {"adapters": json.dumps(names)}     # only what this worker has open for the lane
        if not names or not s.pool_candidate(t, mine) or not s.pick_adapter(t, mine, ignore_slots=True):
            continue
        free = names
        if s.has_feature(w, "slots"):
            used = s.host_running(w["host"])
            free = [a for a in names if used.get(a, 0) + running(host=w["host"], adapter=a) < slots[a]]
        pick = None
        if assist and not api_only:
            sub = [a for a in free if not s.paid_account(st.host, a)]
            mine["adapters"] = json.dumps(sub)
            if sub and s.eligible(t, mine):
                pick = s.pick_adapter(t, mine)
        if not pick:
            mine["adapters"] = json.dumps(free)
            pick = s.pick_adapter(t, mine) if free and s.eligible(t, mine) else None
        idle = bool(pick and st.waiter and not st.waiter.done() and s.mem_ok(w, t)
                    and not s.worker_budget(w).slow and s.worker_load(wid) + running(worker_id=wid) < s.configured_worker_cap(w))
        rank = s.policy_rank(t, w, pick) if pick else None
        load = s.spread_host(w["host"], cache)["running"] + running(host=w["host"])
        spare = bool(pick and model is None and auto_model(st, pick) != default_model(pick))
        account = source_policy.account_key(t, w, source_policy.choose(t, mine, pick)) if own and pick else None
        ready = [a for a in free if s.policy_rank(t, mine, a) is not None and source_policy.choose(t, mine, a).ok] if own and idle else []
        out.append(((rank + source_policy.SPARE * spare if rank is not None else 99 + source_policy.SPARE, spare,
                     (account is None, 0 if account is None else account), load, st.used), idle, st, pick, ready))
    if assist:
        return sorted(out, key=lambda x: (not x[3] or s.paid_account(x[2].host, x[3]),
                                          assist not in x[2].warm, not x[2].assist, x[0]))
    demoted = {r["host"] for r in s.db.all("SELECT host FROM openai_entry_stalls WHERE demote_until>?", s.now())}
    return sorted(out, key=lambda x: (x[2].host in demoted, x[0]))


def channel_options(adapter=None, model=None, *, full=False, kind=API, hold=True, entry_key=None, tools=False):
    """The channels 对外 API (kind "other": 其他任务) may use for a direct answer, best first, without reserving a CLI. `full`: also those
    whose places are all taken, or that had their share (`hold`). adapter None: a request that names no model, so only a type that has a default.
    Gemini has no place in the dispatch policy: only when it is named, in 模型接入 order."""
    if adapter == "gemini":
        # A local API-only model is not a way around a platform-locked split.
        if mirror_models.document(s.db) or mirror_models.rule(s.db, kind):
            return
        yield from ((0, adapter, ch) for ch in model_gateway.available(s, adapter)
                    if not (tools and model_gateway.talk_only(ch, model)))
        return
    t = probe_task(adapter, kind=kind, entry_key=entry_key) | {"task_model": model}
    st = source_policy.state()
    plan = st.plan(t) if t.get("policy_kind") == API else None
    for rank, a, ch, source, why in source_policy.direct(t, adapter, st):
        if hold and not why and plan and st.held_back(plan, source):
            why = source_policy.HOLD
        if (a in PUBLIC and (model or default_model(a))
                and not (tools and model_gateway.talk_only(ch, model or default_model(a)))
                and (not why or full and why in (st.capped(source), source_policy.HOLD))):
            yield rank, a, ch


def direct_running() -> dict:
    """source -> answers being written now, by a channel or by a terminal's account. They count towards 同时最多."""
    out: dict = {}
    # The event loop can finish or start a request while a console thread counts.
    for j in tuple(jobs.values()):
        source = j.source if j.direct and not j.direct.done() else j.source if j.worker_id else None
        if source:
            out[source] = out.get(source, 0) + 1
    return out


def channel_sources(adapter, kind=API):
    """Every channel 对外 API (kind "other": 其他任务) could use now, whatever model it has."""
    if adapter == "gemini":
        return list(channel_options(adapter, kind=kind))
    plan = probe_task(adapter, kind=kind)
    return [(rank, a, ch) for rank, a, ch, _, why in source_policy.direct(plan, adapter, every=True) if a in PUBLIC and not why]


def channel_models(adapter, channels=None, kind=API):
    """{name: its target} the channels add to the ticked list: a default or an alias, only when what it stands for is
    ticked."""
    g, names = task_models.group(s, adapter), {}
    for ch in channels if channels is not None else [ch for _, _, ch in channel_sources(adapter, kind)]:
        for name in [ch["default_model"], *ch["model_map"]]:
            target = ch["model_map"].get(name, name)
            if (name and len(name) <= 80 and task_models.MODEL_RE.fullmatch(name)
                    and all(model_policy.permits_exactly(g, n) for n in (name, target) if model_policy.kind_of_name(n))
                    and any(model_policy.kind_of_name(n) for n in (name, target))):
                names.setdefault(name, target)
    return names


def sold(channels, name) -> bool:
    """A channel lists or maps the model. The names agy uses (gemini-4-neon-high) are not all sold by the API."""
    return any(name in ch["model_map"] or any(model_policy.canonical(i) == model_policy.canonical(name) for i in ch["ids"])
               for ch in channels)


def request_scope(job, auto) -> list:
    """The range of one direct request, like an order's: default, backup, the model it names and what that stands for."""
    g = task_models.group(s, job.adapter)
    if auto:
        return model_policy.scope(g)
    return [*model_policy.scope(g, job.model), channel_models(job.adapter, kind=lane(job)).get(job.model, job.model)]


def channel_body(job):
    """Translate only validated entry messages. Never pass client headers, hosted tools or remote image URLs."""
    body = dict(model=job.model, stream=True)      # a long answer in one piece can be cut off on the way
    if job.tools:
        if job.adapter == "claude_code":
            return body | entry_wire.claude_body(job.messages, job.tools) | {"max_tokens": job.claude_max_tokens(job.model)}
        if job.adapter == "gemini":
            return body | entry_wire.gemini_body(job.messages, job.tools)
        body |= entry_wire.responses_body(job.messages, job.tools)
        if job.effort:
            body |= dict(text={"verbosity": VERBOSITY},
                         reasoning={"effort": "xhigh" if job.effort == "ultra" else job.effort, "context": "all_turns"})
        return body
    if job.adapter == "codex" and job.effort:
        # app-server renders baseInstructions as a developer message. Its Astra catalog maps
        # ultra to xhigh for the main model, with delegation disabled on this entry.
        system, prompt = split_messages(job.messages)
        content = [dict(type="input_image", image_url=f"data:{im['media_type']};base64,{im['data']}")
                   for m in job.messages for im in m.get("images", [])]
        content.append(dict(type="input_text", text=prompt))
        return dict(body, store=False, text={"verbosity": VERBOSITY},
                    reasoning={"effort": "xhigh" if job.effort == "ultra" else job.effort, "context": "all_turns"},
                    input=[dict(type="message", role="developer", content=[dict(type="input_text", text=system)]),
                           dict(type="message", role="user", content=content)])
    claude = job.adapter == "claude_code"
    system, messages = [], []
    for m in job.messages:
        if claude and m["role"] == "system":
            system.append(m["content"])
            continue
        content = m["content"]
        if images := m.get("images"):
            if claude:
                content = [{"type": "text", "text": content}] + [
                    {"type": "image", "source": image} for image in images]
            else:
                content = [{"type": "input_text", "text": content}] + [
                    {"type": "input_image", "image_url": f"data:{im['media_type']};base64,{im['data']}"}
                    for im in images]
        messages.append(dict(role=m["role"], content=content))
    if job.adapter == "gemini":
        body["messages"] = [dict(role=m["role"], content=[{"type": "text", "text": m["content"]}] + [
            {"type": "image_url", "image_url": {"url": f"data:{im['media_type']};base64,{im['data']}"}}
            for im in m["images"]] if m.get("images") else m["content"]) for m in job.messages]
        body["stream_options"] = {"include_usage": True}
    elif claude:
        body.update(messages=messages, max_tokens=job.claude_max_tokens(job.model))
        if system:
            body["system"] = "\n".join(system)
    else:
        body.update(input=messages, store=False)
    return body


class _ResponsePrefix:
    """Check later snapshots without retaining another copy of the streamed part."""
    def __init__(self):
        self.length = 0
        self.hasher = hashlib.sha256()

    def append(self, text):
        self.length += len(text)
        self.hasher.update(text.encode())

    def suffix(self, text):
        if len(text) < self.length or hashlib.sha256(text[:self.length].encode()).digest() != self.hasher.digest():
            raise OutputConflict
        return text[self.length:]


class ResponsesText:
    """Match Responses snapshots to the same response, output item and content part."""
    def __init__(self):
        self.response_id = None
        self.sequence, self.fingerprint = -1, None
        self.items, self.positions = [], {}
        self.last_index = -1
        self.text = GPTText(prefix=_ResponsePrefix)
        self.incomplete = False
        self.reasoning_index, self.reasoning_id = -1, None
        self.reasoning_parts = {}
        self.calls = None           # entry_wire.ResponseCalls where the request has tools
        self.call_events = []

    def replayed(self, event):
        """Sequence numbers cover the whole response, including non-text events."""
        if "sequence_number" not in event:
            return False
        number = event["sequence_number"]
        if type(number) is not int or number < 0 or number < self.sequence:
            raise OutputConflict
        # Only the latest numbered event can repeat. Never retain its body or reasoning.
        fingerprint = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).digest()
        if number == self.sequence:
            if fingerprint != self.fingerprint:
                raise OutputConflict
            return True
        self.sequence, self.fingerprint = number, fingerprint
        return False

    def parse(self, event, streaming):
        if not isinstance(event, dict):
            raise OutputConflict
        if self.replayed(event):
            return None
        kind = event.get("type")
        record = event.get("response", event)
        if not isinstance(record, dict):
            raise OutputConflict
        final = kind in ("response.completed", "response.incomplete")
        if streaming:
            final = final or kind == model_gateway.DONE
        else:
            # A JSON answer can be a response object or a terminal event, never a progress event.
            if not final and kind not in (None, "response"):
                raise OutputConflict
            if record.get("object", "response") != "response":
                raise OutputConflict
            final = True
        if self.calls:
            self.call_events = list(self.calls.feed(event, record, final))
        return record, self.read(event, record, final), final

    def reasoning_progress(self, event):
        """Only after parse has checked response identity, errors and sequence replays.
        Keep item and part positions only. An unnumbered delta can prove a new part once."""
        kind = event.get("type")
        index = event.get("output_index")
        if self.text.last is not None or self.incomplete or type(index) is not int or index < 0:
            return False
        item_event = kind in ("response.output_item.added", "response.output_item.done")
        if item_event:
            item = event["item"]
            status = "in_progress" if kind.endswith(".added") else "completed"
            if (item.get("type") != "reasoning" or item.get("status", status) != status
                    or "summary" in item and not isinstance(item["summary"], list)):
                return False
            name, part = item.get("id"), 0
        elif kind in ("response.reasoning_summary_part.added", "response.reasoning_summary_text.delta",
                      "response.reasoning_text.delta"):
            name = event.get("item_id")
            part = event.get("content_index" if kind == "response.reasoning_text.delta" else "summary_index")
            if type(part) is not int or part < 0:
                return False
            # A new part starts empty. For deltas check only type and length, never the text.
            if kind.endswith(".added"):
                summary = event.get("part")
                if (not isinstance(summary, dict) or summary.get("type") != "summary_text"
                        or not isinstance(summary.get("text"), str)):
                    return False
            elif not isinstance(event.get("delta"), str) or not len(event["delta"]):
                return False
        else:
            return False
        if not isinstance(name, str) or not name.strip() or index < self.reasoning_index:
            return False
        if index > self.reasoning_index:
            # A delta must not repurpose an existing message/tool slot or move an item.
            if name == self.reasoning_id or not item_event and (
                    ("index", index) in self.positions or ("id", name) in self.positions):
                return False
            self.reasoning_index, self.reasoning_id = index, name
            self.reasoning_parts.clear()
        if name != self.reasoning_id or "response.output_item.done" in self.reasoning_parts:
            return False
        last = self.reasoning_parts.get(kind, -1)
        if part < last or part == last and not (kind.endswith(".delta") and "sequence_number" in event):
            return False
        self.reasoning_parts[kind] = part
        return True

    def message(self, index, name, visible=True):
        # Some events carry only one of the two identifiers. Bind both whenever available.
        if index is None and name is None:
            index = 0
        if index is not None and (type(index) is not int or index < 0):
            raise OutputConflict
        if name is not None and (not isinstance(name, str) or not name):
            raise OutputConflict
        refs = [(k, v) for k, v in (("index", index), ("id", name)) if v is not None]
        order = next((self.positions[r] for r in refs if r in self.positions), len(self.items))
        new = order == len(self.items)
        if new:
            # A bare id cannot disambiguate an earlier index-only message (or vice versa).
            if visible and len(refs) == 1 and any(i["visible"] and refs[0][0] not in i for i in self.items):
                raise OutputConflict
            self.items.append({"visible": visible})
        item = self.items[order]
        if item["visible"] != visible:
            raise OutputConflict
        if visible and index is not None and "index" not in item:
            if new and index < self.last_index:
                raise OutputConflict
            self.last_index = max(self.last_index, index)
        for k, v in refs:
            if item.setdefault(k, v) != v or self.positions.setdefault((k, v), order) != order:
                raise OutputConflict
        return order

    def parts(self, index, item, *, added=False):
        if not isinstance(item, dict):
            raise OutputConflict
        visible = item.get("type", "message") == "message" and item.get("role", "assistant") == "assistant"
        order = self.message(index, item.get("id"), visible)
        if not visible or added:
            return order, []
        if item.get("status") == "incomplete":
            self.incomplete = True
        elif item.get("status", "completed") != "completed":
            raise OutputConflict
        content = item.get("content", [])
        if not isinstance(content, list) or any(not isinstance(p, dict) for p in content):
            raise OutputConflict
        parts = [((order, i), part.get("text")) for i, part in enumerate(content)
                 if part.get("type") in ("output_text", "text")]
        return order, parts

    def read(self, event, record, final):
        kind = event.get("type")
        for rid in (event.get("response_id"), record.get("id") if final or "response" in event else None):
            if rid is not None:
                if not isinstance(rid, str) or not rid or self.response_id not in (None, rid):
                    raise OutputConflict
                self.response_id = rid
        if kind in ("error", "response.failed", "response.cancelled") or event.get("error") or record.get("error"):
            raise OutputConflict
        if record.get("status") in ("failed", "cancelled"):
            raise OutputConflict
        if kind == "response.incomplete" or record.get("status") == "incomplete" or record.get("incomplete_details"):
            self.incomplete = True
        if final:
            if record.get("status", "completed") not in ("completed", "incomplete"):
                raise OutputConflict
            tail = ""   # response.completed may carry only the receipt
            output = record.get("output", [])
            if not isinstance(output, list):
                raise OutputConflict
            if output:
                parts = (part for i, item in enumerate(output) for part in self.parts(i, item)[1])
                tail = self.text.finish(parts)
            # An id-only delta may have acquired its index from a later snapshot.
            indices = [i["index"] for i in self.items if i["visible"] and "index" in i]
            # With tools an answer can be a call alone, or nothing at all after a result.
            if self.text.last is None and not self.calls or indices != sorted(indices):
                raise OutputConflict
            return tail

        index = event.get("output_index")
        if kind in ("response.output_item.added", "response.output_item.done"):
            item = event["item"]
            if event.get("item_id", item.get("id")) != item.get("id"):
                raise OutputConflict
            order, parts = self.parts(index, item, added=kind == "response.output_item.added")
            if kind == "response.output_item.done" and "content" in item:
                return self.text.finish(parts, message=order)
            return ""
        if kind in ("response.content_part.added", "response.content_part.done"):
            part = event["part"]
            if part.get("type") not in ("output_text", "text"):
                return ""
            if kind == "response.content_part.added":
                self.message(index, event.get("item_id"))
                return ""
            text = part.get("text")
        elif kind in ("response.output_text.delta", "response.output_text.done"):
            text = event.get("delta" if kind.endswith(".delta") else "text")
        else:
            return ""
        content = event.get("content_index", 0)
        if type(content) is not int or content < 0:
            raise OutputConflict
        pos = self.message(index, event.get("item_id")), content
        return self.text.write(pos, text, full=kind.endswith(".done"))


async def direct_answer(job, auto):
    """Feed the existing entry formatter. Metering happens once in the shared gateway."""
    claude, gemini = job.adapter == "claude_code", job.adapter == "gemini"
    op = "messages" if claude else "chat/completions" if gemini else "responses"
    plan = probe_task(job.adapter, kind=lane(job), entry_key=job.entry_key)
    grant = dict(adapter=job.adapter, request_id=job.id, soft_model=job.model if auto else None,
                 source_id=job.source, task_type="other", policy_plan=job.gateway_plan or plan["policy_plan"], policy_items=plan["policy_items"],
                 policy_kind=plan.get("policy_kind"),
                 on_source=lambda source: setattr(job, "source", source),
                 model_scope=json.dumps(request_scope(job, auto)))
    if job.assist:
        grant.update(entry_member=True)
    elif job.entry_key:
        grant.update(entry_api=True, safety_identifier=job.safety_identifier)
        if job.adapter == "codex" and job.answer_plan:
            grant["answer_plan"] = job.answer_plan
        if claude:
            grant["entry_claude_limit"] = job.claude_max_tokens
    if job.retry_from:
        grant["single_channel"] = True  # the move from a CLI already consumed this request's one retry
    response = None
    usage, sent, complete = {}, False, False
    gpt = ResponsesText() if job.adapter == "codex" else None
    calls = None
    if job.tools:
        grant["entry_tools"] = True      # never a channel whose model only talks
        calls = entry_wire.ClaudeCalls() if claude else entry_wire.ChatCalls() if gemini else entry_wire.ResponseCalls()
        if gpt:
            gpt.calls = calls

    async def events():
        if isinstance(response, model_gateway.StreamingResponse):
            async for frame in response.body_iterator:
                yield model_gateway.frame_data(frame)
        else:
            yield json.loads(response.body)

    try:
        response = await model_gateway.route(s, grant, lambda: not job.cancelled, op, channel_body(job))
        if auto and grant.get("target_model"):
            job.model = grant["target_model"]
        if response.status_code != 200:
            if job.tools and response.status_code in (400, 413, 422) and b"Request rejected" in response.body:
                raise Refuse(400, "invalid_request_error", "The model provider rejected this request. The conversation may be "
                                                           "too long, or a tool definition is not valid.")
            job.q.put_nowait({"error": "channel"})
            return
        streaming = isinstance(response, model_gateway.StreamingResponse)
        async for event in events():
            if gpt:
                parsed = gpt.parse(event, streaming)
                if parsed is None:
                    continue
                record, text, complete = parsed
                if streaming and job.entry_key and gpt.reasoning_progress(event):
                    job.direct_progress_at = time.monotonic()
                if job.tools and not text and not gpt.call_events and not complete:
                    job.beat()
            else:
                kind = event.get("type")
                record = event.get("message") if kind == "message_start" else event.get("response") or event
            counts = record.get("usage") or (event.get("usage") if gpt else None)
            if isinstance(counts, dict):
                usage.update({k: v for k, v in counts.items() if type(v) is int and 0 <= v < 2**60})
                details = counts.get("completion_tokens_details" if gemini else "output_tokens_details")
                if isinstance(details, dict) and type(details.get("reasoning_tokens")) is int:
                    usage["reasoning_tokens"] = details["reasoning_tokens"]
                details = counts.get("prompt_tokens_details" if gemini else "input_tokens_details")
                if isinstance(details, dict) and type(details.get("cached_tokens")) is int:
                    usage["cached_tokens"] = details["cached_tokens"]
            if gpt:
                if complete and gpt.incomplete:
                    if (record.get("incomplete_details") or {}).get("reason") != "max_output_tokens":
                        raise OutputConflict
                    job.stop_reason = "max_tokens"
                if text:
                    job.q.put_nowait({"text": text})
                for call in gpt.call_events:
                    job.q.put_nowait(call)
                if complete:
                    break
                continue
            delta = event.get("delta")
            if claude and (not streaming or kind in ("message_delta", "message_stop")):
                # The final message_stop normally carries no reason. Keep the preceding message_delta.
                reason = event.get("stop_reason")
                if kind == "message_delta" and isinstance(delta, dict):
                    reason = delta.get("stop_reason", reason)
                if reason in ("max_tokens", "model_context_window_exceeded"):
                    job.stop_reason = reason
            if kind == "content_block_delta" and isinstance(delta, dict) and delta.get("type") == "text_delta":
                text = delta.get("text")
            elif gemini:
                choice = next((c for c in event.get("choices") or [] if isinstance(c, dict)), {})
                part = choice.get("delta") or choice.get("message")
                text = part.get("content") if isinstance(part, dict) else None
            else:
                text = None
            if text and isinstance(text, str):
                sent = True
                job.q.put_nowait({"text": text})
            if calls:
                found = list(calls.feed(event) if claude else calls.feed(part) if gemini and isinstance(part, dict) else ())
                for call in found:
                    job.q.put_nowait(call)
                if not text and not found:
                    job.beat()
            if kind in ("message_stop", "response.completed", "response.incomplete", model_gateway.DONE) or not streaming:
                if not sent and claude:
                    text = "".join(p["text"] for p in record.get("content", [])
                                   if p.get("type") in ("text", "output_text") and isinstance(p.get("text"), str))
                    if text:
                        job.q.put_nowait({"text": text})
                if calls and claude and not calls.any:
                    for block in record.get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            for call in calls.block(block):
                                job.q.put_nowait(call)
                complete = True
                break
        if complete:
            job.receipt = grant.get("receipt")
            reasoning = usage.get("reasoning_tokens")
            if gemini and "prompt_tokens" in usage and "completion_tokens" in usage:   # thinking is billed as output
                inp = usage["prompt_tokens"]
                usage = {"input_tokens": inp,
                         "output_tokens": max(usage["completion_tokens"], (usage.get("total_tokens") or 0) - inp)}
            read, write = usage.get("cached_tokens", 0), 0
            inp = usage.get("input_tokens")
            if claude and inp is not None:      # Anthropic counts what it read from or wrote to its cache beside the input
                read, write = usage.get("cache_read_input_tokens", 0), usage.get("cache_creation_input_tokens", 0)
                inp += read + write
            job.q.put_nowait({"done": True, "usage": {"input": inp, "output": usage.get("output_tokens"),
                                                     "reasoning": reasoning, "cache_read": read, "cache_write": write}})
        else:
            job.q.put_nowait({"error": "channel"})
    except OutputConflict:
        job.q.put_nowait({"error": "failed"})
    except Refuse as exc:
        job.q.put_nowait({"invalid": exc})
    except model_gateway.ProviderBlocked as exc:
        job.model = exc.model
        job.provider_block(exc.category, exc.channel)
    except Exception:
        job.q.put_nowait({"error": "channel"})
    finally:
        if isinstance(response, model_gateway.StreamingResponse):
            await response.aclose()
        if jobs.get(job.id) is job:
            s.db.lease_wakeup.notify()  # direct_running stops counting this answer when this task returns


def model_ids(key: Optional[dict] = None) -> list:
    """What can be answered now. A busy executor counts, an offline or used-up one does not."""
    catalog, out, auto = task_models.catalog(s), [], False
    rule = mirror_models.rule(s.db, API)
    closed = False
    for name, adapter in PREFIX.items():
        ready = [] if closed else [x[2] for x in usable(adapter, api_only=bool(key and key["account"] == "api"), entry_key=key)]
        channels = [ch for _, _, ch in channel_options(adapter, hold=False, entry_key=key)]
        out += [f"{name}/{m}" for m in [*catalog[adapter], *channel_models(adapter, channels)]
                if (sold(channels, m) if adapter == "gemini" else channels) or any(offers(st, adapter, m) for st in ready)]
        auto |= bool(adapter in CLI and default_model(adapter) and (channels or any(offers(st, adapter, None) for st in ready)))
    names = [m["name"] for m in mappings() if m["target"] in out]
    ids = list(dict.fromkeys((["auto"] if auto else []) + out + names))
    allowed = json.loads(key["allowed_models"]) if key else []
    return [m for m in ids if not allowed or m in allowed]


def permitted_models() -> list:
    """Every model a key of this site may be limited to: what the administrator ticked, for each kind the site has an
    account or a channel for. A quiet machine or a spent quota takes none off the list."""
    catalog, mine, out, auto = task_models.catalog(s), model_policy.signed_in(s), [], False
    for name, adapter in PREFIX.items():
        channels = [ch for _, _, ch in channel_sources(adapter)]
        if channels or adapter in CLI and adapter in mine:
            out += [f"{name}/{m}" for m in dict.fromkeys([*catalog[adapter], *channel_models(adapter, channels)])
                    if adapter != "gemini" or sold(channels, m)]
            auto |= bool(adapter in CLI and default_model(adapter))
    names = [m["name"] for m in mappings() if m["target"] in out]
    return list(dict.fromkeys((["auto"] if auto else []) + out + names))


def mappings() -> list:
    """The gateway's own model names -> ours (管理台「对外 API」)."""
    return s.db.all("SELECT name, target, updated_by, updated_at FROM openai_entry_models ORDER BY name")


def resolve(model: str, kind=API) -> tuple[Optional[str], Optional[str]]:
    """(adapter, CLI model); auto: (None, None)."""
    if model == "auto":
        return None, None
    prefix, _, name = model.partition("/")
    adapter = PREFIX.get(prefix)
    if not adapter or name not in [*task_models.catalog(s)[adapter], *channel_models(adapter, kind=kind)]:
        closed = f"模型 {name} 未启用。" if adapter and task_models.MODEL_RE.fullmatch(name) else ""
        raise Refuse(400, "model_not_found",
                     closed + "model: unknown or not allowed. GET /openai/v1/models lists the available ones.",
                     reason=model_policy.NOT_ALLOWED if closed else None)
    return adapter, name


def default_model(adapter: str) -> Optional[str]:
    return task_models.default_model(s, adapter)


def wake_polls():
    # All these objects belong to the server loop. Wake both sides of a
    # pending hand-over, without reporting a successful executor response.
    for st in stations.values():
        if st.waiter and not st.waiter.done():
            st.waiter.cancel()
    for job in jobs.values():
        job.acked.set()
        job.q.put_nowait({})
    for trial in tuple(trials.values()):
        if trial.timer:  # Between connections there is no response left to flush a shutdown event to.
            trial.stop()


def cli_source(st: Station, adapter: str) -> str:
    return ("local:" if s.paid_account(st.host, adapter) else "sub:") + adapter


def hand_over(job: Job, st: Station, adapter: str, model: Optional[str]) -> None:
    job.worker_id, job.host, job.adapter = st.wid, st.host, adapter
    job.model = model or auto_model(st, adapter)
    job.source = cli_source(st, adapter)
    account, job.site_factor = s.db.token_source(st.host, adapter)
    job.channel = entry_usage.channel(adapter, account or "subscription")
    job.access_account = entry_access.account_label(s.db, st.host, adapter)
    job.lease_at = st.used = time.monotonic()
    lease = {"id": job.id, "adapter": adapter, "model": job.model, "messages": job.messages}
    if entry_trial(job.entry_key):
        lease[s.trial_isolation.FEATURE] = True
    if job.tools:
        lease["messages"], lease["tools"] = entry_wire.worker_request(job.messages, job.tools)
        if job.waiting and not job.retry_from and (resume := waiting_sessions.use(
                job.waiting, (st.wid, adapter, job.model, job.access_account))):
            lease["resume"] = resume
    if job.retry_from:
        job.retry_kind = "restart" if job.retry_from == st.wid else "worker"
        if job.retry_kind == "restart":
            lease["restart"] = True   # distinguish old reports even though request and worker ids are unchanged
    if adapter == "codex" and job.effort:
        lease["effort"] = job.effort
    if job.assist and st.assist:
        lease["assist"] = job.assist
        if adapter == "codex":
            g = task_models.group(s, adapter)
            lease["effort"] = "low" if "low" in g["allowed_efforts"] else g["default_effort"]
    st.waiter.set_result(lease)


def count_choice(job, idle, directs, found=()):
    """Settle the shares of the policy this answer followed, and count it in its own class. On a site without a platform
    the answers never moved the shares of 其他任务, and still do not: only a policy of their own is settled."""
    kind, mirror = lane(job), mirror_models.current(s.db)
    if not mirror and kind == OTHER:
        return
    with s.db.conn.transaction():
        t = probe_task(job.adapter, kind=kind, entry_key=job.entry_key)
        own = t.get("policy_kind") == API
        if mirror or own:
            st = source_policy.state()
            plan = st.plan(t)
            offered = [job.source]
            if own:
                offered += [cli_source(x[2], a) for x in found if x[1] for a in x[4]]
            elif idle:
                offered.append("sub:" + idle[3])
            offered += [source_policy.channel_source(ch, source_policy.DIRECT[a]) for _, a, ch in
                        (directs if own or mirror_models.rule(s.db, kind) else directs[:1])]
            if own:
                job.plan_version = plan.key[0]
                if job.host and job.source.startswith("sub:"):
                    s.db.run("INSERT OR REPLACE INTO source_turns VALUES(?,?,?)", job.host, job.adapter, s.now())
        if not job.source_counted:
            if kind == API:
                month = s.now()[:7]
                job.answer_plan = (month, job.plan_version, job.source)
                source_policy.count_answer(s.db, job.source, month)
            job.source_counted = True




def channels_only(adapter) -> bool:
    """Does 对外 API have a policy of its own, without a terminal in it that could give this answer?"""
    t = probe_task(adapter, kind=API)
    if t["policy_kind"] != API or mirror_models.rule(s.db, API):
        return False
    st = source_policy.State()
    return not any(x.startswith(("sub:", "local:")) and adapter in (None, source_policy.split(x)[1])
                   for x in st.ranking(st.plan(t)))




def replace_stalled(job: Job, found: list, api_only: bool) -> Optional[str]:
    """The first lease consumed one policy turn. The next turn's credits cannot authorize overflow on this one."""
    rule = mirror_models.rule(s.db, API)
    allow_api = not rule or (rule["overflow"] and not api_only)
    for _, idle, st, _, _ in found:
        if idle and st.host != job.host and (allow_api or cli_source(st, job.adapter) == job.source):
            hand_over(job, st, job.adapter, job.model)
            return
    if allow_api and (direct := next(channel_options(job.adapter, job.model, entry_key=job.entry_key, tools=bool(job.tools)), None)):
        _, _, ch = direct
        job.retry_kind = "channel"
        job.source = source_policy.channel_source(ch, source_policy.DIRECT[job.adapter])
        job.host = job.channel = job.site_factor = None
        return "named"
    if job.restart_allowed:
        for _, idle, st, _, _ in found:
            if idle and st.wid == job.retry_from and cli_source(st, job.adapter) == job.source:
                hand_over(job, st, job.adapter, job.model)
                return
    if not found:
        raise no_route("No other executor is available for this model and account type.")


def try_place(job: Job, adapter: Optional[str], model: Optional[str], api_only: bool) -> None:
    """Try once. A hand-over consumes the policy turn, even if the poll dies before acknowledging it.

    Never awaits under the writer lock: task leases and API answers draw from the same token window."""
    mirror = mirror_models.current(s.db)
    with (s.db.conn.transaction() if mirror or s.own_dispatch.active(s.db) or job.quota_member else contextlib.nullcontext()), (
            source_policy.scope(fresh=True) if mirror else contextlib.nullcontext()):
        # Recheck after each queue wait, before reserving or handing off. A replacement keeps the original turn.
        if not job.source:
            check_settlement(s.db)
            check_member(job.quota_member)
        got = _try_place(job, adapter, model, api_only)
    if isinstance(got, Refuse):
        raise got  # the offline turn has committed
    if got:
        job.direct = asyncio.create_task(direct_answer(job, got == "auto"))


def _try_place(job, adapter, model, api_only):
    """An API channel: "auto" or "named", to be started after the commit. A Refuse: raise it after the commit."""
    if job.source:
        adapter, model = job.adapter, job.model
    skip = {job.retry_from} if job.retry_from and not job.restart_allowed else set()
    found = usable(adapter, model, frozenset(skip), api_only=api_only, entry_key=job.entry_key,
                   images=any(m.get("images") for m in job.messages), tools=bool(job.tools), assist=job.assist)
    if job.unavailable_hosts:
        # A rejected preflight sent nothing to the provider. Keep the original
        # policy turn and source, without demoting the account for other users.
        choices = [st for _, idle, st, _, _ in found if st.host not in job.unavailable_hosts
                   and cli_source(st, adapter) == job.source and idle]
        if choices:
            hand_over(job, choices[0], adapter, model)
        elif not any(st.host not in job.unavailable_hosts and cli_source(st, adapter) == job.source
                     for _, _, st, _, _ in found):
            s.auto_open.alert(s)
            return no_route(s.trial_isolation.MESSAGE)
        return
    if job.retry_from and not job.assist:
        return replace_stalled(job, found, api_only)
    if job.source:
        # The credits already describe the NEXT request. Keep this one's model
        # and account class, subject to the usual eligibility and capacity checks.
        found = [x for x in found if cli_source(x[2], adapter) == job.source]
        if not found:
            raise no_route("No other executor is available for this model and account type.")
        if idle := next((x for x in found if x[1]), None):
            hand_over(job, idle[2], adapter, model)
        return
    kind = lane(job)
    idle = next((x for x in found if x[1]), None)
    if idle and job.waiting:
        # The policy has chosen the kind of source. Among equals, the station that still has this conversation.
        wid, kept = job.waiting[0].place[:2]
        idle = next((x for x in found if x[1] and x[2].wid == wid and x[3] == kept and x[0][:2] == idle[0][:2]), idle)
    directs = list(channel_options(adapter, model, kind=kind, entry_key=job.entry_key, tools=bool(job.tools)))
    direct = directs[0] if directs else None
    wait = False
    subscription = job.assist and idle and not s.paid_account(idle[2].host, idle[3])
    if direct and not wait and not subscription and (api_only or not idle or direct[0] < idle[0][0]):
        _, job.adapter, ch = direct
        job.model = model or default_model(job.adapter)
        job.source = source_policy.channel_source(ch, source_policy.DIRECT[job.adapter])
        count_choice(job, idle, directs, found)
        return "auto" if model is None else "named"
    if not found and not next(channel_options(adapter, model, full=True, kind=kind, entry_key=job.entry_key,
                                                 tools=bool(job.tools)), None):
        if not api_only and entry_trial(job.entry_key) and not any(
                st.trial_isolation and time.monotonic() - st.seen <= SEEN_S
                and (not adapter or adapter in st.adapters) for st in stations.values()):
            s.auto_open.alert(s)
            return no_route(s.trial_isolation.MESSAGE)
        if adapter == "gemini":
            raise no_route("暂无可用的 Gemini API 通道，请在「模型接入」中启用并检查每日上限。"
                           " No Gemini API channel is available.")
        if kind == API and not api_only and channels_only(adapter):
            raise no_route("「对外 API」仅使用 API 通道，当前没有可用通道" + (f"（模型 {model}）" if model else "")
                           + "。请在「模型接入」中检查通道、模型和每日上限。"
                           " No API channel available. Subscription accounts are not used.")
        if api_only:
            raise no_route(("仅限 API 通道：" + source_policy.no_source([model]) if model else "仅限 API 通道，暂无可用通道")
                           + "，请在「模型接入」中启用模型并检查每日上限。"
                           " No API channel available. Subscription accounts are disabled for this key.")
        if job.tools and usable(adapter, model, api_only=api_only, entry_key=job.entry_key):
            raise no_route("在线工位的程序版本还不支持工具调用，且没有可用的 API 通道，请更新工位后重试。"
                           " The online stations are too old for tool calls and no API channel is available.",
                           reason="tools_unsupported")
        raise no_route((source_policy.no_source([model]) + "。" if model else "")
                       + "No executor for this model is available (offline, or its quota is used up).")
    if idle:
        _, _, st, pick, _ = idle
        hand_over(job, st, pick, model)
        count_choice(job, idle, directs, found)




async def place(job: Job, adapter: Optional[str], model: Optional[str], gone, *, api_only=False) -> None:
    """Give the job to an idle executor within the waiting time, or refuse it. It is never left waiting."""
    deadline = time.monotonic() + queue_s()
    while True:
        if s.draining() or s.shutting_down():
            raise no_route("The service is being updated.", 30)
        # A different request may have been blocked while this one was waiting
        # for capacity, a CLI acknowledgement or a replacement executor.
        if job.refusal:
            raise SafetyRefused(job.refusal)
        if job.entry_key and (row := safety_policy.replay(s, job.digest)):
            denied = safety_policy.record(s, job.entry_key, "model", job.safety_request_id, model, row["category"],
                                          safety_policy.REPLAY_RULE, "block", digest=job.digest, origin="rule")
            raise SafetyRefused(denied)
        try_place(job, adapter, model, api_only)
        if job.direct:
            return
        if job.worker_id:
            try:
                await asyncio.wait_for(job.acked.wait(), ACK_S)
                if s.shutting_down():
                    raise no_route("The service is being updated.", 30)
                return
            except asyncio.TimeoutError:
                if job.retry_from:  # The one replacement has already received a lease.
                    raise no_route("The replacement executor did not acknowledge the request.") from None
                job.release_worker("lost")
                continue
        if time.monotonic() >= deadline:
            raise Refuse(429, "pool_busy", "All executors are busy.", retry=5)
        await gone()
        await s.wait_for_stop(min(LOOK_S, max(0.01, deadline - time.monotonic())))


def failure(job: Job, code: str) -> Refuse:
    if code == "channel":
        return no_route("API 通道不可用，请检查模型、密钥和每日上限。No available API channel.")
    if code in STALLS:
        if code == "lost" or job.assist:
            key = (job.host, job.adapter)
            cooldown[key] = max(cooldown.get(key, 0), time.monotonic() + STALL_COOLDOWN_S)
        if not job.assist:
            s.db.run("""INSERT INTO openai_entry_stalls(host,last_at) VALUES(?,?)
                        ON CONFLICT(host) DO UPDATE SET last_at=excluded.last_at,
                        demote_until=CASE WHEN last_at>=? THEN ? ELSE demote_until END""",
                     job.host, s.now(), s.now(-STALL_WINDOW_S), s.now(DEMOTE_S))
        return provider_error(job.id, "executor_" + code)
    if code in ("quota", "auth", "unsafe"):
        cooldown[(job.host, job.adapter)] = time.monotonic() + COOLDOWN_S
    if code == "quota":
        return no_route("The quota for this model is used up.", reason="executor_quota")
    return provider_error(job.id, "executor_" + (code if code in ("auth", "unsafe") else "failed"))


def estimate(text: str) -> int:
    if text.isascii():
        return (len(text) + 3) // 4
    wide = len(re.sub(r"[\x00-\u2e7f]+", "", text))
    return wide + math.ceil((len(text) - wide) / 4)


class SafetyRefused(Exception):
    def __init__(self, refusal):
        self.refusal = refusal


class Client(Exception):
    """The caller hung up."""


class Exchange:
    """One request from the moment its key is accepted to the row that records it."""
    out = None                  # entry_wire.Output: an answer that is more than one text

    def __init__(self, request: Request, key: dict, anthropic=False, shape=None):
        self.request, self.key = request, key
        self.anthropic = anthropic
        self.shape = shape or (entry_wire.MESSAGES if anthropic else entry_wire.CHAT)
        self.id = request_id()
        self.at = s.now()
        self.t0 = time.monotonic()
        self.created = int(time.time())
        self.job: Optional[Job] = None
        self.asked, self.stream, self.mapped = "", False, False
        self.ignored: list = []
        self.queue_ms = self.first_ms = None
        self.thinking_deadline = None
        self.text: list = []
        self.usage: Optional[dict] = None
        self.reasoning_tokens = None
        self.cache = {}
        self.cached = 0, 0      # of the input: read from and written to the provider's cache
        self.estimated = False
        self.closed = False
        self.resumable = False
        key_load[key["id"]] = key_load.get(key["id"], 0) + 1
        prune()
        with s.db.conn.transaction():
            s.db.run("INSERT INTO openai_requests(id, at, key_id, estimated) VALUES(?,?,?,0)", self.id, self.at, key["id"])
            entry_access.begin(s.db, self)
            s.db.run("UPDATE openai_entry_keys SET last_used_at=? WHERE id=?", self.at, key["id"])

    def ms(self) -> int:
        return round((time.monotonic() - self.t0) * 1000)

    def machine(self) -> Optional[str]:
        return self.job and self.job.machine()

    def headers(self) -> dict:
        ignored = self.ignored
        if self.job and self.job.direct and self.job.adapter == "claude_code":
            ignored = [k for k in ignored if k not in self.job.output_limits]
        h = {"X-Roan-Request-Id": self.id, "Cache-Control": "no-store", **echo(self.request),
             **ignored_header(ignored)}
        if m := self.machine():
            h["X-Roan-Worker"] = m
        if self.estimated:
            h["X-Roan-Usage"] = "estimated"
        return h

    def close(self, status: int, error: Optional[str] = None) -> None:
        if self.closed:
            return
        self.closed = True
        key_load[self.key["id"]] = max(0, key_load.get(self.key["id"], 1) - 1)
        job = self.job
        if job:
            job.cancelled = True        # the worker's next report is told to stop; after a finished answer: no effect
            jobs.pop(job.id, None)
            if job.worker_id or (job.direct and not job.direct.done()):
                s.db.lease_wakeup.notify()
            if job.direct and not self.usage and not job.direct.done():
                # The gateway can still post a final interrupted receipt while
                # closing the stream, even if cancellation precedes its first frame.
                job.direct.cancel()
        u = self.usage or {}
        # Partial CLI counters belong to the attempt that produced them. A failed attempt
        # never becomes a second successful daily receipt or changes the caller's usage.
        if not u and job and job.worker_usage:
            u = {"prompt_tokens": job.worker_usage["input"], "completion_tokens": job.worker_usage["output"]}
        usd = usage_costs.model_equivalent(s.db.conn, self.at[:10], job.adapter, job.model,
                                           u["prompt_tokens"], u["completion_tokens"]) if u and job and not job.direct else None
        if error in ("safety_policy", "safety_paused", "safety_limited", "safety_provider"):
            usd, u = 0, {"prompt_tokens": 0, "completion_tokens": 0}
        # A total-only report has no measured input/output. Client formatters
        # can still return their explicitly marked length estimate.
        keep_counts = job and job.receipt and "total_only" in (job.receipt[2] or {})
        estimated = int(self.estimated)
        # A successful gateway posting precedes the formatter. Its measured
        # counters survive even if a conversion lost the receipt or estimated text.
        preserve = job and job.direct and job.adapter == "codex" and error != "safety_provider"
        with s.db.conn.transaction():
            saved = preserve and s.db.one("""SELECT metered_tokens,output_tokens,reasoning_tokens FROM openai_requests
                    WHERE id=? AND usage_recorded=1 AND usage_receipt IS NOT NULL""", self.id)
            metered = saved and saved["metered_tokens"] is not None
            if saved:
                keep_counts = True
                estimated = 0
            s.db.run("""UPDATE openai_requests SET usd=CASE WHEN platform IS NULL THEN ? ELSE usd END,
                        model=?, adapter=?, worker_id=?, machine=?, stream=?, queue_ms=?, first_ms=?,
                        total_ms=?, input_tokens=COALESCE(?,input_tokens), output_tokens=COALESCE(?,output_tokens),
                        reasoning_tokens=?, estimated=?, status=?, error=?, retry_from=?, retry_machine=?, retry_reason=?,
                        retry_wait_ms=?, retry_kind=?, retry_usage=?, max_event_gap_ms=? WHERE id=?""",
                     usd, self.asked[:80], job and job.adapter, job and job.worker_id, self.machine(), int(self.stream),
                     self.queue_ms, self.first_ms, self.ms(), None if keep_counts else u.get("prompt_tokens"),
                     None if keep_counts else u.get("completion_tokens"),
                     saved["reasoning_tokens"] if metered else self.reasoning_tokens,
                     estimated, status, error, job and job.retry_from, job and job.retry_machine,
                     job and job.retry_reason, job and job.retry_wait_ms, job and job.retry_kind,
                     json.dumps(job.retry_usage) if job and job.retry_usage else None, job and job.max_event_gap_ms, self.id)
            entry_access.finish(s.db, self, status, error)
            if status == 200:
                entry_usage.record(s.db, self.id, self.at[:10], self.key["id"], job.adapter, job.model,
                                   job.channel, u["prompt_tokens"], u["completion_tokens"], self.estimated,
                                   cache=self.cache, receipt=job.receipt, factor=job.site_factor)
            elif job and job.direct and job.adapter == "codex":
                entry_usage.record_interrupted(s.db, self.id)
            elif job and not job.direct and job.worker_usage:
                entry_usage.record_attempt(s.db, self.id, job.adapter, job.model, job.channel,
                                           job.worker_usage, job.worker_id)
            cost = job and (job.receipt[3] if job.receipt else usd)
            if not metered and cost is not None and job.source_counted and lane(job) == API:
                source_policy.cost_answer(s.db, job.source, self.at[:7], float(cost), job.plan_version)

    async def gone(self) -> None:
        # In a renewable trial the original HTTP request can already be over. The current reader owns cleanup.
        if not self.resumable and await self.request.is_disconnected():
            raise Client()

    async def begin(self, body=None, *, assist=None) -> str:
        """Everything that can still be answered with a status code: up to the first piece of text."""
        if key_load[self.key["id"]] > self.key["concurrency"]:
            raise Refuse(429, "account_concurrency_limit", "This key's concurrency limit is reached.", retry=2)
        image_limit = min(s.attach_settings()["max_bytes"], attach.PART_SIZE * attach.MAX_PARTS)
        size = 0
        if body is None:
            body, size = await read_json(self.request, image_limit)
        if isinstance(body, dict):
            self.asked = body["model"] if isinstance(body.get("model"), str) else ""
            self.stream = body.get("stream") is True
        p = parse(body, self.anthropic, self.shape)
        if p["relay"] or self.shape == entry_wire.RESPONSES:
            self.out = entry_wire.Output(p["tools"])
        if size - p["tools"].inline > MAX_BODY:
            raise Refuse(400, "invalid_request_error", f"Request excluding images exceeds {MAX_BODY >> 20} MiB.")
        allowed = json.loads(self.key["allowed_models"])
        if allowed and p["model"] not in allowed:
            raise Refuse(400, "model_not_found", "Model not allowed for this key. Check GET /openai/v1/models.")
        remaining = None
        if limit := self.key["daily_tokens"]:
            day = self.at[:10]
            used = s.db.one(f"""SELECT COALESCE(SUM({REQUEST_TOKENS}),0) AS n FROM openai_requests
                               WHERE key_id=? AND at>=? AND at<?""", self.key["id"], day, day + "Z")["n"]
            remaining = limit - used
            if remaining <= 0:
                raise daily_token_limit(self.created)
        self.ignored, self.include_usage = p["ignored"], p["include_usage"]
        target = None if assist else s.db.one("SELECT target FROM openai_entry_models WHERE name=?", p["model"])
        self.mapped = bool(target)
        adapter, model = resolve(target["target"] if target else p["model"], OTHER if assist else API)
        if assist is None:
            digest = safety_policy.content_digest(p["messages"])
            denied = await safety_policy.inspect(s, self.key, "model", self.id, self.asked, p["messages"], body,
                                                 digest=digest)
            if denied:
                raise SafetyRefused(denied)
        check_settlement(s.db)
        member = self.key.get("member_id") if assist is not None and getattr(s.db, "quota_enabled", False) else None
        check_member(member)
        if any(m.get("images") for m in p["messages"]):
            try:
                await entry_images.normalize(p["messages"], image_limit)
            except entry_images.InvalidImage:
                raise Refuse(400, "invalid_request_error",
                             "Invalid or oversized image. Use JPEG, PNG, GIF or WebP and public HTTPS only.") from None
        self.job = job = jobs[self.id] = Job(self.id, p["messages"])
        job.quota_member = member
        job.tools = p["tools"] if p["relay"] else None
        job.assist = assist  # internal keyword only, never taken from the request body
        if assist is not None and self.key.get("member_id"):
            job.entry_key = {"id": self.key["id"], "member_id": self.key["member_id"]}
        if assist is not None and self.key.get("digest"):
            job.entry_key = dict(id=self.key["id"], name="Assistant", member=True, access_method="web",
                                 member_id=self.key["member_id"])
            job.digest = self.key["digest"]
            # Internal model exchanges have their own accounting IDs. The browser
            # has just one request and one access record for the entire turn.
            if visit := entry_access.CURRENT.get():
                job.safety_request_id = visit.request_id
        if assist is None:
            job.entry_key = {"id": self.key["id"], "name": self.key["name"]}
            if self.key.get("member_id"):
                job.entry_key["member_id"] = self.key["member_id"]
            job.output_limits = p["output_limits"]
            job.daily_remaining = remaining
            job.digest = digest
            if "safety_identifier" in body:
                job.safety_identifier = body["safety_identifier"]
            else:
                user = body.get("user") if isinstance(body.get("user"), str) else ""
                identity = json.dumps([self.key["id"], user]).encode()
                job.safety_identifier = hmac.digest(s.db.entry_safety_secret, identity, "sha256").hex()
        job.effort = None if assist else gpt_effort(p["effort"])
        if job.tools and job.entry_key:
            job.waiting = waiting_sessions.find(job)
        api_only = self.key["account"] == "api"
        await place(job, adapter, model, self.gone, api_only=api_only)
        self.queue_ms = self.ms()
        effort = job.effort if job.adapter == "codex" else None
        wait = first_token_s(effort)
        if job.tools and not config.get("AGENT_RUNTIME_OPENAI_ENTRY_FIRST_TOKEN_SECONDS"):
            wait = max(wait, TOOL_FIRST_S)
        deadline = time.monotonic() + wait
        if not assist and not config.get("AGENT_RUNTIME_OPENAI_ENTRY_FIRST_TOKEN_SECONDS"):
            self.thinking_deadline = self.t0 + LONG_S.get(effort, TOTAL_S)
        late = Refuse(504, "first_token_timeout", "The executor did not start answering in time.")
        while True:
            got = await self.next(deadline, late)
            if got.get("error"):
                if (got["error"] == s.trial_isolation.UNAVAILABLE and job.worker_id
                        and not job.model_seen and not job.worker_usage and entry_trial(job.entry_key)):
                    job.unavailable_hosts.add(job.host)
                    if st := stations.get(job.worker_id):
                        st.trial_isolation = False
                else:
                    error = failure(job, got["error"])
                    if got["error"] not in STALLS or not job.worker_id or job.retry_from:
                        raise error
                if job.model_seen and self.thinking_deadline:
                    deadline = self.thinking_deadline
                job.release_worker(got["error"])
                await self.gone()
                try:
                    await asyncio.wait_for(place(job, job.adapter, job.model, self.gone, api_only=api_only),
                                           deadline - time.monotonic())
                except asyncio.TimeoutError:
                    raise late from None
                continue
            if got.get("text") or got.get("call") or got.get("done"):
                self.first_ms = self.ms()
                return self.take(got)

    async def next(self, deadline: float, late: Refuse) -> dict:
        while True:
            # Drain data queued before wake_polls' empty marker, including
            # a final usage record. Never wait for another worker report.
            if s.shutting_down():
                got = self.job.q.get_nowait() if not self.job.q.empty() else None
            else:
                now = time.monotonic()
                # A model thinking through a long prompt may exceed the default 60s even on Claude.
                # The worker's model-idle timer still runs, as do the total and explicit caller limits.
                limit = self.thinking_deadline if self.job.model_seen and self.thinking_deadline else deadline
                if self.first_ms is None and self.thinking_deadline and self.job.direct_progress_at is not None:
                    # Direct GPT has no worker watching for model silence. Use the same idle
                    # window as more(), measured from the last verified event, never from a poll.
                    idle = max(IDLE_S, first_token_s(self.job.effort))
                    limit = min(self.thinking_deadline, self.job.direct_progress_at + idle)
                left = limit - now
                if left <= 0:
                    raise late
                if self.job.last_report is not None and self.job.q.empty():
                    # Empty reports also keep pre-upgrade workers alive.
                    left = min(left, self.job.last_report + REPORT_TIMEOUT_S - now)
                    if left <= 0:
                        return {"error": "lost"}
                try:
                    got = await asyncio.wait_for(self.job.q.get(), min(left, 1.0))
                except asyncio.TimeoutError:
                    await self.gone()
                    continue
            if got and got.get("invalid"):
                raise got["invalid"]
            if got and got.get("refusal"):
                raise SafetyRefused(got["refusal"])
            if s.shutting_down() and (not got or got.get("error")):
                raise Refuse(503, "server_shutting_down", model_gateway.RETRY_MESSAGE, retry=2)
            return got

    def take(self, got: dict):
        """A piece of text, or for an answer with tools the pieces a formatter of entry_wire reads."""
        pieces = None
        if self.out:
            pieces = self.out.add(got)
            if got.get("done") and self.out.calls and self.job.stop_reason == "end_turn":
                self.job.stop_reason = "tool_use"
                if got.get("parked") and not self.out.renamed and self.job.entry_key:
                    waiting_sessions.add(self.job, [c["id"] for c in self.out.calls])
        elif got.get("text"):
            self.text.append(got["text"])
        if got.get("done"):
            u = got.get("usage") or {}
            inp, out = u.get("input"), u.get("output")
            if self.job.adapter == "codex" and (counts := entry_usage.response_counts(self.job.receipt)):
                # The gateway sees separate usage frames as well as the terminal snapshot.
                inp, out = counts
            self.estimated = inp is None or out is None
            if self.estimated:
                inp = self.job.prompt_estimate(images=False)
                out = estimate(self.out.size() if self.out else "".join(self.text))
            elif not self.job.direct:
                self.cache = u
            elif self.job.adapter == "codex" and self.job.receipt:
                self.estimated = bool((self.job.receipt[2] or {}).get("estimated"))
            # A subset of output. Never estimate it or add it to the bill a second time.
            reasoning = u.get("reasoning")
            if not self.estimated and type(reasoning) is int and 0 <= reasoning <= out:
                self.reasoning_tokens = reasoning
            self.usage = {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out}
            read, write = u.get("cache_read") or 0, u.get("cache_write") or 0
            if self.out and not self.estimated and read + write <= inp:
                self.cached = read, write
        return pieces if self.out else got.get("text") or ""

    async def more(self):
        """The next piece after the first one."""
        effort = self.job.effort if self.job.adapter == "codex" else None
        limit = min(time.monotonic() + max(IDLE_S, first_token_s(effort)), self.t0 + LONG_S.get(effort, TOTAL_S))
        got = await self.next(limit, Refuse(504, "answer_timeout", "The executor stopped answering."))
        if got.get("error"):
            raise failure(self.job, got["error"])
        return self.take(got)

    async def rest(self):
        """The answer after its first piece. None: BEAT_S have gone by without a word."""
        while self.usage is None:
            step = asyncio.ensure_future(self.more())
            try:
                while not (await asyncio.wait({step}, timeout=BEAT_S))[0]:
                    yield None
                text = step.result()
            finally:
                step.cancel()
            if text:
                yield text

    def model_id(self) -> str:
        """A mapped name comes back as the caller wrote it."""
        return self.asked if self.mapped else f"{PUBLIC[self.job.adapter]}/{self.job.model}"

    def chunk(self, delta: dict, finish: Optional[str] = None, **extra) -> str:
        return "data: " + json.dumps({
            "id": "chatcmpl-" + self.id, "object": "chat.completion.chunk", "created": self.created,
            "model": self.model_id(), "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra},
            ensure_ascii=False) + "\n\n"

    def chat_usage(self) -> dict:
        extra = {"x_roan_usage": "estimated"} if self.estimated else {}
        if self.out and self.cached[0]:
            extra["prompt_tokens_details"] = {"cached_tokens": self.cached[0]}
        return self.usage | extra

    def response(self, status="in_progress", error=None) -> dict:
        """The Responses object, as far as the answer has come."""
        usage = incomplete = None
        if u := self.usage:
            usage = {"input_tokens": u["prompt_tokens"], "input_tokens_details": {"cached_tokens": self.cached[0]},
                     "output_tokens": u["completion_tokens"],
                     "output_tokens_details": {"reasoning_tokens": self.reasoning_tokens or 0},
                     "total_tokens": u["total_tokens"], **({"x_roan_usage": "estimated"} if self.estimated else {})}
        if status == "completed" and self.job.finish_reason == "length":
            status, incomplete = "incomplete", {"reason": "max_output_tokens"}
        out = self.out if status != "in_progress" else None
        return entry_wire.response(self.id, self.created, self.model_id() if self.job and self.job.adapter else self.asked,
                                   self.out.tools if self.out else entry_wire.Tools(), status=status, out=out,
                                   usage=usage, error=error, incomplete=incomplete)

    async def rich(self, first):
        """The stream of an answer with tools, in the caller's format."""
        if self.shape == entry_wire.MESSAGES:
            stream = entry_wire.MessagesStream()
            write, start = stream.pieces, stream.start(self.message())
        elif self.shape == entry_wire.RESPONSES:
            stream = entry_wire.ResponsesStream(self.id, self.response)
            write, start = (lambda pieces: stream.pieces(pieces, self.out)), stream.start()
        else:
            stream = entry_wire.ChatStream(self.out)
            write, start = (lambda pieces: map(self.chunk, stream.deltas(pieces))), ()
        for event in start:
            yield event
        for event in write(first):
            yield event
        async with contextlib.aclosing(self.rest()) as rest:
            async for pieces in rest:
                if pieces is None:
                    yield KEEP
                    continue
                for event in write(pieces):
                    yield event
        if self.shape == entry_wire.MESSAGES:
            for event in stream.finish(self.message()):
                yield event
        elif self.shape == entry_wire.RESPONSES:
            for event in stream.finish(self.response("completed")):
                yield event
        else:
            for delta in stream.close():
                yield self.chunk(delta)
            for event in self.chat_end():
                yield event

    def message(self) -> dict:
        if self.out:
            u, (read, write) = self.usage or {}, self.cached
            return {"id": "msg_" + self.id, "type": "message", "role": "assistant", "model": self.model_id(),
                    "content": entry_wire.claude_content(self.out), "stop_reason": self.job.stop_reason, "stop_sequence": None,
                    "usage": {"input_tokens": u.get("prompt_tokens", 0) - read - write,
                              "cache_creation_input_tokens": write, "cache_read_input_tokens": read,
                              "output_tokens": u.get("completion_tokens", 0),
                              **({"x_roan_usage": "estimated"} if self.estimated else {})}}
        u = self.usage or {}
        return {"id": "msg_" + self.id, "type": "message", "role": "assistant", "model": self.model_id(),
                "content": [{"type": "text", "text": "".join(self.text)}], "stop_reason": self.job.stop_reason,
                "stop_sequence": None, "usage": {"input_tokens": u.get("prompt_tokens", 0),
                                                 "output_tokens": u.get("completion_tokens", 0)}}

    async def message_events(self, first):
        stream = compat_formats.Stream("messages", self.message())
        for event in stream.start():
            yield event
        if first:
            yield stream.delta(first)
        async with contextlib.aclosing(self.rest()) as rest:
            async for text in rest:
                yield stream.delta(text) if text else KEEP
        result = self.message()
        if self.estimated:
            result["usage"]["x_roan_usage"] = "estimated"
        for event in stream.finish(result):
            yield event

    def fault(self, e: Exception) -> tuple:
        """(status, reason, body) of a failure that comes too late for a status code."""
        if isinstance(e, SafetyRefused):
            return e.refusal.status, e.refusal.code, e.refusal.body(self.anthropic)
        status, error = (e.status, e.reason) if isinstance(e, Refuse) else (500, "internal_error")
        public = e if error == "server_shutting_down" else provider_error(self.id, error)
        body = error_body(public, self.anthropic)
        if self.resumable:  # Same administrator who can see the request record. Never send raw executor messages.
            body["error"]["reason"] = error
        return status, error, body

    def fault_event(self, body) -> str:
        if self.shape != entry_wire.RESPONSES:
            return "event: error\ndata: " + json.dumps(body) + "\n\n"
        # Clients of this format wait for one of its own closing events.
        error = {"code": body["error"].get("code") or "server_error", "message": body["error"].get("message") or ""}
        return entry_wire.frame({"type": "response.failed", "sequence_number": 2**31 - 1,
                                 "response": self.response("failed", error)}, "response.failed")

    async def late(self, work):
        """An answer that started without its first word (GPT can think for minutes) or, not streamed, without its last."""
        status, error = 499, "client_closed"
        try:
            while True:
                while not work.done():
                    yield KEEP if self.stream else " "
                    await asyncio.wait({work}, timeout=BEAT_S)
                got = work.result()
                if self.stream or isinstance(got, dict):
                    break
                work = asyncio.ensure_future(self.whole())      # that was its first word
            if self.stream:
                async for piece in self.sse(got):    # records its own end
                    yield piece
                return
            self.close(200)
            yield json.dumps(got, ensure_ascii=False)
        except Client:
            pass
        except Exception as e:
            status, error, body = self.fault(e)
            yield self.fault_event(body) if self.stream else json.dumps(body)
        finally:
            work.cancel()
            self.close(status, error)     # no effect after the end was recorded

    def chat_end(self):
        # response headers left with the first piece, before the usage was known: the mark goes in the body here
        if self.include_usage:
            yield self.chunk({}, self.job.finish_reason)
            yield "data: " + json.dumps({"id": "chatcmpl-" + self.id, "object": "chat.completion.chunk",
                                         "created": self.created, "model": self.model_id(), "choices": [],
                                         "usage": self.chat_usage()}) + "\n\n"
        else:
            yield self.chunk({}, self.job.finish_reason, usage=self.chat_usage())
        yield "data: [DONE]\n\n"

    async def sse(self, first):
        status, error = 499, "client_closed"
        try:
            if self.out:
                async with contextlib.aclosing(self.rich(first)) as events:
                    async for event in events:
                        yield event
                status, error = 200, None
                return
            if self.anthropic:
                async for event in self.message_events(first):
                    yield event
                status, error = 200, None
                return
            yield self.chunk({"role": "assistant", "content": first})
            async with contextlib.aclosing(self.rest()) as rest:
                async for text in rest:
                    yield self.chunk({"content": text}) if text else KEEP
            for event in self.chat_end():
                yield event
            status, error = 200, None
        except Client:
            pass
        except Exception as e:     # too late for a status code: one error event and no [DONE]
            status, error, body = self.fault(e)
            yield self.fault_event(body)
        finally:
            self.close(status, error)

    async def whole(self) -> dict:
        while self.usage is None:
            await self.more()
        if self.anthropic:
            return self.message()
        if self.shape == entry_wire.RESPONSES:
            return self.response("completed")
        return {"id": "chatcmpl-" + self.id, "object": "chat.completion", "created": self.created,
                "model": self.model_id(), "usage": self.chat_usage() if self.out else self.usage,
                "choices": [{"index": 0, "finish_reason": self.job.finish_reason, "logprobs": None,
                             "message": entry_wire.chat_message(self.out) if self.out else
                             {"role": "assistant", "content": "".join(self.text)}}]}


class Stream(compat_api._CompatStreamResponse):
    """Ends promptly at shutdown (compat_api); a caller that hangs up before the first byte is recorded too."""

    shutdown_grace = model_gateway.STREAM_GRACE_S

    def __init__(self, x: Exchange, pieces, begin=None):
        super().__init__(pieces, media_type="text/event-stream" if x.stream else "application/json",
                         headers=x.headers() | {"X-Accel-Buffering": "no"})
        self.x, self.begin = x, begin

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.close()

    async def close(self):
        if self.begin:
            self.begin.cancel()      # also when nobody ever asked for the first piece
        try:
            await self.body_iterator.aclose()
        finally:
            self.x.close(499, "client_closed")   # no effect once the generator has recorded its own end


class Trial:
    """One model call across short SSE connections. Only one frame can be in flight from the underlying
    iterator. Keep a bounded tail for a broken connection whose last write did not reach the browser."""

    def __init__(self, source: Stream, user: dict):
        self.source, self.owner = source, user["email"]
        source.x.resumable = True
        self.token = secrets.token_urlsafe(24)
        self.reader = self.seq = self.size = 0
        self.frames = deque()
        self.pending = self.timer = None
        trials[self.token] = self

    def connect(self, after=0):
        if not self.seq - len(self.frames) <= after <= self.seq:
            raise HTTPException(409, {"error_code": "TRIAL_GAP"})
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.reader += 1   # A proxy can leave its old connection open. Only the latest may advance the iterator.
        return TrialPart(self, after)

    async def next_frame(self):
        source = self.source.body_iterator
        frame = await anext(source, None)
        if frame and (frame == "data: [DONE]\n\n" or frame.startswith(("event: message_stop\n", "event: error\n"))):
            # The browser stops reading at this frame. Finish accounting before it can close the connection.
            await anext(source, None)
        return frame

    async def pieces(self, reader, after):
        deadline = time.monotonic() + TRIAL_PART_S
        for seq, frame in list(self.frames):
            if reader != self.reader:
                return
            if seq > after:
                yield frame
        while reader == self.reader:
            left = deadline - time.monotonic()
            if self.pending is None:
                self.pending = asyncio.create_task(self.next_frame())
            # wait() does not cancel the in-flight read when a window ends or its HTTP client disconnects.
            ready, _ = await asyncio.wait({self.pending}, timeout=max(0, left))
            if reader != self.reader:
                return
            if not ready or (left <= 0 and not self.source.x.closed):
                yield 'event: renew\ndata: {"type":"roan.renew"}\n\n'
                return
            frame, self.pending = self.pending.result(), None
            if frame is None:
                return
            if frame != KEEP:
                self.seq += 1
                frame = f"id: {self.seq}\n{frame}"
                self.frames.append((self.seq, frame))
                self.size += len(frame)
                while self.size > 256 * 1024 or len(self.frames) > 512:
                    self.size -= len(self.frames.popleft()[1])
            yield frame
            if self.source.x.closed:
                return

    def detach(self, reader):
        if reader != self.reader:
            return
        if self.source.x.closed and self.pending is None:
            trials.pop(self.token, None)
        elif s.shutting_down():
            self.stop()
        else:
            self.timer = asyncio.get_running_loop().call_later(TRIAL_GRACE_S, self.stop)

    def stop(self):
        if trials.pop(self.token, None) is None:
            return
        self.reader += 1
        if self.timer:
            self.timer.cancel()
        if s.shutting_down():
            self.source.x.close(503, "server_shutting_down")
        asyncio.create_task(self.close())

    async def close(self):
        if self.pending:
            self.pending.cancel()
            await asyncio.gather(self.pending, return_exceptions=True)
        await self.source.close()


class TrialPart(compat_api._CompatStreamResponse):
    shutdown_grace = model_gateway.STREAM_GRACE_S

    def __init__(self, trial, after):
        self.trial, self.reader = trial, trial.reader
        super().__init__(trial.pieces(self.reader, after),
                         headers=dict(trial.source.headers) | {"X-Roan-Trial": trial.token})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.trial.detach(self.reader)
            await self.body_iterator.aclose()


# ------------------------------------------------------------------ calls from a page on another site

class CrossSite:
    """A web page of another origin may call these five paths. The key in the request header is the only identity, so
    no Access-Control-Allow-Credentials. Outermost and pure ASGI: refusals carry the headers too, streams pass as they come."""
    PATHS = {"/openai/v1/models", "/openai/v1/health", "/openai/v1/chat/completions", "/openai/v1/responses", "/anthropic/v1/messages"}
    HEADERS = [(b"access-control-allow-origin", b"*"),
               (b"access-control-allow-methods", b"GET, POST, OPTIONS"),
               (b"access-control-allow-headers", b"Authorization, Content-Type, X-Api-Key, Anthropic-Version, X-Request-Id"),
               (b"access-control-expose-headers", b"X-Roan-Request-Id, X-Roan-Worker, X-Roan-Usage, Retry-After, X-Request-Id"),
               (b"access-control-max-age", b"86400")]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in self.PATHS:
            return await self.app(scope, receive, send)
        if scope["method"] == "OPTIONS":
            await send({"type": "http.response.start", "status": 204, "headers": self.HEADERS.copy()})
            return await send({"type": "http.response.body", "body": b""})

        started = False

        async def open_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [(k, v) for k, v in message.get("headers", ()) if not k.lower().startswith(b"access-control-")]
                message = message | {"headers": headers + self.HEADERS}
            await send(message)

        try:
            await self.app(scope, receive, open_send)
        except Exception:
            # Starlette's fallback 500 runs outside user middleware. Send it here so the browser can read it.
            if not started:
                await Response("Internal Server Error", status_code=500, media_type="text/plain")(scope, receive, open_send)
            raise
        finally:
            # Include the last ASGI send, even when answer() returned a stream.
            release_calls.calls.finish(scope)


TEST_PAGE = Path(__file__).resolve().parent / "static" / "api-test.html"
# The sandboxed frames inherit this policy: what they may use has to be allowed here as well.
TEST_PAGE_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src https: 'self'; "
                 "img-src data: blob:; media-src data: blob:; worker-src blob:; base-uri 'none'; form-action 'none'; "
                 "frame-ancestors 'self'")


_SOURCE_MARKS = re.compile(r"/\* source-marks \*/(.*?)/\* /source-marks \*/", re.S)


@functools.lru_cache(maxsize=2)
def _source_marks(path, stamp):
    # The sorts of API channel name suppliers, which a mirror's test page must not: it needs only the two kinds.
    return tuple(re.sub(r"/\* channel-sorts \*/.*?/\* /channel-sorts \*/", "", part, flags=re.S)
                 for part in _SOURCE_MARKS.findall(path.read_text(encoding="utf-8")))


def source_marks():
    """(styles, script): the colours and marks of the two kinds of model source. admin.html defines them, once for all."""
    path = TEST_PAGE.with_name("admin.html")
    try:
        css, js = _source_marks(path, path.stat().st_mtime_ns)
        return css, js
    except (OSError, ValueError):   # a page without them: the test still runs, its words tell the two apart
        return "", "const sourceMark = () => document.createElement('i');"


def test_page_html(primary: bool) -> str:
    """Select non-nested site-specific sections before sending HTML, styles or scripts."""
    site = "primary" if primary else "mirror"
    page = re.sub(r"<!--(primary|mirror)-->(.*?)<!--/\1-->", lambda m: m[2] if m[1] == site else "",
                  TEST_PAGE.read_text(encoding="utf-8"), flags=re.S)
    css, js = source_marks()
    return page.replace("/*__SOURCE_MARKS_CSS__*/", css).replace("/*__SOURCE_MARKS_JS__*/", js)


# ------------------------------------------------------------------ routes

class Limits(BaseModel):
    daily_tokens: Optional[int] = Field(default=None, ge=0, le=2**53 - 1)
    allowed_models: Optional[list[str]] = Field(default=None, max_length=200)


class KeyIn(Limits):
    name: str = Field(min_length=1, max_length=60)
    concurrency: int = Field(default=DEFAULT_CONCURRENCY, ge=1, le=1000)


class KeyPatch(Limits):
    disabled: Optional[bool] = None
    concurrency: Optional[int] = Field(default=None, ge=1, le=1000)


class TrialIn(BaseModel):
    mode: Literal["model", "task"]
    format: Literal["openai", "anthropic"]
    key_id: str = Field(max_length=64)
    model: str = Field(min_length=1, max_length=100)
    prompt: str = Field(min_length=1, max_length=20000)
    stream: bool = False
    resumable: bool = False


class ContinueIn(BaseModel):
    token: str = Field(min_length=1, max_length=64)
    after: int = Field(default=0, ge=0)
    stop: bool = False


def allowed_json(names: list) -> str:
    if any(not name.strip() or len(name) > 100 or not name.isprintable() for name in names):
        raise HTTPException(400, {"error_code": "BAD_MODEL", "error_msg": "请检查允许的模型名"})
    return json.dumps(list(dict.fromkeys(name.strip() for name in names)))


class ModelIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=200)


class PollIn(BaseModel):
    worker_id: str
    checked: bool = False
    trial_isolation: bool = False
    assist: bool = False
    warm: list[str] = Field(default_factory=list, max_length=4)
    images: bool = False
    tools: bool | list[str] = False
    adapters: dict[str, Optional[list[str]]] = {}


class ReportIn(BaseModel):
    worker_id: str
    seq: int
    text: str = ""
    parts: list[dict] = Field(default_factory=list, max_length=2000)    # a tool request: text and calls in order
    done: bool = False
    usage: Optional[dict] = None
    error: Optional[str] = None
    cli_silent_s: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    model_seen: Optional[bool] = None
    max_event_gap_ms: Optional[int] = Field(default=None, ge=0, lt=2**60)
    restart: bool = False
    category: Optional[str] = None
    parked: bool = False                    # the session waits on the station for the results of its calls
    stop: Optional[Literal["max_tokens"]] = None


def worker_part(part: dict) -> Optional[dict]:
    """One piece of a tool answer from a station, with nothing in it but what is passed on."""
    for name in ("text", "args"):
        if isinstance(part.get(name), str) and part[name]:
            return {name: part[name]}
    if isinstance(c := part.get("call"), dict) and isinstance(c.get("name"), str) and isinstance(c.get("id"), str):
        return {"call": {"id": c["id"], "name": c["name"]}}


def key_view(k: dict) -> dict:
    return {**{f: k[f] for f in ("id", "name", "concurrency", "created_by", "created_at", "disabled_at")},
            "allowed_models": json.loads(k["allowed_models"]), "daily_tokens": k["daily_tokens"],
            "last_used_at": site_reset.visible_time(s.db, k["last_used_at"]),
            "hint": "…" + k["hint"], "running": key_load.get(k["id"], 0)}


ZERO = {"today_requests": 0, "today_tokens": 0, "today_usd": 0}
REST = entry_usage.REST


def count_task_request(user: dict) -> None:
    """One aggregate per REST key. No request headers, prompt, URL or response."""
    if user.get("via") != "client" or user.get("kind") != "submitter" or user.get("client") != "program":
        return
    now = s.now()
    s.db.run(f"""INSERT INTO public_task_usage(key_id,day,requests,last_used_at)
                 SELECT id,?,1,? FROM client_keys WHERE id=? AND {REST}
                 ON CONFLICT(key_id) DO UPDATE SET day=excluded.day, last_used_at=excluded.last_used_at,
                 requests=CASE WHEN day=excluded.day THEN requests+1 ELSE 1 END""",
             now[:10], now, user["client_id"])


def task_keys():
    day = s.now()[:10]
    rows = s.db.all(f"""SELECT k.id,k.name,k.project,k.revoked_at,k.created_at,
                       COALESCE(u.last_used_at,k.last_used_at) last_used_at,
                       CASE WHEN u.day=? THEN u.requests ELSE 0 END today_requests
                       FROM client_keys k LEFT JOIN public_task_usage u ON u.key_id=k.id
                       WHERE {REST} ORDER BY k.revoked_at IS NOT NULL, k.created_at DESC""", day)
    # The same settled parts and UTC day as the usage report. Never total a partial quote as a full one.
    usage = {r["id"]: r for r in s.db.all("""
        SELECT t.client_key_id id, SUM(p.tokens) today_tokens,
               CASE WHEN COUNT(*)=COUNT(CASE WHEN u.incomplete=0 THEN u.amount END)
                    THEN SUM(CAST(u.amount AS REAL)) END today_usd
        FROM task_tokens p JOIN tasks t ON t.id=p.task_id
        LEFT JOIN usage_usd u ON u.task_id=p.task_id AND u.part=p.part
        WHERE p.day=? AND t.client_key_id IS NOT NULL GROUP BY t.client_key_id""", day)}
    for k in rows:
        k["last_used_at"] = site_reset.visible_time(s.db, k["last_used_at"])
    return [ZERO | k | usage.get(k["id"], {}) for k in rows]


async def with_month(keys, mode, *, reposted=()):
    today = s.now()[:10]
    totals = await asyncio.to_thread(usage_report.monthly_keys, s.db, today, mode)
    for key in keys:
        row = totals.get(key["id"], {})
        current = row.get("today", {})
        if key["id"] in reposted:
            # A verified posting supersedes old access-log estimates for display
            # only. Never show a partly confirmed day as the full key cost.
            amount = current.get("confirmed_usd")
            key["today_usd"] = float(amount) if amount is not None and not current.get("pending_orders") else None
        key.update(usage_day=today, usage_month=today[:7], month_tokens=row.get("tokens", 0), month_orders=row.get("orders", 0),
                   month_confirmed_usd=row.get("confirmed_usd"), today_confirmed_usd=current.get("confirmed_usd"),
                   month_pending_orders=row.get("pending_orders", 0), today_pending_orders=current.get("pending_orders", 0),
                   today_total_usd=current.get("total_usd"), today_estimated_usd=current.get("estimated_usd"),
                   today_estimate_reasons=current.get("estimate_reasons", []),
                   month_requests=row.get("requests", 0), month_usd=row.get("usd"),
                   month_estimated_usd=row.get("estimated_usd"), month_total_usd=row.get("total_usd"),
                   month_estimate_reasons=row.get("estimate_reasons", []))
    return keys


def hourly(rows: list) -> list:
    """Per UTC hour. Success rate leaves out what was the caller's own doing (400, 499)."""
    hours: dict = {}
    for r in rows:
        hours.setdefault(r["at"][:13], []).append(r)
    out = []
    for hour, rs in sorted(hours.items(), reverse=True):
        counted = [r for r in rs if r["status"] not in (None, 400, 499)]
        ok = sum(1 for r in counted if r["status"] == 200)
        firsts = [r["first_ms"] for r in rs if r["status"] == 200 and r["first_ms"] is not None]
        out.append({"hour": hour + ":00:00.000Z", "requests": len(rs), "succeeded": ok,
                    "success_rate": round(ok / len(counted), 4) if counted else None,
                    "first_ms_median": round(statistics.median(firsts)) if firsts else None,
                    "input_tokens": sum(r["input_tokens"] or 0 for r in rs),
                    "output_tokens": sum(r["output_tokens"] or 0 for r in rs)})
    return out


async def answer(request: Request, *, anthropic=False, shape=None, key=None, body=None, early=None):
    try:
        if key is None:  # public entry only, not the admin trial or assistant
            key = entry_key(request, anthropic)
            release_calls.calls.start(request.scope)
    except Refuse as e:
        return error_response(e, request_headers(request), anthropic)
    x = Exchange(request, key, anthropic, shape)
    work = asyncio.ensure_future(x.begin(body))
    try:
        while not (await asyncio.wait({work}, timeout=early or EARLY_S))[0]:
            if x.queue_ms is not None:     # somebody is on it, and still thinking
                return Stream(x, x.late(work), work)
        first = work.result()
        if x.stream:
            return Stream(x, x.sse(first))
        work = asyncio.ensure_future(x.whole())
        if not (await asyncio.wait({work}, timeout=EARLY_S))[0]:     # a long text
            return Stream(x, x.late(work), work)
        body = work.result()
        x.close(200)
        return JSONResponse(body, headers=x.headers())
    except SafetyRefused as e:
        x.close(e.refusal.status, e.refusal.code)
        return e.refusal.response(anthropic, x.headers())
    except Refuse as e:
        x.close(e.status, e.reason)
        return error_response(e, x.headers(), anthropic)
    except Client:
        x.close(499, "client_closed")
        return Response(status_code=499, headers=x.headers())
    except Exception as e:
        print(f"openai entry {x.id}: {type(e).__name__}", flush=True)
        x.close(500, "internal_error")
        return error_response(provider_error(x.id, "internal_error"), x.headers(), anthropic)
    except BaseException:
        work.cancel()
        x.close(500, "internal_error")
        raise


def mount(scheduler) -> None:
    """Before compat_api.mount: these exact paths win over its unpublished draft alias at /openai/v1."""
    global s
    s = scheduler
    app = s.app
    app.add_middleware(CrossSite)  # outside the writer gate, including its 503 responses
    safety_policy.install(s)

    @app.get("/openai/v1/models")
    async def models(request: Request):
        try:
            key = entry_key(request)
        except Refuse as e:
            return error_response(e, request_headers(request))
        return JSONResponse({"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "roan"}
                                                        for m in model_ids(key)]}, headers=request_headers(request))

    @app.get("/openai/v1/health")
    async def health(request: Request):
        return JSONResponse({"ok": True}, headers=echo(request))

    @app.get("/api-test", include_in_schema=False)
    @app.get("/admin/api-test", include_in_schema=False)     # the public tunnel passes /admin/*, not /api-test
    async def test_page(request: Request):
        user = s.session_user(request)
        if not user:
            return RedirectResponse("/admin", status_code=303, headers={"Cache-Control": "no-store"})
        s.admin_auth(user)
        if not site_brand.current().api_entry:
            return RedirectResponse("/admin#overview", status_code=303, headers={"Cache-Control": "no-store"})
        primary = s.onboard.primary_site()
        csp = TEST_PAGE_CSP if primary else TEST_PAGE_CSP.replace("connect-src https:", "connect-src")
        return HTMLResponse(site_brand.runtime_page(test_page_html(primary)), headers=s.ADMIN_HEADERS | {
            "Content-Security-Policy": csp, "X-Frame-Options": "SAMEORIGIN"})

    @app.post("/openai/v1/chat/completions")
    async def chat(request: Request):
        return await answer(request)

    @app.post("/w/openai/lease", dependencies=[Depends(s.worker_auth)])
    async def lease(body: PollIn, request: Request):
        w = s.require_worker(body.worker_id)
        st = stations.setdefault(w["id"], Station(w["id"], w["host"]))
        st.adapters = {a: m for a, m in body.adapters.items() if a in CLI}
        st.images, st.tools = body.images, body.tools
        st.trial_isolation = body.trial_isolation
        st.assist, st.warm = body.assist, set(body.warm) if body.assist else set()
        st.seen = time.monotonic()

        def options():
            return {"assist_enabled": True} if body.assist and s.assist.enabled(s.db) else {}

        if enabled() and not body.checked:
            return {"enabled": True, **options()}       # the worker first shows that its executors are locked, then polls again
        if st.waiter and not st.waiter.done():
            st.waiter.cancel()             # a newer poll of the same worker replaces the older one
        waiter = st.waiter = asyncio.get_running_loop().create_future()
        deadline = time.monotonic() + POLL_S
        try:
            while time.monotonic() < deadline and not s.shutting_down():
                await asyncio.wait([waiter], timeout=1)
                if waiter.done():
                    # a hand-over to a poll whose worker died is not acknowledged: place() then tries another one
                    return {"enabled": True, "request": None if waiter.cancelled() else waiter.result(), **options()}
                if await request.is_disconnected() or s.worker_token_kind(w["id"]) == "revoked":
                    break
                st.seen = time.monotonic()
                if enabled() != body.checked:
                    break
            return {"enabled": enabled(), **options()}
        finally:
            if st.waiter is waiter:
                st.waiter = None
            waiter.cancel()

    @app.post("/w/openai/{rid}/events", dependencies=[Depends(s.worker_auth)])
    async def events(rid: str, body: ReportIn):
        job = jobs.get(rid)
        if (not job or job.cancelled or job.worker_id != body.worker_id
                or body.restart != (job.retry_kind == "restart")):
            return {"cancel": True}
        now = time.monotonic()
        if job.last_report is not None and now - job.last_report > REPORT_TIMEOUT_S:
            return {"cancel": True}
        job.last_report = now
        job.acked.set()
        if body.seq > job.seq:
            job.seq = body.seq
            job.cli_silent_s = body.cli_silent_s
            if body.model_seen is not None:
                job.model_seen = job.model_seen or body.model_seen
            if body.max_event_gap_ms is not None:
                job.max_event_gap_ms = max(job.max_event_gap_ms or 0, body.max_event_gap_ms)
            if body.usage:
                usage = {k: v for k, v in body.usage.items()
                         if k in ("input", "output", "reasoning", "cache_read", "cache_write", "cache_write_1h",
                                  "cache_write_12h")
                         and type(v) is int and 0 <= v < 2**60}
                if "input" in usage and "output" in usage:
                    # A final worker snapshot may omit cache counters already
                    # measured on this attempt. A retry resets worker_usage.
                    prior = job.worker_usage
                    if prior.get("input") == usage["input"] and prior.get("output", 0) <= usage["output"]:
                        for k in ("cache_read", "cache_write", "cache_write_1h", "cache_write_12h"):
                            if k in prior and ("cache_write" not in usage or usage["cache_write"] == prior.get("cache_write")
                                               or k == "cache_read"):
                                usage.setdefault(k, prior[k])
                    job.worker_usage = usage
            if body.done and body.error == "safety_provider" and job.entry_key:
                job.provider_block(body.category, s.machine_row(job.host)["note"] or job.host)
                return {"cancel": False}
            if body.text:
                job.q.put_nowait({"text": body.text})
            if job.tools:
                for part in body.parts:
                    if got := worker_part(part):
                        job.q.put_nowait(got)
                if not body.done:
                    job.beat()          # this station watches its own model for silence
            if body.done:
                if job.assist and not body.error and (st := stations.get(job.worker_id)) and st.assist:
                    # The next long poll can have started before the worker cached this process.
                    st.warm.add(job.assist)
                if job.tools and body.stop and not body.error:
                    job.stop_reason = body.stop
                job.q.put_nowait({"done": not body.error, "usage": job.worker_usage, "error": body.error,
                                  "parked": body.parked})
        return {"cancel": False}

    @app.get("/v1/admin/openai-entry")
    async def overview(limit: int = 100, user: dict = Depends(s.admin_auth)):
        since = s.now(-KEEP_DAYS * 86400)
        with site_reset.display(s.db):
            # Subscription checks use the same token ledger but are not external API traffic.
            rows = s.db.all("SELECT at, status, first_ms, input_tokens, output_tokens FROM openai_requests "
                            "WHERE at>=? AND key_id NOT LIKE 'assist:%' AND key_id!=?", since, s.account_checks.CALLER)
            recent = s.db.all("""SELECT r.id, r.at, COALESCE(k.name,t.name) key_name, r.model, r.adapter, r.machine, r.platform, r.stream, r.queue_ms, r.first_ms,
                                 r.total_ms, r.input_tokens, r.output_tokens, r.reasoning_tokens, r.estimated, r.status, r.error,
                                 r.retry_machine, r.retry_reason, r.retry_wait_ms, r.retry_kind, r.retry_usage, r.max_event_gap_ms
                                 FROM openai_requests r LEFT JOIN openai_entry_keys k ON k.id=r.key_id
                                 LEFT JOIN client_keys t ON t.id=r.key_id
                                 WHERE r.at>=? AND r.key_id NOT LIKE 'assist:%' AND r.key_id!=?
                                 ORDER BY r.at DESC, r.rowid DESC LIMIT ?""",
                              since, s.account_checks.CALLER, max(1, min(limit, 500)))
            keys = s.db.all("SELECT * FROM openai_entry_keys ORDER BY disabled_at IS NOT NULL, created_at DESC")
            day = s.now()[:10]
            daily = {r.pop("key_id"): r for r in s.db.all(f"""
                SELECT key_id, COUNT(*) today_requests, COALESCE(SUM({REQUEST_TOKENS}),0) today_tokens,
                       CASE WHEN COUNT({REQUEST_TOKENS})=COUNT(usd) THEN COALESCE(SUM(usd),0) END today_usd
                FROM openai_requests WHERE at>=? AND at<? GROUP BY key_id""", day, day + "Z")}
            reposted = {r["caller"] for r in s.db.all("""SELECT DISTINCT caller FROM usage_late_postings
                        WHERE day=? AND adapter='codex' AND channel='api' AND task_id IS NULL""", day)}
            views = [key_view(k) | daily.get(k["id"], ZERO) for k in keys]
            entry_access.recent(s.db, recent)
            entry_access.key_origins(s, views)
        return {"keys": await with_month(views, "model", reposted=reposted), "models": model_ids(),
                "permitted_models": permitted_models(),
                "mappings": mappings(), "hours": hourly(rows), "requests": recent}

    @app.get("/v1/admin/openai-entry/tasks")
    async def tasks(user: dict = Depends(s.admin_auth)):
        projects = [s.project_identity(p) for p in s.db.all(
            "SELECT name,display_name FROM projects WHERE archived_at IS NULL ORDER BY name")]
        with site_reset.display(s.db):
            keys = task_keys()
            entry_access.key_origins(s, keys)
        return {"keys": await with_month(keys, "task"), "models": list(compat_formats.MODELS), "projects": projects}

    @app.post("/v1/admin/openai-entry/try/continue")
    async def continue_trial(body: ContinueIn, user: dict = Depends(s.admin_auth)):
        trial = trials.get(body.token)
        if not trial or trial.owner != user["email"]:
            raise HTTPException(404, {"error_code": "TRIAL_GONE"})
        if body.stop:
            trial.stop()
            return Response(status_code=204)
        if not s.db.one("SELECT 1 FROM openai_entry_keys WHERE id=? AND disabled_at IS NULL", trial.source.x.key["id"]):
            trial.stop()
            raise HTTPException(400, {"error_code": "KEY_UNAVAILABLE"})
        return trial.connect(body.after)

    @app.post("/v1/admin/openai-entry/try")
    async def trial(request: Request, body: TrialIn, user: dict = Depends(s.admin_auth)):
        # Admin-only, CSRF-protected. Use a live key row, never recover or mint a bearer credential.
        ant = body.format == "anthropic"
        payload = {"model": body.model, "messages": [{"role": "user", "content": body.prompt}]}
        if body.stream:
            payload["stream"] = True
            if not ant:
                payload["stream_options"] = {"include_usage": True}
        if body.mode == "model":
            key = s.db.one("SELECT * FROM openai_entry_keys WHERE id=? AND disabled_at IS NULL", body.key_id)
            if key:
                response = await answer(request, anthropic=ant, key=key, body=payload, early=TRIAL_S if body.stream else None)
                if body.stream and body.resumable and isinstance(response, Stream):
                    return Trial(response, user).connect()
                return response
        else:
            key = s.db.one(f"SELECT * FROM client_keys WHERE id=? AND revoked_at IS NULL AND {REST}", body.key_id)
            if key:
                caller = s.client_user(key)
                request.state.user = caller
                count_task_request(caller)
                token = s.CUR_USER.set(caller)
                try:
                    return await compat_api.order(request, payload, "messages" if ant else "chat")
                except ValueError:
                    raise HTTPException(400, {"error_code": "INVALID_REQUEST", "error_msg": "请检查模型和输入"}) from None
                finally:
                    s.CUR_USER.reset(token)
        raise HTTPException(400, {"error_code": "KEY_UNAVAILABLE", "error_msg": "密钥已停用或用途不符"})

    @app.post("/v1/admin/openai-entry/keys", status_code=201)
    async def create_key(body: KeyIn, user: dict = Depends(s.admin_auth)):
        name = body.name.strip()
        if not name:
            raise HTTPException(400, {"error_code": "BAD_NAME", "error_msg": "请填写名称"})
        token, kid = KEY_PREFIX + secrets.token_urlsafe(32), "oek_" + uuid.uuid4().hex[:12]
        s.db.run("""INSERT INTO openai_entry_keys(id,name,token_hash,hint,concurrency,created_by,created_at,
                    daily_tokens,allowed_models,account) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                 kid, name, s.token_hash(token), token[-4:], body.concurrency, user.get("name"), s.now(),
                 body.daily_tokens or 0, allowed_json(body.allowed_models or []), "all")   # channel or subscription: the site's dispatch policy says, never a key
        if s.own_terminal.available(s.db) and (mid := s.member_instance(user.get("email"))):
            s.db.run("INSERT INTO own_entry_owners VALUES(?,?)", kid, mid)
        row = s.db.one("SELECT * FROM openai_entry_keys WHERE id=?", kid)
        return key_view(row) | {"key": token}      # shown this once; only its hash is kept

    @app.put("/v1/admin/openai-entry/models")
    async def set_model(body: ModelIn, user: dict = Depends(s.admin_auth)):
        name, target = body.name.strip(), body.target.strip()
        if not name or not name.isprintable():
            raise HTTPException(400, {"error_code": "BAD_NAME", "error_msg": "请填写上游模型名"})
        try:
            adapter, _ = resolve(target)
        except Refuse:
            adapter = None
        if not adapter:       # auto has no model of its own: not a target
            raise HTTPException(400, {"error_code": "BAD_TARGET", "error_msg":
                                      "请使用 codex/、claude/ 或 gemini/ 加已启用的模型名称。"})
        s.db.run("INSERT OR REPLACE INTO openai_entry_models VALUES(?,?,?,?)", name, target, user.get("name"), s.now())
        return {"mappings": mappings()}

    @app.delete("/v1/admin/openai-entry/models")
    async def drop_model(name: str, user: dict = Depends(s.admin_auth)):
        if not s.db.run("DELETE FROM openai_entry_models WHERE name=?", name).rowcount:
            raise HTTPException(404, {"error_code": "NOT_FOUND"})
        return {"mappings": mappings()}

    @app.patch("/v1/admin/openai-entry/keys/{kid}")
    async def change_key(kid: str, body: KeyPatch, user: dict = Depends(s.admin_auth)):
        if not s.db.one("SELECT 1 FROM openai_entry_keys WHERE id=?", kid):
            raise HTTPException(404, {"error_code": "NOT_FOUND"})
        names = allowed_json(body.allowed_models) if body.allowed_models is not None else None
        s.db.run("""UPDATE openai_entry_keys SET concurrency=COALESCE(?,concurrency),
                    daily_tokens=COALESCE(?,daily_tokens), allowed_models=COALESCE(?,allowed_models),
                    disabled_at=CASE WHEN ? IS NULL THEN disabled_at
                    WHEN ? THEN COALESCE(disabled_at,?) END WHERE id=?""",
                 body.concurrency, body.daily_tokens, names, body.disabled, body.disabled, s.now(), kid)
        return key_view(s.db.one("SELECT * FROM openai_entry_keys WHERE id=?", kid))

