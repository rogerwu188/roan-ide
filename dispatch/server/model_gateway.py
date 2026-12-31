"""Metered provider requests for worker leases and authenticated direct answers."""
import asyncio
import hashlib
import json
import re
import secrets
import threading
import time
import weakref
from contextlib import contextmanager, nullcontext
from datetime import date, timedelta
from decimal import Decimal, localcontext
from urllib.parse import urlsplit

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from common import codex_reporting, command_tools, content_block, executor_limits
from server import model_channels as registry
from server import (azure_channel, channel_budget, compat_api, entry_access, entry_usage, internal_settlement,
                    mirror_models, model_policy, run_models, site_models, source_policy,
                    token_usage, usage_costs, usage_finance)

FEATURE = "model_gateway_v1"
RETURN = "gateway_return_v1"     # a worker that can bring a channel's conversation back to the machine's own account
HOME_S = 90                      # how long such an order is kept for that worker
KINDS = {"claude_code": "claude", "codex": "gpt"}      # the executors that can work through a channel
# Direct answers only (openai_entry). Orders never reach it: agy takes no API or relay, and a personal Gemini plan
# is never replaced by a paid one behind its owner's back.
DIRECT = KINDS | {"gemini": "gemini"}
VENDORS = {"claude": {"relay", "anthropic", "bedrock"}, "gpt": {"relay", "openai", "bedrock", "azure"},
           "gemini": {"relay", "google"}}
OPERATIONS = {"claude": {"messages", "messages/count_tokens"}, "gpt": {"responses"}}      # what a lease may call
ORIGINS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com", "google": registry.GOOGLE}
OPEN_HOSTS = {urlsplit(x).hostname for x in ORIGINS.values()}
LITE = "x-openai-internal-codex-responses-lite"   # Codex: "the tools are inside the conversation"
LIMIT = channel_budget.DAILY
COOLING = "连接失败，冷却中"
RESTING = "余额不足或密钥被拒，处理后自动恢复"
NO_UPSTREAM = "no_upstream"   # a relay has nobody behind it for this model right now
BUDGET = "budget"        # a lease's fault: the channel's money is used up, the order goes on elsewhere
WAIT_S = 120             # the longest one request waits here for its channel (a rate limit, others' reservations)
SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_leases(
 lease INTEGER PRIMARY KEY, task_id TEXT, project TEXT, worker_id TEXT, adapter TEXT,
 leased_at TEXT, attempt INTEGER, digest BLOB, soft_model TEXT, platform TEXT, fault TEXT);
CREATE INDEX IF NOT EXISTS gateway_task ON gateway_leases(task_id,lease);
CREATE TABLE IF NOT EXISTS gateway_resume(
 task_id TEXT PRIMARY KEY, worker_id TEXT, adapter TEXT, native TEXT);
CREATE TABLE IF NOT EXISTS gateway_requests(
 lease INTEGER, channel TEXT, platform TEXT, counters TEXT, entry TEXT);
CREATE INDEX IF NOT EXISTS gateway_request_lease ON gateway_requests(lease);
CREATE TABLE IF NOT EXISTS gateway_days(
 channel TEXT, day TEXT, usd TEXT, unknown INTEGER, PRIMARY KEY(channel,day));
CREATE TABLE IF NOT EXISTS gateway_confirmed(
 channel TEXT, day TEXT, usd TEXT, PRIMARY KEY(channel,day));
CREATE TABLE IF NOT EXISTS gateway_cooldown(
 channel TEXT, kind TEXT, until TEXT, PRIMARY KEY(channel,kind));
"""
router = APIRouter(prefix="/w/model/{project}/{task_id}/{lease}/{kind}")


def _limit(s, ch, day):
    return ch.get("blocked") or channel_budget.closed(s.db, ch, day)


def routes(s, adapter, *, wake_at=None):
    kind = DIRECT.get(adapter)
    if not kind:
        return
    now = s.now()
    rows = [ch for ch in registry.channels(kind) if ch["vendor"] in VENDORS[kind]]
    if not rows:
        return
    cooling = {r["channel"]: r["until"] for r in s.db.all(
        "SELECT channel,until FROM gateway_cooldown WHERE kind=? AND until>?", kind, now)}
    for ch in rows:
        limit = _limit(s, ch, now[:10])
        until = cooling.get(ch["id"])
        if wake_at and limit == LIMIT and ch["daily_limit_usd"] > 0:
            tomorrow = date.fromisoformat(now[:10]) + timedelta(days=1)
            wake_at(f"{tomorrow}T00:00:00.000000Z")
        if wake_at and until:
            wake_at(until)
        yield ch, limit or ((RESTING if registry.rests.get((ch["id"], kind)) else COOLING) if until else None)


def available(s, adapter):
    """The channels that can take one more order now, in 模型接入 order (source_policy ranks them for an order)."""
    for ch, reason in source_policy.state().routes(adapter):
        if not reason:
            yield ch


def wait_reason(s, adapter, w=None, task=None):
    if adapter not in KINDS:
        return ""
    st, reasons = source_policy.state(), []
    for ch, reason in st.routes(adapter):
        if not reason and task is not None and source_policy.tier(st, task, adapter, ch) is None:
            reason = source_policy.missing(st, task, adapter)
        if not reason:
            if w and not s.has_feature(w, FEATURE):
                return "请升级工位程序以使用 API 通道。"
            return ""
        reasons.append(f"{ch['name']} {reason}")
    return "、".join(reasons)


def first(s, w, adapter):
    if (adapter in KINDS and w.get("_gateway_poll", True) and s.has_feature(w, FEATURE)
            and adapter in s.adapters_of(w)):
        return next(available(s, adapter), None)


def issue(s, task, out, lease, platform):
    """Only the private lease response gets the bearer. The worker anchors the path to its own server."""
    resume = s.db.one("""SELECT native FROM gateway_resume WHERE task_id=? AND worker_id=? AND adapter=?""",
                      task["id"], task["worker_id"], task["adapter"])
    if resume and not task.get("branch_repair"):
        out["native_session_id"] = resume["native"]
        out["gateway_resume"] = True
    elif not resume:
        s.db.run("DELETE FROM gateway_resume WHERE task_id=?", task["id"])
    token = secrets.token_urlsafe(32)
    kind = KINDS[task["adapter"]]
    project = s.task_project(task)
    soft = out.get("requested_model") if out.get("requested_model_is_default") else None
    s.db.run("""INSERT INTO gateway_leases VALUES(?,?,?,?,?,?,?,?,?,?,NULL)""",
             lease, task["id"], project, task["worker_id"], task["adapter"], task["leased_at"],
             task["attempt"], hashlib.sha256(token.encode()).digest(), soft, platform)
    out[FEATURE] = dict(base_url=f"/w/model/{project}/{task['id']}/{lease}/{kind}", token=token)


def returning(db, w, task, adapter):
    """The conversation an order had through a channel, for the worker that holds it."""
    row = db.one("SELECT native FROM gateway_resume WHERE task_id=? AND worker_id=? AND adapter=?", task["id"], w["id"], adapter)
    return row["native"] if row and RETURN in (json.loads(w.get("features") or "[]") or ()) else None


def foreign(s, task, w, adapter, platform):
    """The last turn of this conversation used the machine's own account and this one a channel, or the other way
    round: a worker from before 0.5.62 cannot carry a Codex conversation across, and its resume would fail."""
    if adapter != "codex" or not task.get("session_key") or s.has_feature(w, RETURN):
        return False
    last = s.db.one("""SELECT policy_selected FROM tasks WHERE session_key=? AND worker_id=? AND adapter=? AND id<>?
                       AND status IN ('succeeded','failed') ORDER BY finished_at DESC, rowid DESC LIMIT 1""",
                    task["session_key"], w["id"], adapter, task["id"])
    return bool(last) and selected(last) != bool(platform)


def home_first(s, task, w):
    """An order whose channel ran out of money: another worker leaves it alone while the one that has its conversation
    can still take it. A short time only, so a busy or stopped machine never holds it up."""
    stops = s._json_list(task.get("stops"))
    if not stops or stops[-1].get("reason") != channel_budget.STOP or (task.get("queued_at") or "") < s.now(-HOME_S):
        return False
    row = s.db.one("SELECT worker_id,adapter FROM gateway_resume WHERE task_id=?", task["id"])
    if not row or row["worker_id"] == w["id"]:
        return False
    home = s.db.one("SELECT * FROM workers WHERE id=?", row["worker_id"])
    return bool(home and home["status"] != "offline" and s.worker_online(home) and not home.get("maintenance_at")
                and source_policy.choose(task, dict(home, _gateway_poll=True), row["adapter"]).ok)


def active(s, project, task_id, lease, kind, digest):
    return s.db.one("""SELECT g.*,t.worker_host,t.task_type,t.source_id,t.source_name,t.policy_plan,t.policy_items,t.model_scope,t.task_model
        FROM gateway_leases g JOIN tasks t ON t.id=g.task_id
        JOIN workers w ON w.id=g.worker_id AND w.host=t.worker_host
        WHERE g.lease=? AND g.digest=? AND g.task_id=? AND g.project=? AND g.adapter=?
        AND COALESCE(t.project,'default')=g.project AND t.worker_id=g.worker_id AND t.adapter=g.adapter
        AND t.attempt=g.attempt AND t.leased_at=g.leased_at AND t.status IN ('leased','running')
        AND t.lease_expires_at>? AND g.lease=(SELECT MAX(id) FROM events WHERE task_id=t.id AND kind='leased')""",
        lease, digest, task_id, project, next((a for a, k in KINDS.items() if k == kind), None), s.now())


class LiveStreams:
    """Per database. The reaper may revoke grants from a different thread."""
    def __init__(self):
        self.lock = threading.Lock()
        self.streams = weakref.WeakSet()

    def add(self, check):
        with self.lock:
            self.streams.add(check)

    def revoke(self, *, task_id=None, worker_id=None):
        with self.lock:
            for check in self.streams:
                grant = check.grant
                if grant and (grant["task_id"] == task_id or grant["worker_id"] == worker_id):
                    check.grant = None
                    check.next_check = float("inf")
                    scope = check.scope
                    if scope:
                        try:
                            check.loop.call_soon_threadsafe(scope.cancel)
                        except RuntimeError:
                            pass  # The client's event loop already closed.


class _LeaseCheck:
    """Reuse one authorization only within this request. No timer per SSE frame."""
    def __init__(self, s, *identity):
        self.s, self.identity = s, identity
        self.loop = asyncio.get_running_loop()
        self.grant = self.scope = self.monitor = None
        self.next_check = 0
        s.db.gateway_streams.add(self)

    def __call__(self, *, fresh=False):
        now = self.loop.time()
        if now >= self.next_check or (fresh and self.grant is not None):
            self.grant = active(self.s, *self.identity)
            self.next_check = now + CHECK_SECONDS if self.grant else float("inf")
        return self.grant

    @contextmanager
    def watch(self):
        # Also interrupt a quiet provider, including the wait for its first byte.
        # The response's ASGI call can run in a different task from forward().
        with anyio.CancelScope() as scope:
            self.scope = scope
            self.monitor = _Lease(self)
            try:
                yield scope
            finally:
                self.monitor.close()
                self.scope = self.monitor = None


def selected(task):
    pair = task.get("policy_selected")
    return bool(pair and (pair if isinstance(pair, dict) else token_usage.parse(pair)).get("platform"))


def failure(db, task):
    row = db.one("SELECT fault FROM gateway_leases WHERE task_id=? AND leased_at=? ORDER BY lease DESC LIMIT 1",
                 task["id"], task["leased_at"])
    return row and row["fault"]


ACCOUNT = ("api_balance", "api_auth")   # faults that stay until somebody acts: no money left, the key refused
REST_S = (120, 300, 600, 900)           # how long the channel rests then, longer each time it is still so


def _rest(s, ch, kind, fault):
    """Until when the channel gets no order after such a fault. Orders that were running at the same time do not
    count as further ones."""
    row = s.db.one("SELECT until FROM gateway_cooldown WHERE channel=? AND kind=?", ch["id"], kind)
    if row and row["until"] > s.now() and registry.rests.get((ch["id"], kind)):
        return row["until"]
    n = registry.rests[ch["id"], kind] = registry.rests.get((ch["id"], kind), 0) + 1
    if not mirror_models.managed_id(ch["id"]):
        channel_budget.tell_fault(s, ch["id"], fault)
    return s.now(REST_S[min(n, len(REST_S)) - 1])


def _mark(s, ch, kind, fault=None, seconds=None, why=None):
    if fault in executor_limits.PROVIDER_FAULTS:
        until = (_rest(s, ch, kind, fault) if seconds is None and fault in ACCOUNT
                 else s.now(s.PROVIDER_COOLDOWN_S if seconds is None else seconds))
        s.db.run("INSERT OR REPLACE INTO gateway_cooldown VALUES(?,?,?)", ch["id"], kind, until)
    elif not fault:
        registry.rests.pop((ch["id"], kind), None)
    reason = _limit(s, ch, s.now()[:10]) or fault
    if reason == channel_budget.TIGHT:
        reason = fault   # the channel works, it only takes no further order
    try:
        registry.mark(ch["id"], kind, not reason, (why if reason == fault else None) or executor_limits.PROVIDER_FAULTS.get(reason, reason or ""))
    except Exception:
        # Diagnostics must never leak a registry exception or replay a completed request.
        pass


def _by_length(kind, size, said):
    """The usage of a complete answer that came without a report, from the length of the request and of the answer."""
    if kind == "gemini":
        return dict(prompt_tokens=size, completion_tokens=said, total_tokens=size + said)
    none = (dict(cache_read_input_tokens=0, cache_creation_input_tokens=0) if kind == "claude"
            else dict(total_tokens=size + said, input_tokens_details=dict(cached_tokens=0)))
    return dict(input_tokens=size, output_tokens=said, **none)


def _direct_gpt(grant):
    return (grant["adapter"] == "codex" and "request_id" in grant
            and "lease" not in grant and not grant.get("safety_review"))


def _receipt(s, grant, ch, model, usage, hold=None, by_length=False, *, interrupted=False, terminal_error=False):
    """Save just counters and price evidence, before releasing the last frame to the CLI. The reservation is
    replaced by what the request cost in the same transaction. Returns that amount, or None.
    by_length: usage is only an estimate. It is charged like a report and marked as an estimate everywhere."""
    day = s.now()[:10]
    adapter = grant["adapter"]
    direct_gpt = _direct_gpt(grant)
    if direct_gpt:
        usage = _response_counters(usage)
    if direct_gpt and model.lower().startswith(("sk-", "sk_", "ghp_", "github_pat_")):
        model = "unknown"
    with localcontext() as ctx:
        if direct_gpt:
            ctx.prec = 72
        counters, entry, amount = usage_costs.gateway_charge(s.db.conn, day, adapter, model, usage, ch.get("price_rate"))
    vendor = registry.sold_as(ch)
    official = direct_gpt and vendor in entry_usage.OFFICIAL_GPT
    estimated = direct_gpt and (usage.get("estimated") or usage.get("x_roan_usage") == "estimated")
    if direct_gpt and not entry:
        name = model if run_models.MODEL_RE.fullmatch(model) else "unknown"
        if official and not estimated and (partial := entry_usage.partial_receipt(usage)):
            entry = dict(day=day, model=name, **partial)
        elif usage_costs._count(usage.get("total_tokens")):
            entry = dict(day=day, model=name, total_only=usage["total_tokens"])
            if not entry["total_only"]:
                amount = Decimal(0)
    if direct_gpt and entry:
        if estimated:
            entry["estimated"] = True
        if counters and not entry_usage.consistent(usage, counters[-1]):
            entry["usage_conflict"] = True
    # A rejected attempt with incomplete counters has no verifiable charge.
    # Keep its review evidence without booking a fabricated zero-cache price.
    review_only = direct_gpt and terminal_error and interrupted and (
        not counters or entry.get("missing_cache") or entry.get("usage_conflict"))
    budget_estimate = None
    if review_only:
        amount = None
    elif official and counters and counters[-1] and (entry.get("missing_cache") or entry.get("usage_conflict")):
        # Preserve the existing budget estimate, but never settle a zero-cache
        # guess as measured spend or export it as a confirmed answer price.
        budget_estimate, amount = amount, None
    if entry:
        entry["vendor"] = vendor
        if by_length:
            entry["estimated"] = True
        entry["site_factor"] = entry_usage.site_factor(
            entry_usage.direct_channel(vendor, ch["name"]), ch.get("endpoint"),
            ch.get("managed_by") or mirror_models.managed_id(ch["id"]), ch.get("price_rate"))
    paid = None
    with s.db.conn.transaction():
        if "lease" in grant:
            request = grant["lease"], ch["id"], ch["name"], json.dumps(counters), json.dumps(entry)
            receipt = s.db.run("INSERT INTO gateway_requests VALUES(?,?,?,?,?)", *request).lastrowid
            if entry and s.db.settlement_site:
                internal_settlement.observe_gateway(s.db.conn, grant, receipt, request)
        elif not grant.get("safety_review"):
            # Access logs expire. A billable invocation and its permanent evidence
            # commit with the settlement, regardless of downstream HTTP status.
            rid = grant["request_id"]
            usd = float(amount) if amount is not None else None
            if direct_gpt and entry and not entry.get("estimated"):
                posted = entry_usage.post_gateway(s.db, rid, hold.id if hold else None, ch["name"], entry,
                                                  terminal_error=terminal_error)
                if posted is False:
                    return amount
                if posted and (official or entry_usage.metered(s.db, rid)):
                    paid = entry_usage.project_request(s.db, rid, ch["name"], entry, usage.get("output_tokens_details"))
                elif not posted and entry_usage.metered(s.db, rid):
                    # An explicit zero can finish a paid retry. Keep the last
                    # receipt and settle its hold without erasing earlier calls.
                    s.db.run("UPDATE openai_requests SET platform=?,usage_receipt=? WHERE id=?",
                             ch["name"], json.dumps(entry), rid)
                elif not s.db.run("""UPDATE openai_requests SET platform=?,usd=?,usage_receipt=?,adapter='codex',
                            input_tokens=?,output_tokens=?,estimated=0,usage_recorded=?
                            WHERE id=? AND (usage_receipt IS NULL OR ?)""",
                            ch["name"], usd, json.dumps(entry), *(counters[:2] if counters else (None, None)),
                            int(bool(posted)), rid, posted).rowcount:
                    return amount
                if not posted:
                    entry_usage.record_interrupted(s.db, rid)
                if review_only:
                    return
            elif not direct_gpt or not entry_usage.metered(s.db, rid):
                s.db.run("UPDATE openai_requests SET platform=?,usd=? WHERE id=?", ch["name"], usd, rid)
                if interrupted and counters:
                    s.db.run("UPDATE openai_requests SET input_tokens=?,output_tokens=? WHERE id=?", *counters[:2], rid)
            grant["receipt"] = (vendor, ch["name"], entry, amount)
        if hold is not None:
            if budget_estimate is not None:
                if interrupted:
                    budget_estimate = max(hold.amount, budget_estimate)
                channel_budget.settle(s.db, hold.id, budget_estimate, estimated=True, output=counters[1])
            elif amount is None:   # what it cost is not known: what was set aside counts
                channel_budget.settle(s.db, hold.id, hold.amount, estimated=True)
            else:
                # an estimated length says nothing about how long the next answer may be: what is set aside stays as it was
                channel_budget.settle(s.db, hold.id, amount, output=None if by_length else (counters or [0, 0])[1])
        channel_budget.book(s.db, ch["id"], day, amount)
        # Display and quota enforcement have distinct purposes. Preserve the existing
        # limit counters while keeping unsupported reference rates out of the UI.
        if entry and (not direct_gpt or (counters and counters[-1])):
            why, previous = usage_finance.classify(entry, adapter, entry["quote"])
            if previous or why == "no_rate":
                entry_usage.queue_price(s.db, (day, "", entry["model"], ch["id"]), adapter,
                                        entry["tokens"], previous, amount,
                                        rate=entry.get("price_rate", "1") if direct_gpt else None)
            if not why or (by_length and not direct_gpt
                           and not entry.get("price_estimated") and not entry.get("model_alias")):
                prior = s.db.one("SELECT usd FROM gateway_confirmed WHERE channel=? AND day=?", ch["id"], day)
                confirmed = Decimal(prior["usd"] if prior else "0") + amount
                s.db.run("INSERT OR REPLACE INTO gateway_confirmed VALUES(?,?,?)", ch["id"], day, str(confirmed))
                if paid is not None and "answer_plan" in grant:
                    month, version, chosen = grant["answer_plan"]
                    source_policy.charge_invocation(s.db, chosen, source_policy.channel_source(ch, "gpt"),
                                                    month, float(amount), version, first=paid == 1)
        if "lease" in grant and counters and counters[-1]:
            s.add_used(grant["worker_host"], adapter, tokens=counters[-1])
            s.db.add_project_tokens(grant["project"], grant["worker_host"], adapter, counters[-1])
    return amount


class Hold:
    """The money set aside for one request, until it ends one way or another."""
    def __init__(self, s, rid, channel, amount, floor, size=0):
        self.s, self.id, self.channel, self.amount, self.floor, self.open = s, rid, channel, amount, floor, True
        self.size = size   # of the request, in tokens

    def close(self, amount=None):
        """Without a receipt. None: how far it got is not known, so all of it counts."""
        if self.open:
            self.open = False
            channel_budget.settle(self.s.db, self.id, self.amount if amount is None else amount, estimated=True)
            channel_budget.notify_quietly(self.s, self.channel)


class ProviderBlocked(Exception):
    """A terminal result for the external API. Never pass the upstream body to the caller."""
    def __init__(self, category, channel, model):
        super().__init__(category)
        self.category, self.channel, self.model = category, channel, model


class _Revoked(HTTPException):
    """401 before streaming, a silent end once the response has started."""


class _BlockedFrame(Exception):
    """A terminal task frame, already authorized, accounted for and safe to send."""
    def __init__(self, frame):
        self.frame = frame


def _response_counters(usage):
    """Some Responses-compatible channels use Chat Completions counter names.
    Normalize each frame before the cumulative merge. Never add duplicate aliases.
    """
    if not any(k in usage for k in ("prompt_tokens", "completion_tokens", "prompt_tokens_details",
                                    "completion_tokens_details")):
        return usage
    result = usage.copy()
    for src, dst in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"),
                     ("prompt_tokens_details", "input_tokens_details"),
                     ("completion_tokens_details", "output_tokens_details")):
        if src not in usage:
            continue
        value = result.pop(src)
        if dst not in result:
            result[dst] = value
        elif isinstance(result[dst], dict) and isinstance(value, dict):
            # Keep conflicting fields invalid, even if one alias was well-formed.
            other = result[dst]
            result[dst] = other | {k: v if k not in other or other[k] == v else None for k, v in value.items()}
        elif value != result[dst] or type(value) is not type(result[dst]):
            result[dst] = None
    return result


def _without_zero_updates(prior, counts):
    """A cumulative token counter cannot fall back to zero in a later snapshot."""
    merged = counts.copy()
    for key, value in counts.items():
        if type(value) is not int or value != 0 or key == "request_count":
            continue
        if usage_costs._count(prior.get(key)) and prior[key]:
            del merged[key]
        elif key in ("input_tokens", "output_tokens", "total_tokens") and not (
                counts.get("input_tokens") or counts.get("output_tokens")):
            # Zero-filled directions beside a repeated total cannot complete
            # an earlier partial measurement.
            del merged[key]
    return merged


class Observation:
    """Messages sends cumulative counters across message_start and message_delta."""
    def __init__(self, s, grant, ch, model, original, count, hold, valid):
        self.s, self.grant, self.ch, self.hold, self.valid = s, grant, ch, hold, valid
        self.managed = mirror_models.managed_id(ch["id"])
        self.searches = 0
        self.model, self.original, self.count, self.target = model, original, count, model
        self.kind = DIRECT[grant["adapter"]]
        self.direct_gpt = _direct_gpt(grant)
        self.official_gpt = self.direct_gpt and registry.sold_as(ch) in entry_usage.OFFICIAL_GPT
        self.usage = {}
        self.done = False
        self.returned = None     # the model the answer names
        self.said = 0            # how much came back, in tokens, for an answer without a usage report

    def notes(self, **now):
        """What this answer showed of the channel, when that is news. A mismatch is told to the admins once."""
        if self.managed:
            return   # the main site tested it and looks after it
        news = {k: v or None for k, v in now.items() if (v or None) != (self.ch.get(k) or None)}
        if news:
            registry.note(self.ch["id"], **news)
        if news.get("answered"):
            channel_budget.tell_model(self.s, self.ch["id"], news["answered"]["want"], news["answered"]["got"])

    def check_block(self, data, *, error=False, single=False):
        task = self.grant.get("task_id")
        if not (self.grant.get("entry_api") or self.grant.get("entry_member") or task) or self.count:
            return
        category = content_block.provider_category(data, error=error)
        if not category:
            return
        if task:
            # Even a non-final delta can refuse the turn. Check before recording
            # the block or settling usage, bypassing the normal stream cache.
            if not (self.valid(fresh=True) if isinstance(self.valid, _LeaseCheck) else self.valid()):
                raise _Revoked(401)
            self.s.safety_tasks.refused(self.s, task, category, channel=self.ch, model=self.original,
                                        leased_at=self.grant["leased_at"])
        # A malformed receipt must never turn a block into a retryable fault.
        try:
            if isinstance(data, dict):
                if task and self.managed:
                    _public_model(data, self.target)
                self.observe(data, single=single, complete=False)
            if not self.usage and self.hold:
                self.hold.close(self.hold.floor)
            self.finish(disconnected=True)
        except Exception as exc:
            self.done = True
            print(f"model gateway block accounting: {type(exc).__name__}", flush=True)
        if not task:
            raise ProviderBlocked(category, self.ch["name"], self.original)
        return True

    def response_usage(self, counts):
        """Keep one cumulative measurement. A full receipt supersedes provisional
        counters, including stale total_tokens and zero cache placeholders."""
        if not isinstance(counts, dict) or not counts:
            return
        counts = _response_counters(counts)
        current = codex_reporting.counters(counts, known_read=0)
        measured = azure_channel.counted(counts)
        official = self.official_gpt
        estimated = counts.get("estimated") or counts.get("x_roan_usage") == "estimated"
        if ((self.usage.get("estimated") or self.usage.get("x_roan_usage") == "estimated")
                and (current or official and measured) and not estimated):
            self.usage.clear()
        if azure_channel.counted(self.usage):
            if estimated or current and not measured:
                return
            if official:
                counts = _without_zero_updates(self.usage, counts)
        elif measured and ("input_tokens" in self.usage or official and (
                "total_tokens" in self.usage or "output_tokens" in self.usage)):
            # A zero-filled initial snapshot proves neither an unused cache
            # nor the missing direction or total of a later partial report.
            self.usage.clear()
        if "input_tokens" in counts and self.usage.get("input_tokens", counts["input_tokens"]) != counts["input_tokens"]:
            self.usage = counts.copy()
        else:
            # Partial snapshots may omit both cache TTLs, or contain an empty
            # details object. They cannot erase earlier measurements of this input.
            details = counts.get("input_tokens_details")
            prior = self.usage.get("input_tokens_details")
            if isinstance(prior, dict) and (isinstance(details, dict) or details is None):
                if official and details:
                    details = _without_zero_updates(prior, details)
                counts = counts | {"input_tokens_details": prior | (details or {})}
            if "output_tokens" in counts and "total_tokens" not in counts and (
                    self.usage.get("output_tokens") != counts["output_tokens"]):
                self.usage.pop("total_tokens", None)
            self.usage.update(counts)

    def meter_received(self, data):
        """Meter an already received reply that cannot be forwarded. Never estimate a failed attempt."""
        if not self.direct_gpt or self.count or self.done:
            return
        self.observe(data, complete=False)
        if (not azure_channel.counted(self.usage) or self.usage.get("estimated")
                or self.usage.get("x_roan_usage") == "estimated"):
            return
        if (codex_reporting.counters(self.usage, known_read=0) or usage_costs._count(self.usage.get("total_tokens"))
                or self.official_gpt and entry_usage.partial_receipt(self.usage)):
            self.finish(disconnected=True, terminal_error=True)

    def observe(self, data, *, single=False, complete=True):
        if self.kind == "gemini":
            obj = data
        elif self.kind == "gpt":
            # Responses JSON can itself be a terminal event. SSE also permits
            # usage at the event level. Never look inside output/tool content.
            if self.direct_gpt:
                obj = data["response"] if isinstance(data.get("response"), dict) else data
            else:
                obj = data if single else data.get("response")
        else:
            obj = data.get("message") if data.get("type") == "message_start" else data
        if isinstance(obj, dict):
            if self.direct_gpt:
                if obj is not data:
                    self.response_usage(data.get("usage"))
                self.response_usage(obj.get("usage"))
            elif isinstance(obj.get("usage"), dict):
                self.usage.update(obj["usage"])
            model = obj.get("model") or (data.get("model") if self.direct_gpt else None)
            if self.kind == "gemini" and isinstance(model, str):
                model = model.removeprefix("models/")
            if isinstance(model, str) and run_models.MODEL_RE.fullmatch(model):
                self.model = self.returned = model
            if self.kind == "gpt" and data.get("type") != "response.created" and obj.get("output"):
                self.said = max(self.said, channel_budget.answer_tokens(obj["output"]))
            if self.ch["vendor"] in ("azure", "openai"):
                self.searches = max(self.searches, azure_channel.searches(obj))
        if self.kind == "gpt" and data.get("type") == "response.output_item.done":
            self.said += channel_budget.answer_tokens(data.get("item"))
        elif self.kind != "gpt" and (part := data.get("delta") or data.get("content") or data.get("choices")):
            self.said += channel_budget.answer_tokens(part)
        if complete and (single or data.get("type") in ("message_stop", "response.completed", "response.incomplete", DONE)):
            self.finish()

    def finish(self, fault=None, *, disconnected=False, terminal_error=False):
        if self.done:
            return
        self.done = True
        if not self.count and (self.usage or not (fault or disconnected)):
            # A private alias may be absent from the price catalog. The configured map
            # identifies its public equivalent, but never assume this after a fallback.
            model = self.model
            if self.ch["vendor"] == "azure" or (self.ch.get("model_map") or {}).get(self.original) == model:
                model = self.original   # Azure answers with its base model's name; ours is what the admin assigned
            foreign = self.ch["vendor"] in ("azure", "relay")
            odd = foreign and azure_channel.other_model(self.original, self.target, self.returned)
            if odd:   # paid for at the price of what was asked for, whatever a relay says it used
                mapped = (self.ch.get("model_map") or {}).get(self.original) == self.target or self.ch["vendor"] == "azure"
                model = self.original if mapped else self.target
            if disconnected and not self.direct_gpt and self.s.shutting_down() and (
                    "input_tokens" in self.usage or "output_tokens" in self.usage):
                self.usage.setdefault("input_tokens", 0)
                self.usage.setdefault("output_tokens", 0)
            # Explicit zero is a measurement. Do not replace it with a length estimate.
            if not azure_channel.counted(self.usage) and self.kind != "gemini" and not (
                    self.direct_gpt and (codex_reporting.counters(self.usage, known_read=0)
                                         or usage_costs._count(self.usage.get("total_tokens")))):
                self.usage = {}
            whole = not (fault or disconnected)
            by_length = whole and not self.usage and self.hold is not None
            if foreign and whole:
                self.notes(no_usage=not self.usage, answered=dict(want=model, got=self.returned) if odd else None)
            if by_length:
                self.usage = _by_length(self.kind, self.hold.size, self.said)
            with self.s.db.conn.transaction():
                hold = self.hold
                cut_short = self.official_gpt and fault and not terminal_error
                amount = _receipt(self.s, self.grant, self.ch, model, self.usage, hold, by_length,
                                  interrupted=disconnected or cut_short, terminal_error=terminal_error)
                if terminal_error and disconnected and self.direct_gpt and amount is None:
                    return  # keep the original failure path responsible for closing the reservation
                more = self.searches * azure_channel.SEARCH_USD * Decimal(str(self.ch.get("price_rate") or 1))
                if hold and amount is not None and (fault or disconnected) and not terminal_error:
                    more += max(0, hold.amount - amount)   # cut off: what followed the last report is not known
                if more:
                    channel_budget.add(self.s.db, self.ch["id"], self.s.now()[:10], more)
            if hold:
                hold.open = False
                channel_budget.notify_quietly(self.s, self.ch["id"])
        elif self.hold:
            self.hold.close()
        if disconnected:
            return  # A client cancellation is not a provider outage.
        _mark(self.s, self.ch, self.kind, fault)
        if "lease" in self.grant and (fault or not self.count):
            self.s.db.run("UPDATE gateway_leases SET fault=? WHERE lease=?", fault, self.grant["lease"])


def _bedrock_base(ch, kind, model=""):
    """Native HTTP/SSE routes, never InvokeModel's binary AWS event stream.

    Mantle also serves Anthropic count_tokens. For Responses AWS recommends
    Runtime, with Mantle available via an explicit base for Mantle-only models.
    """
    base = (ch.get("base_url") or "").rstrip("/")
    region = ch.get("region") or ""
    if not base or base == registry.bedrock_url(region, runtime=True):
        if not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", region):
            raise ValueError("Missing Bedrock region")
        if kind == "claude":
            return f"https://bedrock-mantle.{region}.api.aws/anthropic"
        if "gpt-oss" in model:
            return f"https://bedrock-mantle.{region}.api.aws"
        return registry.bedrock_url(region, runtime=True) + "/openai"
    base = base.removesuffix("/v1")
    if kind == "claude":
        return base.removesuffix("/anthropic") + "/anthropic"
    if (urlsplit(base).hostname or "").startswith("bedrock-mantle."):
        return base
    return base.removesuffix("/openai") + "/openai"


def _target(ch, kind, op, key, request, model):
    wire = azure_channel.wire(ch) if ch["vendor"] == "azure" else None
    base = (wire["base"] if wire else _bedrock_base(ch, kind, model) if ch["vendor"] == "bedrock"
            else (ch.get("base_url") or ORIGINS.get(ch["vendor"], "")).rstrip("/"))
    parsed = urlsplit(base)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or (parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "::1", "localhost"))
            or parsed.query or parsed.fragment or not key):
        raise ValueError("invalid channel")
    headers = {"content-type": "application/json", "accept-encoding": "identity"}
    passthrough = ("anthropic-version", "anthropic-beta") if kind == "claude" else ("openai-beta",)
    for name in ("accept", *passthrough):
        if request and name in request.headers:
            headers[name] = request.headers[name]
    if kind == "claude":
        headers.setdefault("anthropic-version", "2023-06-01")
        headers["x-api-key"] = key
    elif ch["vendor"] == "azure":
        headers.update(azure_channel.key_header(wire, key))
        headers.pop("openai-beta", None)   # not part of the v1 interface
        return azure_channel.url(wire, op), headers
    else:
        headers["authorization"] = "Bearer " + key
        if request and kind == "gpt" and _official(ch) and LITE in request.headers:
            headers[LITE] = request.headers[LITE]
    path = (registry.google_url(base, op) if ch["vendor"] == "google" else base.removesuffix("/v1") + "/v1/" + op)
    if request and request.query_params.get("beta") == "true":
        path += "?beta=true"
    return path, headers


def _official(ch):
    """OpenAI itself, the only one that is sure to read Codex's internal form."""
    return ch["vendor"] == "openai" and urlsplit(ch.get("base_url") or ORIGINS["openai"]).hostname == "api.openai.com"


def _public(ch, kind, data):
    """A conversation begun on a subscription still carries Codex's internal tool lists. Anyone but OpenAI may refuse
    them; with `tools` at the top they say nothing new."""
    items = data.get("input")
    if kind != "gpt" or _official(ch) or not data.get("tools") or not isinstance(items, list):
        return data
    kept = [x for x in items if not (isinstance(x, dict) and x.get("type") == "additional_tools")]
    return dict(data, input=kept) if len(kept) < len(items) else data


def _error(status, message):
    return JSONResponse({"type": "error", "error": {"type": "api_error", "message": message}}, status)


def _policy_error(kind, *, stream=False):
    """Build the entire refusal locally, including the SSE event name and fields."""
    code = "content_policy_violation"
    error = dict(type="invalid_request_error", code=code, message=code)
    if kind == "claude":
        payload = dict(type="error", error=error)
    elif stream:
        payload = dict(type="response.failed", response=dict(status="failed", error=error))
    else:
        payload = dict(error=error)
    if stream:
        return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n".encode()
    return JSONResponse(payload, 400)


def _not_allowed(message):
    return JSONResponse({"type": "error", "error": {"type": "invalid_request_error", "code": model_policy.NOT_ALLOWED,
                                                    "message": message}}, 400)


def _mapped(ch, name):
    """What the admin typed for this model in the channel's name table, or None."""
    mapping = ch.get("model_map") or {}
    return mapping.get(name) or next((v for k, v in mapping.items()
                                      if model_policy.canonical(k) == model_policy.canonical(name)), None)


def _spelled(ch, name):
    """This channel's own id for a public model name: its map, then its model list, else the name itself."""
    mapping, ids = ch.get("model_map") or {}, ch.get("ids") or []
    if name in mapping or name in ids:
        return mapping.get(name, name)
    return next((i for i in ids if model_policy.canonical(i) == model_policy.canonical(name)), name)


def talk_only(ch, name):
    return any(model_policy.canonical(m) == model_policy.canonical(name) for m in ch.get("talk_only") or ())


def offers(ch, name, coding=False) -> bool:
    """Whether this channel can provide a model: its name table or its model list has it. coding: and the model ran a
    command in the channel's test."""
    if coding and talk_only(ch, name):
        return False
    return name in (ch.get("model_map") or {}) or _spelled(ch, name) in (ch.get("ids") or ())


def candidates(ch, original, *, soft, prefer_listed):
    """The ids to try in turn for a lease from before the model policy: such a lease has no range of its own."""
    mapping, default = ch.get("model_map") or {}, ch.get("default_model")
    first = mapping.get(original, original)
    if not soft or not default:
        return [first]
    fallback = mapping.get(default, default)
    if prefer_listed and original not in mapping:
        return [fallback]
    return list(dict.fromkeys([first, fallback]))


def _classify(status, data):
    if isinstance(data.get("response"), dict):
        data = data["response"]
    err = data.get("error", data)
    reason = executor_limits.provider_error(err)
    if reason == "api_balance" or status == 402:
        return "api_balance"
    if azure_channel.no_model(data):
        return NO_UPSTREAM if status >= 500 else "model"
    if status in (400, 403, 404, 422) and (executor_limits.REFUSED_RE.search(json.dumps(err, ensure_ascii=False))
            or status == 404 and "model" in str(err).lower()):
        return "model"
    if status in (401, 403):
        return "api_auth"
    if status >= 500 or status in (408, 429):
        return "api_temporary"
    return reason


DONE = "chat.done"      # the [DONE] line that ends a Chat Completions stream


def frame_data(frame):
    payload = b"\n".join(line[5:].lstrip() for line in frame.splitlines() if line.startswith(b"data:"))
    if payload.strip() == b"[DONE]":
        return {"type": DONE}
    return token_usage.parse(payload)


def _public_model(data, name):
    changed = False
    for obj in (data, data.get("response"), data.get("message")):
        if isinstance(obj, dict) and "model" in obj:
            obj["model"] = name
            changed = True
    return changed


async def _frames(s, upstream, key, address=None, public_model=None, observation=None):
    """Split only at SSE record boundaries. Keep comments, indentation, CRLF and data bytes intact."""
    pending = bytearray()
    chunks = upstream.aiter_bytes()
    # Interrupt the next network read, not a complete record in the current
    # buffer. A single chunk may include text and the final usage update.
    while (chunk := await _read(s, anext, chunks, None)) is not None:
        start = max(0, len(pending) - 3)
        pending.extend(chunk)
        while match := _END.search(pending, start):
            stopped = getattr(s.http_server, "stop_started", None)
            if stopped is not None and time.monotonic() - stopped >= STREAM_GRACE_S:
                raise _Stopping
            frame = bytes(pending[:match.end()])
            del pending[:match.end()]
            start = 0
            data = frame_data(frame)
            unsafe = key in frame or (address and address in frame)
            if observation and observation.check_block(data):
                if observation.managed or unsafe:
                    frame = _policy_error(observation.kind, stream=True)
                raise _BlockedFrame(frame)
            if unsafe:
                raise ValueError("unsafe upstream")
            if public_model and _public_model(data, public_model):
                fields = [line for line in frame.splitlines() if line and not line.startswith(b"data:")]
                frame = b"\n".join(fields + [b"data: " + json.dumps(data).encode()]) + b"\n\n"
            yield frame, data
    if pending.strip():
        raise ValueError("incomplete frame")


_END = re.compile(rb"\r?\n\r?\n")
CHECK_SECONDS = 1.0   # how often a stream asks whether its order still holds the lease
FINAL = ("message_stop", "response.completed", "response.incomplete", "error", "response.failed")


class _Lease:
    """Whether a running stream may go on. One look a second, independent of the frames: a stream of many small
    frames costs no more, and one that is silent when its order is cancelled still ends within the second."""
    def __init__(self, valid):
        self.valid, self.gone, self.waiting = valid, False, None
        self.loop = asyncio.get_running_loop()
        self.auth = valid if isinstance(valid, _LeaseCheck) else None
        self.arm()

    def arm(self):
        # A hand-off from the request handler must not reset the one-second deadline.
        at = self.auth.next_check if self.auth else self.loop.time() + CHECK_SECONDS
        self.timer = self.loop.call_at(at, self.tick)

    def tick(self):
        try:
            self.gone = not self.valid()
        except Exception as exc:
            # Never keep forwarding after a failed authorization check.
            self.gone = True
            print(f"model gateway check: {type(exc).__name__}", flush=True)
        if not self.gone:
            self.arm()
        elif self.auth and self.auth.scope:
            self.auth.grant, self.auth.next_check = None, float("inf")
            self.auth.scope.cancel()
        elif self.waiting:
            self.waiting.cancel()

    async def next(self, frames):
        """The next frame, or None at the end of the stream or of the lease."""
        if self.gone:
            return None
        if self.auth and self.auth.scope:
            # ASGI already has a cancellable scope, including downstream writes.
            return await anext(frames, None)
        # A caller consuming the iterator directly has no ASGI scope.
        try:
            with anyio.CancelScope() as self.waiting:
                return await anext(frames, None)
            return None
        finally:
            self.waiting = None

    def close(self):
        self.timer.cancel()


STREAM_GRACE_S = 2.0
RETRY_MESSAGE = "Server shutting down. Try again."


class _Stopping(Exception):
    pass


async def _read(s, operation, *args, **kwargs):
    """Interrupt only the provider I/O. Never cancel the ASGI send or the usage transaction.
    Do not keep a cancel scope open across an async generator yield (the consumer can change)."""
    if s.shutting_down():
        raise _Stopping
    stop = getattr(s.http_server, "stopping", None)
    if stop is None:
        return await operation(*args, **kwargs)

    async def interrupt():
        await stop.wait()
        scope.cancel()

    with anyio.CancelScope() as scope:
        watcher = asyncio.create_task(interrupt())
        try:
            return await operation(*args, **kwargs)
        finally:
            watcher.cancel()
    raise _Stopping


class _Stream(compat_api._CompatStreamResponse):
    shutdown_grace = STREAM_GRACE_S

    def __init__(self, client, upstream, frames, first, observation, valid, every_frame=False,
                 stopping=lambda: False):
        self.client, self.upstream, self.frames = client, upstream, frames
        self.valid, self.observation, self.stopping = valid, observation, stopping
        self.revoked = False
        # A direct answer can be cancelled by shutdown itself. A worker grant
        # must still be valid, including when revocation races the stop signal.
        self.can_settle = lambda: (every_frame and stopping()) or valid()
        # The first frame was already received while the grant was valid. Even
        # sending the response headers can block or be cancelled by the caller.
        observation.observe(first[1])

        async def stream():
            disconnected = True
            lease = (valid.monitor if isinstance(valid, _LeaseCheck) else None) or _Lease(valid)
            try:
                if not valid():
                    self.revoked = True
                    return
                yield first[0]
                while item := await lease.next(frames):
                    frame, data = item
                    # The frame that settles the bill is always checked against the live lease.
                    if lease.gone or ((every_frame or data.get("type") in FINAL) and not valid()):
                        self.revoked = True
                        if every_frame and observation.kind == "gpt" and observation.direct_gpt:
                            # Only the direct reader went away. Do not forward
                            # this frame or read another one. Worker leases stay excluded.
                            observation.meter_received(data)
                        return
                    if data.get("type") in ("error", "response.failed") or (
                            observation.kind == "gemini" and data.get("error")):
                        entry_access.provider_error(observation.grant, data)
                        if azure_channel.filtered(data) and observation.ch["vendor"] == "azure":
                            observation.observe(data)   # the task must read this one itself; the channel is fine
                            observation.finish()
                            yield frame
                            return
                        if observation.kind == "gpt" and observation.direct_gpt:
                            observation.observe(data, complete=False)
                            observation.finish(_classify(500, data), terminal_error=True)
                        else:
                            observation.finish(_classify(500, data))
                        return
                    observation.observe(data)
                    yield frame
                if lease.gone:
                    return
                disconnected = False
            except _Revoked:
                self.revoked = True
            except _BlockedFrame as block:
                yield block.frame
            except _Stopping:
                if not self.can_settle():
                    self.revoked = True
                    return
                if not observation.done and not lease.gone:
                    observation.finish(disconnected=True)
                    error = dict(type="api_error", code="server_shutting_down", message=RETRY_MESSAGE)
                    payload = dict(type="error", error=error)
                    if observation.kind == "gpt":
                        payload.update(code=error["code"], message=error["message"])
                    yield b"event: error\ndata: " + json.dumps(payload).encode() + b"\n\n"
            except (httpx.HTTPError, ValueError):
                disconnected = False  # No replay once the response has started.
            finally:
                lease.close()
                self.revoked = self.revoked or lease.gone
                if (every_frame and observation.kind == "gpt" and observation.direct_gpt
                        and not observation.done and observation.usage and not self.valid()):
                    # The local entry has closed, but the counters were observed
                    # while it was live. This never bypasses a worker lease check.
                    observation.finish(disconnected=True)
                elif not self.revoked and not observation.done and self.can_settle():
                    observation.finish(None if disconnected else "api_temporary", disconnected=disconnected)

        self.hold = getattr(observation, "hold", None)
        super().__init__(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no",
                                                                          "Cache-Control": "no-store"})

    async def stream_response(self, send):
        # Direct answers use an in-memory cancellation flag, with no lease.
        with self.valid.watch() if isinstance(self.valid, _LeaseCheck) else nullcontext() as guard:
            await super().stream_response(send)
        if guard and guard.cancel_called:
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.aclose()

    async def aclose(self):
        try:
            await self.body_iterator.aclose()
            await self.frames.aclose()
            # aclose before the iterator starts skips its finally block. A direct
            # Responses stream may already have a receipt in its first frame.
            seen = self.observation
            if not seen.done and ((self.stopping() and not self.revoked and self.can_settle())
                                  or (seen.kind == "gpt" and seen.direct_gpt and seen.usage)):
                seen.finish(disconnected=True)
        finally:
            if self.hold:
                self.hold.close()   # e.g. the order was cancelled: nobody read the end of it
            await self.upstream.aclose()
            await self.client.aclose()


class Full:
    """The channel's money does not allow this request (now)."""
    def __init__(self, why):
        self.why = why


class Later:
    """A rate limit: the seconds to stay away."""
    def __init__(self, seconds):
        self.seconds = seconds


class Refused:
    """Azure takes no such parameter, and leaving it out would change the answer."""
    def __init__(self, param):
        self.param = param


class Stopped:
    """The channel is out of use until an admin's test passes."""
    def __init__(self, why):
        self.why = why


_UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)   # these never reached the provider


def _body(ch, data, model, raw=None):
    """The request in this channel's words. raw: the bytes as they came, kept when nothing changes."""
    sent = (azure_channel.without_search(data) if ch.get("no_search") else None) or data
    if ch["vendor"] == "azure":
        sent = azure_channel.request(ch, sent, model)
    elif raw and sent is data and model == data.get("model"):
        return raw
    else:
        sent = dict(sent, model=model)
    return json.dumps(sent, ensure_ascii=False).encode()


async def _attempt(s, request, grant, valid, ch, op, original, model, body, data):
    """Return a response or a closed reason code. Never propagate a provider error body or headers.
    A GPT channel may be asked again: once for each optional field it refuses, once without foreign reasoning, once
    without the built-in web search."""
    tried = set()
    keeper = s.db.mirror_models if mirror_models.managed_id(ch["id"]) else registry
    while True:
        result = await _once(s, request, grant, valid, ch, op, original, model, body, data)
        if not isinstance(result, dict):
            if "web_search" in tried and isinstance(result, Response) and result.status_code == 200:
                keeper.note(ch["id"], no_search=True)   # it was the search that was in the way
            return result
        (step, value), = result.items()
        if step in tried or step == "reasoning" and "reasoning" in tried:
            return "api_temporary"
        tried.add(step)
        if step == "reasoning":
            data = value
        elif step == "web_search":
            ch = dict(ch, no_search=True)
        else:
            keeper.drop(ch["id"], step)
            ch = dict(ch, dropped=[*ch.get("dropped", ()), step])
        body = _body(ch, data, model)


def _azure_refusal(ch, status, raw, answer, data, sent, headers, hold):
    """What an Azure refusal means here, or None when the common rules say it."""
    if azure_channel.filtered(answer):
        hold.close(hold.floor)   # reading the prompt is charged
        return Response(raw, status, media_type="application/json")
    common = _classify(status, answer)
    if common in ("api_balance", NO_UPSTREAM):
        return common
    if common == "model" and azure_channel.wire(ch)["shape"] != "azure" and status == 403:
        return "model_access"
    if azure_channel.no_model(answer):
        return Stopped(azure_channel.NO_MODEL)   # the name typed for it is wrong
    code = str(azure_channel.error_of(answer).get("code") or "")
    if status in (401, 403) or code == "DeploymentNotFound":
        return Stopped(azure_channel.reason(status, answer))
    if status == 429 or code in ("too_many_requests", "rate_limit_exceeded"):
        return Later(azure_channel.retry_after(headers))
    if code == "invalid_encrypted_content" and (rest := azure_channel.without_foreign_reasoning(data)):
        return {"reasoning": rest}
    if status == 400 and (param := azure_channel.refused_param(answer)):
        field = azure_channel.droppable(param, sent)
        return {field: None} if field else _search_refused(status, answer, sent) or Refused(param)
    return _search_refused(status, answer, sent)


def _search_refused(status, answer, sent):
    """A refusal of the tools while the built-in search is among them: try once without it. Only that one tool may be
    left out; the channel page says so."""
    err = azure_channel.error_of(answer)
    param = str(err.get("param") or "")
    if at := re.match(r"tools\[(\d+)\]", param):   # it says which one
        tool = dict(enumerate(sent.get("tools") or [])).get(int(at[1]))
        param = "tools" if isinstance(tool, dict) and str(tool.get("type")).startswith("web_search") else ""
    if status in (400, 422) and azure_channel.without_search(sent) and (
            param.startswith("tools") or "web_search" in str(err.get("message") or "")):
        return {"web_search": None}


HEAD_S = 180.0      # a streaming channel that has not even begun to answer is down
QUIET_S = 900.0     # after that it can be silent for minutes: the model is thinking


def _entry_options(asked, dropped):
    """Only direct GPT answers use these defaults. Keep lease requests and the next channel intact."""
    body = asked.copy()
    if "entry.input[0].role" in dropped:
        # A provider without a developer role still needs the complete system message.
        first, *rest = body["input"]
        body["input"] = [dict(first, role="system"), *rest]
    for name in ("reasoning", "text"):
        if name in body:
            kept = {k: v for k, v in body.pop(name).items() if f"entry.{name}.{k}" not in dropped}
            if kept and "entry." + name not in dropped:
                body[name] = kept
    return body


def _entry_refusal(data, asked):
    """Only retry an explicit refusal of an option sent on this attempt, before any answer."""
    field = azure_channel.refused_param(data)
    if field == "safety_identifier" and field in asked:
        return field
    error = azure_channel.error_of(data)
    if error.get("code") == "unsupported_value" and error.get("param") in (
            "input[0].role", "text.verbosity", "reasoning.context"):
        field = error["param"]
    if field == "input[0].role" and asked["input"][0]["role"] == "developer":
        return "entry." + field
    if field in ("text", "text.verbosity", "reasoning", "reasoning.context", "reasoning.effort"):
        name, _, key = field.partition(".")
        if name in asked and (not key or key in asked[name]):
            # Namespace these flags: Azure also reads the channel's dropped list for ordinary task leases.
            return "entry." + field


def platform_request(client, ch, kind, op, request, body):
    from server import site_link_client, site_link_wire as wire
    link = site_link_client.client()
    path = wire.BASE + "model"
    extra = {k: request.headers[k] for k in ("accept", "anthropic-version", "anthropic-beta", "openai-beta", LITE)
             if request and k in request.headers}
    payload = json.dumps(dict(channel=ch["id"], kind=kind, operation=op, body=json.loads(body),
                              headers=extra, beta=bool(request and request.query_params.get("beta") == "true")),
                         allow_nan=False, ensure_ascii=False).encode()
    if len(payload) > wire.MODEL_BODY or not link.hosted or link.retired:
        raise ValueError
    return client.build_request("POST", link.url + path, content=payload, headers=link.headers("POST", path, payload))


def platform_target(s, site, data):
    from types import SimpleNamespace
    if set(data) != {"channel", "kind", "operation", "body", "headers", "beta"}:
        raise ValueError
    kind, op, headers, body = (data[k] for k in ("kind", "operation", "headers", "body"))
    if (op not in OPERATIONS.get(kind, ()) or type(headers) is not dict
            or headers.keys() - {"accept", "anthropic-version", "anthropic-beta", "openai-beta", LITE}
            or any(type(v) is not str or len(v) > 4096 or not v.isprintable() for v in headers.values())
            or type(data["beta"]) is not bool or type(body) is not dict or type(body["model"]) is not str):
        raise ValueError
    model = body["model"]
    ch, key, name = site_models.hosted_target(s, site, data["channel"], kind, model)
    request = SimpleNamespace(headers=headers, query_params={"beta": "true"} if data["beta"] else {})
    url, auth = _target(ch, kind, op, key, request, name)
    return url, auth, dict(body, model=name), kind, model, key


async def platform_response(s, target):
    """Use the existing gateway's stream checks. The mirror owns metering, retries and reservations."""
    url, headers, body, kind, model, key = target
    address = urlsplit(url).hostname.encode()
    client = httpx.AsyncClient(timeout=httpx.Timeout(QUIET_S, connect=10), trust_env=False)
    handed_off = False
    try:
        with site_models.private_transport():
            req = client.build_request("POST", url, headers=headers, json=body)
            response = await client.send(req, stream=True)
        if response.is_success and response.headers.get("content-type", "").startswith("text/event-stream"):
            async def frames():
                try:
                    async for frame, data in _frames(s, response, key.encode(), address, model):
                        decoded = json.dumps(data)
                        if key in decoded or address in decoded.lower().encode():
                            return
                        yield frame
                except (ValueError, OSError, httpx.HTTPError, _Stopping):
                    return
                finally:
                    await client.aclose()
            handed_off = True
            return StreamingResponse(frames(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
        with site_models.private_transport():
            raw = await response.aread()
        data = token_usage.parse(raw)
        if not response.is_success or not data or data.get("error"):
            if content_block.provider_category(data, error=True):
                return _policy_error(kind)
            return _error(response.status_code if 400 <= response.status_code < 600 else 502, "Request rejected")
        _public_model(data, model)
        # Check after decoding JSON escapes and replacing deployment names.
        payload = json.dumps(data)
        if key in payload or address in payload.lower().encode():
            return _error(502, "Request filtered")
        return Response(payload, status_code=response.status_code, media_type="application/json",
                        headers={"Cache-Control": "no-store"})
    finally:
        if not handed_off:
            await client.aclose()


async def _once(s, request, grant, valid, ch, op, original, model, body, asked):
    kind, azure = DIRECT[grant["adapter"]], ch["vendor"] == "azure"
    if _direct_gpt(grant):
        grant.pop("receipt", None)  # the formatter only consumes the current attempt
    platform = mirror_models.managed_id(ch["id"])
    relay = kind == "gpt" and ch["vendor"] == "relay"
    count = op.endswith("/count_tokens")
    client = httpx.AsyncClient(timeout=httpx.Timeout(QUIET_S, connect=10), trust_env=False)
    upstream = hold = None
    handed_off = False
    try:
        try:
            if platform:
                ch, key = s.db.mirror_models.connect(ch, kind)
            else:
                key = registry.secret(ch["id"])
        except Exception:
            return "api_auth"  # never surface vault diagnostics
        if not isinstance(key, str) or not key:
            return "api_auth"
        linked = platform and ch.get("via_primary")
        url, headers = ("", {}) if linked else _target(ch, kind, op, key, request, model)
        public_model = address = None
        if platform:
            # Its address, key and deployment names are the platform's: they leave with this request and never come back
            # in an answer.
            public_model, host = model, urlsplit(url)
            # A vendor's own address is no secret, and an answer about code may well name it.
            if not linked and host.hostname not in OPEN_HOSTS and not host.hostname.endswith((".amazonaws.com", ".api.aws")):
                address = host.netloc.encode()
            deployment = ch["upstream_names"].get(model)
            if not deployment:
                return "model"
        entry = grant.get("entry_api") and kind == "gpt"
        dropped = ch.get("dropped", ())
        if entry and dropped:
            asked = _entry_options(asked, dropped)
        if entry and (azure or _official(ch)) and "safety_identifier" not in dropped:
            asked = dict(asked, safety_identifier=grant["safety_identifier"])
        # A public Messages call can resolve to a different model (alias, backup or
        # platform deployment). Use its limit in both the wire body and the reservation.
        remapped = grant.get("entry_claude_limit") if platform or model != original else None
        if remapped:
            asked = dict(asked, max_tokens=remapped(deployment if platform else model))
        if platform or entry or remapped:
            body = _body(ch, asked, deployment if platform else model)
        req = (platform_request(client, ch, kind, op, request, body) if linked
               else client.build_request("POST", url, headers=headers, content=body))
        if not count:
            # The money is set aside before anything leaves. Free or refused requests give it back below.
            priced = original if azure or _mapped(ch, original) == model else model
            amount, floor = channel_budget.estimate(s.db, ch["id"], grant["adapter"], priced, body, asked,
                                                    s.now()[:10], ch.get("price_rate"))
            rid, why = channel_budget.reserve(s, ch, kind, amount, grant.get("lease"))
            if why:
                return Full(why)
            hold = Hold(s, rid, ch["id"], amount, floor, channel_budget.input_tokens(body))
        try:
            with site_models.private_transport(platform), anyio.fail_after(HEAD_S if asked.get("stream") else QUIET_S):
                upstream = await _read(s, client.send, req, stream=True)
        except _UNSENT:
            if hold:
                hold.close(0)
            raise
        status = upstream.status_code
        observation = Observation(s, grant, dict(ch, endpoint=urlsplit(url).hostname),
                                  model, original, count, hold, valid)
        if upstream.is_success and upstream.headers.get("content-type", "").startswith("text/event-stream"):
            frames = _frames(s, upstream, key.encode(), address, public_model, observation)
            first = await anext(frames, None)
            if not first:
                return "api_temporary"
            if first[1].get("type") in ("error", "response.failed") or (kind == "gemini" and first[1].get("error")):
                observation.meter_received(first[1])
                if entry and (field := _entry_refusal(first[1], asked)):
                    hold.close(0)
                    return {field: None}
                entry_access.provider_error(grant, first[1])
                if azure:
                    own = _azure_refusal(ch, 400, None, first[1], asked, token_usage.parse(body), upstream.headers, hold)
                    if isinstance(own, Response):   # _frames has already refused a frame with the key in it
                        return Response(first[0], 200, media_type="text/event-stream")
                    if own is not None:
                        hold.close(hold.floor)
                        return own
                if relay and (own := _search_refused(400, first[1], token_usage.parse(body))):
                    hold.close(0)
                    return own
                return _classify(400, first[1]) or "api_temporary"
        else:
            raw = await _read(s, upstream.aread)
            data = token_usage.parse(raw)
            if observation.check_block(data if data or upstream.is_success else raw.decode(errors="replace"),
                                       error=not upstream.is_success, single=True):
                if platform or key.encode() in raw or address and address in raw:
                    return _policy_error(kind)
                return Response(raw, status, media_type="application/json")
            if (not upstream.is_success or data.get("error")) and key.encode() not in raw and not (address and address in raw):
                observation.meter_received(data)
            if (entry and (status in (400, 422) or upstream.is_success and data.get("error"))
                    and (field := _entry_refusal(data, asked))):
                hold.close(0)
                return {field: None}
            if not upstream.is_success or data.get("error"):
                entry_access.provider_error(grant, data)
            if not upstream.is_success:
                own = (_azure_refusal(ch, status, raw, data, asked, token_usage.parse(body), upstream.headers, hold)
                       if azure else _search_refused(status, data, token_usage.parse(body)) if relay else None)
                if isinstance(own, Response) and (key.encode() in raw or address and address in raw):
                    own = _error(status, "Request filtered")
                if hold and status not in (408, 504):   # a gateway time-out may have been answered and charged
                    hold.close(0)
                if own is not None:
                    return own
                reason = _classify(status, data)
                if status == 403 and reason == "model":
                    return "model_access"
                return reason or (_error(status, "Request rejected") if 400 <= status < 500 else "api_temporary")
            if not data or key.encode() in raw or (address and address in raw):
                return "api_temporary"
            if "error" in data and data["error"]:
                return _classify(500, data)
            if public_model and _public_model(data, public_model):
                raw = json.dumps(data).encode()
            first = None
        if not valid():
            if observation.direct_gpt:
                observation.meter_received(first[1] if first else data)
            raise HTTPException(401)
        if "lease" in grant and not observation.count:
            s.db.run("""UPDATE tasks SET policy_selected=json_set(policy_selected,'$.platform',?),
                        policy_attempts=json_set(policy_attempts,'$[#-1].platform',?)
                        WHERE id=? AND leased_at=?""", ch["name"], ch["name"], grant["task_id"], grant["leased_at"])
        if first:
            stream = _Stream(client, upstream, frames, first, observation, valid,
                             every_frame=request is None,   # a direct answer's check is a flag in memory
                             stopping=s.shutting_down)
            handed_off = True
            return stream
        observation.observe(data, single=True)
        return Response(raw, status, media_type="application/json")
    except _BlockedFrame as block:
        return Response(block.frame, 200, media_type="text/event-stream")
    except _Stopping:
        response = _error(503, RETRY_MESSAGE)
        response.headers["Retry-After"] = "2"
        return response
    except (httpx.HTTPError, ValueError, OSError):
        return "api_temporary"
    finally:
        if not handed_off:
            if hold:
                hold.close()   # it was sent, and what it cost was never said
            if upstream is not None:
                await upstream.aclose()
            await client.aclose()


@router.post("/v1/responses")
@router.post("/v1/messages")
@router.post("/v1/messages/count_tokens")
async def forward(request: Request, project: str, task_id: str, lease: int, kind: str):
    from server import app as s
    op = request.url.path.rsplit("/v1/", 1)[1]
    auth = request.headers.get("authorization", "")
    if op not in OPERATIONS.get(kind, ()) or not auth.startswith("Bearer ") or not 0 < lease < 2**63:
        raise HTTPException(401)
    digest = hashlib.sha256(auth[7:].encode()).digest()

    valid = _LeaseCheck(s, project, task_id, lease, kind, digest)
    if not (grant := valid()):
        raise HTTPException(401)
    if s.safety_tasks.gateway_blocked(s, task_id, grant["leased_at"]):
        return _policy_error(kind)
    with valid.watch():
        raw = await request.body()
        data = token_usage.parse(raw)
        original = data.get("model")
        if not isinstance(original, str) or not original:
            return _error(400, "Missing model")
        return await route(s, grant, valid, op, data, request=request, raw=raw)
    raise HTTPException(401)  # revoked before a response could be handed off


async def route(s, grant, valid, op, data, *, request=None, raw=None):
    """One upstream path for authenticated worker leases and the direct answer API."""
    original = data["model"]
    kind = DIRECT[grant["adapter"]]
    allowed = model_policy.grant_scope(grant.get("model_scope"))
    group = model_policy.group(s, kind) if allowed is not None else None
    if allowed is not None and not model_policy.permits(allowed, original):
        return _not_allowed(model_policy.order_refusal(group, allowed, original))   # not forwarded, nothing to charge
    soft = grant.get("soft_model") == original
    fault = grant.get("fault") or "api_temporary"
    refused = asked = False
    outside = unaccepted = None
    started, over = time.monotonic(), None
    needs_commands = grant.get("task_type") == "coding"
    checked_commands = needs_commands or "lease" not in grant
    # First the sources that have the model asked for. Only when none of them can answer it: the site's backup, and
    # only for an order that named nothing. A source without the model is passed over, never asked for another one.
    backup = (group or {}).get("backup") if soft else None
    names = [original] + ([backup] if backup and model_policy.canonical(backup) != model_policy.canonical(original) else [])
    # The CLI's own background model is not what the order was placed for: it does not move the order.
    main = allowed is None or soft or not grant.get("soft_model") and original == (grant.get("task_model") or original)
    strict = True
    if not main and not any(offers(ch, original) for ch, _ in source_policy.State().routes(grant["adapter"])):
        strict = False   # listed nowhere: the source in use may still know it
    rounds = iter(names)
    name, waiting = next(rounds), False
    while name:
        tried = set()
        waiting = False   # this channel only needs a moment: a rate limit, or money others have set aside
        # Re-read the registry after each network round trip. A backup may have
        # been disabled, re-keyed, re-ordered or reached its cap in the meantime.
        while found := source_policy.next_channel(
                grant, tried, None if allowed is None or not strict else lambda ch: offers(ch, name, needs_commands)):
            ch, source = found
            tried.add(ch["id"])
            # A fallback can differ from the channel approved at lease time.
            # Do not load prompts on the ordinary gateway path or for the direct answer API.
            if talk_only(ch, name):
                if not checked_commands:
                    order = s.db.one("SELECT prompt,task_type,internal_job,require_changes FROM tasks WHERE id=?",
                                     grant["task_id"])
                    needs_commands, checked_commands = command_tools.required(order or {}), True
                if needs_commands:
                    continue
            if (grant.get("safety_review") or grant.get("single_channel")) and source != grant["source_id"]:
                continue  # a review or a final entry retry stays on its selected channel
            platform, azure = mirror_models.managed_id(ch["id"]), ch["vendor"] == "azure"
            if azure and not platform:   # only what the admin gave a deployment for: any other name would be one nobody made
                target = next((d for m, d in ch["model_map"].items()
                               if model_policy.canonical(m) == model_policy.canonical(name)), None)
                if not target:
                    refused = True
                    continue
                models = [target]
            elif allowed is None:
                models = candidates(ch, original, soft=soft, prefer_listed=request is None or ch["vendor"] == "bedrock")
            else:
                mapped = _mapped(ch, name)
                target = mapped or _spelled(ch, name)
                if not (model_policy.mapped_permitted(s, allowed, name, target) if mapped else
                        model_policy.target_permitted(allowed, name, target)):
                    outside = outside or target
                    continue
                models = [target]
            if main and not source_policy.move(grant, ch, source):
                continue
            sent = _public(ch, kind, data)
            for i, model in enumerate(models):
                if not valid():
                    raise HTTPException(401)
                asked = True
                body = _body(ch, sent, model, raw if sent is data else None)
                result = await _attempt(s, request, grant, valid, ch, op, name if azure else original, model, body, sent)
                if isinstance(result, Response):
                    if request is None:
                        grant["target_model"] = name if azure else model
                    return result
                if isinstance(result, Full):
                    over = result.why
                    waiting = waiting or over == channel_budget.BUSY
                    break
                if isinstance(result, Later):
                    waiting = waiting or result.seconds <= WAIT_S / 2
                    _mark(s, ch, kind, "api_temporary", result.seconds)
                    break
                if isinstance(result, Refused):
                    asked, unaccepted = True, f"{ch['name']} 不支持参数 {result.param}，请求未发送。"
                    break
                if isinstance(result, Stopped):
                    if platform:   # the platform looks after its key and deployments: rest, then ask again
                        _mark(s, ch, kind, "api_auth")
                    else:
                        registry.stop(ch["id"], result.why)
                    fault = "api_auth"
                    break
                if result in ("model", "model_access") and i + 1 < len(models):
                    continue
                if result == NO_UPSTREAM:
                    fault = "api_temporary"
                    _mark(s, ch, kind, fault, why=azure_channel.NO_MODEL)
                    break
                if result == "model":   # the name is unknown here
                    refused = True
                    break
                fault = "api_auth" if result == "model_access" else result
                _mark(s, ch, kind, fault)
                break
        waiting = waiting or _cooling(s, grant, kind)
        if waiting and time.monotonic() - started < WAIT_S:
            await asyncio.sleep(0.5)
            if not valid():
                raise HTTPException(401)
            if request is not None and await request.is_disconnected():
                raise HTTPException(499)
            over = None
            continue
        name = next(rounds, None)
    if outside and not asked:
        return _not_allowed(model_policy.order_refusal(group, allowed, outside))
    if refused:
        return _error(400, "Model not supported")
    if unaccepted:
        return _error(400, unaccepted)
    over = over or _over(grant)
    if over:
        fault = BUDGET
    if "lease" in grant:
        s.db.run("UPDATE gateway_leases SET fault=? WHERE lease=?", fault, grant["lease"])
    if over and over != LIMIT:   # a status the CLI does not repeat: the order moves on at once
        return _error(402, f"{(grant.get('source_name') or 'API').split(' · ')[0]} " + (
            over if over != channel_budget.BUSY else channel_budget.SPENT))
    return _error(503, "Upstream unavailable: " + (_resting(grant, fault) or source_policy.no_source(names)))


def _resting(grant, fault):
    """Which channels just failed, and why: the reason belongs to them, not to the model."""
    names = [ch["name"] for ch, why in source_policy.State().routes(grant["adapter"])
             if why in (COOLING, RESTING)]
    why = executor_limits.PROVIDER_FAULTS.get(fault)
    return f"{'、'.join(names)} {why}" if names and why else ""


def _own(grant):
    """(channel, why not) of the source this order is on."""
    return next(((ch, why) for ch, why in source_policy.State().routes(grant["adapter"])
                 if source_policy.channel_source(ch, DIRECT[grant["adapter"]]) == grant.get("source_id")), (None, None))


def _over(grant):
    why = _own(grant)[1]
    return why if why in (LIMIT, *channel_budget.OVER, channel_budget.TIGHT) else None


def _cooling(s, grant, kind):
    """Azure's rate limit on this order's own channel ends soon, whoever ran into it: worth waiting for."""
    ch, why = _own(grant)
    if not ch or ch["vendor"] != "azure" or why not in (COOLING, RESTING):
        return False
    row = s.db.one("SELECT until FROM gateway_cooldown WHERE channel=? AND kind=?", ch["id"], kind)
    return not row or row["until"] <= s.now(WAIT_S / 2)
