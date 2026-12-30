"""Official API equivalents for the usage overview. No billing or changes to token counters."""
import hashlib
import json
import logging
import math
import re
from collections import Counter
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from functools import lru_cache
from itertools import chain
from time import time
from urllib.parse import urlsplit

from common import codex_reporting
from server import run_models

try:
    import server.official_prices as official_prices
except ModuleNotFoundError as exc:
    if exc.name != "server.official_prices":
        raise
    official_prices = None  # The metering migration can precede the independent price feed.


_LOG = logging.getLogger(__name__)
BUCKETS = {"claude_code": "claude", "codex": "gpt", "gemini": "gemini"}
# "other" is only left for what has no more specific cause: an unparseable stored amount or projection, or
# an exception while reviewing one. The specific causes formerly folded into it:
#   bad_time           a usage event without a valid UTC timestamp, or after the settlement day; a pruned lease
#                      spanning days; a saved entry dated on another day than its settlement
#   usage_mismatch     counters contradicting each other: turn total != input + output, fewer requests than
#                      receipts, a rollup smaller than its receipts, a replay with other counts, task_tokens
#                      disagreeing with a retained completion or with the executor's own session record
#   evidence_conflict  a saved projection whose binding key or frozen amount no longer verifies
#   unknown_adapter    a ledger row without a known adapter (token_usage._cost_sql)
REASONS = ("no_usage", "no_model", "no_rate", "no_context", "pending", "other",
           "bad_time", "usage_mismatch", "evidence_conflict", "unknown_adapter")
# Append new columns so old five-counter evidence keeps its meaning.
# thinking is Gemini's separately reported thinking tokens, billed at the output rate.
FIELDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h",
          "cache_write_30m", "cache_write_12h", "thinking")
# A completed review authenticates usage, not price availability. Include
# mixed leases whose first missing reason may mask an unquoted sibling.
RETRYABLE = """pending=1 OR ((amount IS NULL OR incomplete=1) AND
    (reason IN ('pending','no_rate','no_context') OR reason IS NULL OR evidence_key IS NOT NULL))"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_usd(
    task_id TEXT, part INTEGER, evidence TEXT, amount TEXT, incomplete INTEGER,
    price_info TEXT, pending INTEGER, reason TEXT, evidence_key TEXT, reviewed INTEGER DEFAULT 0,
    PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_late_postings(
    id INTEGER PRIMARY KEY, posted_day TEXT NOT NULL DEFAULT (date('now')), day TEXT NOT NULL,
    task_id TEXT, part INTEGER, adapter TEXT NOT NULL, model TEXT NOT NULL,
    usd TEXT NOT NULL, tokens INTEGER NOT NULL, caller TEXT, channel TEXT, requests INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS late_posting_date ON usage_late_postings(posted_day);
CREATE INDEX IF NOT EXISTS late_task_date ON usage_late_postings(day);
CREATE TABLE IF NOT EXISTS usage_receipt_status(
    task_id TEXT, part INTEGER, needs_requests INTEGER, finance TEXT, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS receipt_status_changed AFTER UPDATE OF evidence,amount,reason ON usage_usd
BEGIN DELETE FROM usage_receipt_status WHERE task_id=OLD.task_id AND part=OLD.part; END;
CREATE TRIGGER IF NOT EXISTS receipt_status_deleted AFTER DELETE ON usage_usd
BEGIN DELETE FROM usage_receipt_status WHERE task_id=OLD.task_id AND part=OLD.part; END;
CREATE TABLE IF NOT EXISTS usage_cost_summary(
    task_id TEXT, part INTEGER, projection TEXT, fallback_amount TEXT, PRIMARY KEY(task_id,part)) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS usage_cost_invalidate AFTER UPDATE OF evidence ON usage_usd
BEGIN DELETE FROM usage_cost_summary WHERE task_id=OLD.task_id AND part=OLD.part; END;
CREATE TRIGGER IF NOT EXISTS usage_cost_forget AFTER DELETE ON usage_usd
BEGIN DELETE FROM usage_cost_summary WHERE task_id=OLD.task_id AND part=OLD.part; END;
CREATE TABLE IF NOT EXISTS usage_refresh_days(day TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS usage_refresh_attempts(day TEXT PRIMARY KEY, attempts INTEGER, next_try INTEGER);
"""


def install(conn):
    from server import internal_settlement
    conn.executescript(SCHEMA)
    internal_settlement.install(conn)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(usage_usd)")}
    for name, decl in (("amount", "TEXT"), ("reason", "TEXT"), ("pending", "INTEGER DEFAULT 0"), ("price_info", "TEXT"),
                       ("evidence", "TEXT"), ("incomplete", "INTEGER DEFAULT 1"), ("evidence_key", "TEXT"),
                       ("reviewed", "INTEGER DEFAULT 0"), ("estimated_amount", "TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE usage_usd ADD COLUMN {name} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS usage_pending ON usage_usd(pending) WHERE pending=1")
    conn.execute(f"CREATE INDEX IF NOT EXISTS usage_quote_retry ON usage_usd(task_id,part) WHERE {RETRYABLE}")
    register(conn)
    if official_prices is not None:
        official_prices.init_prices(conn)


def register(conn):
    from server import usage_finance
    conn.create_aggregate("usage_confirmed", 13, usage_finance.Aggregate)
    conn.create_aggregate("usage_cost", 4, _Aggregate)
    conn.create_aggregate("usage_display_cost", 7, _DisplayAggregate)


def _count(value):
    return type(value) is int and 0 <= value < 2**60


def _claude_counts(u):
    raw, out, read, write = (u.get(k) for k in ("input_tokens", "output_tokens",
                                                "cache_read_input_tokens", "cache_creation_input_tokens"))
    if not all(map(_count, (raw, out, read))):
        return
    split = u.get("cache_creation")
    if split is None:
        if _count(write) and write == 0:
            return raw, out, read, 0, 0
        return  # A positive creation total alone says nothing about its TTL.
    if not isinstance(split, dict):
        return
    short, long = (split.get(k, 0) for k in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"))
    if not _count(short) or not _count(long):
        return
    if "cache_creation_input_tokens" in u:
        if not _count(write) or write != short + long:
            return
    elif not {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"} <= split.keys():
        return
    return raw, out, read, short, long


_MODEL_FIELDS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
_TOTAL_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_TTLS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _claude_turn(obj, models, messages):
    """A result is a delta. Some CLI versions report session totals by model.

    A single modelUsage key identifies the model. A larger total
    cannot supply any counters (including duration) for the current result.
    """
    usage, breakdown = obj.get("usage"), obj.get("modelUsage", {})
    if (not isinstance(usage, dict) or not isinstance(breakdown, dict)
            or not all(_count(usage.get(k)) for k in _TOTAL_FIELDS[:3])
            or not (_count(usage.get(_TOTAL_FIELDS[3])) or _claude_counts(usage))):
        return None, False
    if len(breakdown) == 1:
        name, summary = next(iter(breakdown.items()))
        if not isinstance(summary, dict) or not isinstance(name, str):
            return None, False
        observed = {re.sub(r"\[1[mM]\]$", "", m) for m in models}
        values = [usage.get(key) for key in _TOTAL_FIELDS]
        totals = [summary.get(key) for key in _MODEL_FIELDS]
        if ((not observed or observed == {re.sub(r"\[1[mM]\]$", "", name)}) and all(map(_count, values))
                and all(map(_count, totals)) and values != totals
                and all(n >= v for n, v in zip(totals, values))):
            obj = dict(obj, modelUsage={name: {}})
        elif "cache_creation" not in usage and usage.get("cache_creation_input_tokens"):
            # Even an equal cumulative endpoint cannot provide a missing
            # per-result duration. First reject a contradictory breakdown.
            if any(k in summary for k in ("cache_creation", "cacheCreation5mInputTokens",
                                          "cacheCreation1hInputTokens")):
                if not _claude(obj, models, messages):
                    return None, False
                obj = dict(obj, modelUsage={name: {}})
    missing = []
    rows = _claude(obj, models, messages, unsplit=missing)
    if rows is not None:
        return rows, False
    if missing and "cache_creation" not in usage and all(_count(usage.get(k)) for k in _TOTAL_FIELDS):
        # Leave the entire write counter in the uncovered balance. Never
        # attribute an ordinary input rate or a default TTL to these tokens.
        name = missing[0][0]
        return {name: (*[usage[k] for k in _TOTAL_FIELDS[:3]], 0, 0)}, True
    return None, False


def _claude(obj, models, messages, *, unsplit=None):
    """Reconcile the CLI result with modelUsage. Never add a breakdown to its total."""
    usage, breakdown = obj.get("usage", {}), obj.get("modelUsage", {})
    if not isinstance(usage, dict) or not isinstance(breakdown, dict):
        return
    # A context option may appear on the CLI side only. Require the bare
    # model ID on the other side, never strip an arbitrary model suffix.
    names = set(breakdown) or models
    if not names or any(not isinstance(m, str) or not run_models.MODEL_RE.fullmatch(m) for m in names):
        return

    def canonical(name):
        base = re.sub(r"\[1[mM]\]$", "", name)
        return base if base in models or base in names else name

    if not {canonical(m) for m in models} <= {canonical(m) for m in names}:
        return
    # Some versions omit modelUsage or give totals only. Distinct assistant
    # receipts can still prove all per-model rows against the final usage.
    if not breakdown and len(names) > 1 and messages:
        complete = _claude_counts(usage)
        by_model = {}
        for model, counts in messages.values():
            values = by_model.setdefault(canonical(model), [0] * 5)
            for i, value in enumerate(counts):
                values[i] += value
        totals = tuple(map(sum, zip(*by_model.values())))
        if (set(by_model) == {canonical(n) for n in names}
                and (complete == totals or (usage.get("cache_creation") is None
                     and all(_count(usage.get(k)) and usage[k] == n for k, n in
                             zip(_TOTAL_FIELDS, (*totals[:3], sum(totals[3:]))))))):
            return {name: tuple(counts) for name, counts in by_model.items()}
    rows, splits = {}, {}
    for name in names:
        data = breakdown.get(name, {})
        key = canonical(name)
        if not isinstance(data, dict) or key in rows:
            return
        # A single model can rely on the final report for missing fields.
        row = []
        for field, total in zip(_MODEL_FIELDS, _TOTAL_FIELDS):
            n = data.get(field, usage.get(total) if len(names) == 1 else None)
            if n is None and field == "cacheCreationInputTokens" and field not in data and len(names) == 1:
                counts = _claude_counts(usage)
                if counts:
                    n = sum(counts[3:])
            if not _count(n):
                return
            row.append(n)
        rows[key] = row
        split = data.get("cache_creation")
        for field, ttl in zip(("cacheCreation5mInputTokens", "cacheCreation1hInputTokens"), _TTLS):
            if field in data:
                if split is None:
                    split = {}
                if not isinstance(split, dict) or (ttl in split and split[ttl] != data[field]):
                    return
                split = {**split, ttl: data[field]}
        if split is not None:
            counts = _claude_counts(dict(zip(_TOTAL_FIELDS, row), cache_creation=split))
            if not counts:
                return
            splits[key] = counts[3:]
        elif row[3] == 0:
            splits[key] = (0, 0)

    totals = tuple(map(sum, zip(*rows.values())))
    if any(k in usage and (not _count(usage[k]) or usage[k] != n) for k, n in zip(_TOTAL_FIELDS, totals)):
        return
    # Some CLI versions include durations only on individual assistant
    # messages. Use distinct provider message IDs and require exact agreement
    # with the model's entire cache write count. Partial output is never added.
    for name, row in rows.items():
        if name in splits:
            continue
        writes = [counts[3:] for m, counts in messages.values() if canonical(m) == name]
        if writes and sum(map(sum, writes)) == row[3]:
            splits[name] = tuple(map(sum, zip(*writes)))
    if usage.get("cache_creation") is not None:
        counts = _claude_counts(dict(zip(_TOTAL_FIELDS, totals), cache_creation=usage["cache_creation"]))
        if not counts:
            return
        remaining = [n - sum(pair[i] for pair in splits.values()) for i, n in enumerate(counts[3:])]
        unknown = rows.keys() - splits.keys()
        if min(remaining) < 0 or (all(remaining) and len(unknown) > 1):
            return
        for key in unknown:
            splits[key] = tuple(min(rows[key][3], n) for n in remaining)
    if len(splits) == len(rows):
        return {name: (*row[:3], *splits[name]) for name, row in rows.items()}
    if unsplit is not None and len(rows) == 1:
        # All model and aggregate counts agree, only the write duration is unknown.
        unsplit.append((next(iter(rows)), sum(totals)))


def _codex_entry(day, model, counts, *, single):
    raw, out, read, half, long = counts
    half, long = half or 0, long or 0
    # Both reads and writes are subsets of the reported inclusive input.
    # Keep the original context for tier selection BEFORE reducing ordinary input.
    return {"day": day, "model": model, "tokens": [raw - read - half - long, out, read, 0, 0, half, long],
            "context_tokens" if single else "input_bound": raw}


def _request_count(obj):
    usage = obj.get("usage")
    counts = [d["request_count"] for d in (obj, usage) if isinstance(d, dict) and "request_count" in d]
    if any(not _count(n) or not n or n != counts[0] for n in counts):
        return -1
    return counts[0] if counts else None


def _rollup_matches(summary, requests, gaps):
    """A complete rollup must match. With missing headers it must cover every known subset."""
    if not isinstance(summary, dict):
        return False
    sums = [sum(n or 0 for n in column) for column in zip(*(r[2] for r in requests))]

    def covers(n, known):
        return _count(n) and (n >= known if gaps else n == known)

    if "total_tokens" in summary:
        if not covers(summary["total_tokens"], sums[0] + sums[1]):
            return False
        if "input_tokens" in summary and "output_tokens" in summary:
            if (not _count(summary["input_tokens"]) or not _count(summary["output_tokens"])
                    or summary["total_tokens"] != summary["input_tokens"] + summary["output_tokens"]):
                return False
        # Only explicit per-response counts supply an omitted split.
        summary = {"input_tokens": sums[0], "output_tokens": sums[1], **summary}
    reported = codex_reporting.counters(summary, known_read=sums[2])
    if not reported or any(n is not None and not covers(n, known) for n, known in zip(reported, sums)):
        return False
    # Any additional cache activity must fit inside additional inclusive input.
    extra_cache = sum(n - known for n, known in zip(reported[2:], sums[2:]) if n is not None)
    return extra_cache <= reported[0] - sums[0]


def confirmations(task):
    """Older events retained the live generation in run_models.reported only.
    Never associate attempts by list position, start intent or a machine default.
    """
    if "run_models" not in task.keys() or not task["run_models"]:
        return set()
    facts = set()
    for entry in run_models.load({"run_models": task["run_models"]}) or []:
        reported = entry.get("reported")
        if entry.get("adapter") != "codex" or not isinstance(reported, list):
            continue
        for fact in reported:
            if (isinstance(fact, dict) and type(fact.get("executor_lease")) is int
                    and all(isinstance(v, str) for v in (entry.get("worker_id"), fact.get("model"), fact.get("source")))):
                facts.add((entry["worker_id"], fact["executor_lease"], fact["source"], fact["model"]))
    return facts


ROLLOUT_SOURCE = "rollout.turn_context"


def rollout_models(task, worker, lease):
    """Every model the executor's rollout.turn_context reports named for one executor lease of one worker.

    Only the lease's own generation counts (exec_report / rollout bound to executor_lease == the scheduler's
    leased event id). Requested models (worker.launch, requested) are never read here.
    """
    if type(lease) is not int or "run_models" not in task.keys() or not task["run_models"]:
        return set()
    names = set()
    for entry in run_models.load({"run_models": task["run_models"]}) or []:
        if entry.get("adapter") != "codex" or entry.get("worker_id") != worker:
            continue
        seen = entry.get("rollout")
        if isinstance(seen, dict) and seen.get("executor_lease") == lease:
            values = seen.get("models")
            if not isinstance(values, list) or not values or not all(isinstance(m, str) for m in values):
                return {None}   # damaged: never a single model
            names.update(values)
        report = entry.get("exec_report")
        if (isinstance(report, dict) and report.get("executor_lease") == lease
                and isinstance(report.get("reported"), dict)
                and report["reported"].get("source") == ROLLOUT_SOURCE):
            model = report["reported"].get("model")
            if isinstance(model, str):
                names.add(model)
    return names


def rollout_model(task, worker, lease):
    """The single rollout model of this executor lease, or None (none reported, or more than one)."""
    names = rollout_models(task, worker, lease)
    if len(names) == 1:
        model = next(iter(names))
        if isinstance(model, str) and run_models.MODEL_RE.fullmatch(model):
            return model
    return None


def claude_history(task, worker, lease, *, last):
    """Only the final lease can use tasks.leased_at. Never match by host or list position."""
    if "run_models" not in task.keys() or not task["run_models"]:
        return set()
    keys = {f"e{lease}"} if lease is not None else set()
    if (last and task["adapter"] == "claude_code" and task["worker_id"] == worker
            and "leased_at" in task.keys() and task["leased_at"]):
        keys.add(task["leased_at"])
    names = set()
    for record in run_models.load({"run_models": task["run_models"]}) or []:
        if (record.get("adapter") != "claude_code" or record.get("worker_id") != worker
                or not isinstance(record.get("lease"), str) or record["lease"] not in keys):
            continue
        for field in ("models", "usage"):
            values = record.get(field, [])
            if not isinstance(values, list) or not all(isinstance(m, str) for m in values):
                return set()
            names.update(values)
        report = record.get("exec_report")
        if isinstance(report, dict):
            fact = report.get("reported")
            if isinstance(fact, dict) and fact.get("source") == "system.init":
                generation = report.get("executor_lease")
                if generation is not None and (type(generation) is not int or generation <= 0
                                                or lease is not None and generation != lease):
                    return set()
                name = fact.get("model")
                if not isinstance(name, str) or not run_models.MODEL_RE.fullmatch(name):
                    return set()
                names.add(name)
    return names if len(names) == 1 else set()


def gemini_history(task, worker, lease, *, last):
    """Only the lease's own recorded gemini.init model, never a request or default."""
    if "run_models" not in task.keys() or not task["run_models"]:
        return set()
    keys = {f"e{lease}"} if lease is not None else set()
    if (last and task["adapter"] == "gemini" and task["worker_id"] == worker
            and "leased_at" in task.keys() and task["leased_at"]):
        keys.add(task["leased_at"])
    names = set()
    for record in run_models.load({"run_models": task["run_models"]}) or []:
        if (record.get("adapter") != "gemini" or record.get("worker_id") != worker
                or not isinstance(record.get("lease"), str) or record["lease"] not in keys):
            continue
        values = record.get("models", [])
        if not isinstance(values, list) or not all(isinstance(m, str) for m in values):
            return set()
        names.update(values)
    return names if len(names) == 1 else set()


def _gemini_counts(usage):
    """The four separable counters. Missing or invalid ones are unknown, never zero."""
    if not isinstance(usage, dict):
        return
    raw, out, read, think = (usage.get(k) for k in ("input_tokens", "output_tokens",
                                                     "cached_input_tokens", "thinking_tokens"))
    if not all(map(_count, (raw, out, read, think))) or read > raw:
        return
    return raw, out, read, think


class Meter:
    """Evidence within a single scheduler lease. Discard model associations at each turn boundary."""

    def __init__(self, adapter, lease, day, *, worker=None, confirmed=(), snapshot=True, history=(), rollout=None):
        self.adapter, self.lease, self.day = adapter, lease, day
        # Codex: the single rollout.turn_context model of this executor lease (rollout_model), or None.
        # It only fills a completion that names no model; a completion's own differing model is a conflict.
        self.rollout = rollout
        self.worker, self.confirmed = worker, confirmed
        self.snapshot, self.history = snapshot, history
        self.messages = {}
        self.message_days = {}
        self.message_events = {}
        self.message_conflict = False
        self.message_writes = {}
        self.closed_messages = set()
        self.message_tail = False
        self.interrupted_tokens = None
        # Usage of a turn that never closed: provider ID -> [model, day, event, counters].
        # A streamed message repeats its ID with growing counters, so keep the largest.
        self.open_calls = {}
        self.open_mixed = False     # an open call that cannot be matched one to one with a receipt
        self.turn_open = True
        self.closed_calls = set()
        self.initial = set()
        self.models = set()
        self.seen = set()
        self.entries = []
        # Private links to server event rows. Never read these from a report
        # or include them in the mutable usage_usd JSON.
        self.observations = []
        self.unsplit = []  # verified per-lease totals lacking a billing category
        self.request_counts = []
        self.requests = {}  # same-turn response key -> (usage day, counters, event)
        self.headers = {}  # same-turn response key -> reported model, None for rejected/conflicting evidence
        self.response_keys = {}  # earlier turns: replay check only, never a source of missing fields
        self.turn_key = None
        self.incomplete = False
        self.reason = None

    def delivery_gap(self):
        """An absent batch could contain a rollup or boundary. Keep only settled turns."""
        self.incomplete = True
        self.reason = self.reason or "no_usage"
        self.models.clear()
        self.headers.clear()
        self.requests.clear()
        self.turn_key = None

    def _observed(self, entry, event):
        self.entries.append(entry)
        self.observations.append((entry, event))

    def observe(self, event, obj):
        if not self.lease or self.adapter not in BUCKETS:
            return
        kind = obj.get("type")
        codex = self.adapter == "codex"
        final = kind == ("turn.completed" if codex or self.adapter == "gemini" else "result")
        # Modern Codex confirmations are bound to the live executor generation.
        # NULL in an old row is not confirmation. Claude also has older CLI
        # streams bound by the scheduler's lease snapshot and stdout boundaries.
        generation = event["executor_lease"] if "executor_lease" in event.keys() else None
        info = codex_reporting.metadata(obj) if codex else None
        if generation is None and codex and info and info[0] == "reported":
            model = info[2].get("model")
            if ((self.worker, self.lease, info[1], model) in self.confirmed or
                    (final and not model and info[1] == "turn.completed" and self.models
                     and None not in self.models)):
                # Older turns retained confirmation on response.completed
                # only. The rollup can reconcile those same-turn responses.
                generation = self.lease
        if final and obj.get("usage"):
            self.closed_calls.update(self.open_calls)
            self.open_calls.clear()     # the closing report owns these calls, even when it is not trusted
            self.turn_open = False
        if codex and kind == "turn.started":
            self.turn_open = True
            self._codex(self.day, obj, info)  # clear associations even for a pre-generation boundary
            return
        if generation != self.lease and (codex or generation is not None or not (self.snapshot or self.history)):
            trusted = False
        else:
            trusted = not any(k in obj for k in ("role", "tool_call_id", "tool_result", "tool_output", "tool"))
        if not trusted:
            if final:
                self.incomplete = True
                self.reason = self.reason or "no_model"
                self.models.clear()
                self.initial.clear()
                self.messages.clear()
                self.message_conflict = False
                self.requests.clear()
                self.turn_key = None
                self.headers.clear()
            return
        # The report filter remains the task finish day. Rates belong to the
        # server's UTC timestamp of the usage event, including across retries.
        stamp = event["ts"] if "ts" in event.keys() else None
        day = stamp[:10] if isinstance(stamp, str) else ""
        try:
            dated = date.fromisoformat(day).isoformat() == day and day <= self.day
        except (ValueError, TypeError):
            dated = False
        if not dated and (final or kind == "response.completed"):
            self.incomplete = True
            self.reason = self.reason or "bad_time"
            self.models.clear()
            self.headers.clear()
            self.requests.clear()
            self.turn_key = None
            return
        eid = event["id"] if "id" in event.keys() and generation == self.lease else None
        if codex:
            self._codex(day, obj, info, eid)
            return
        if self.adapter == "gemini":
            self._gemini(day, obj, generation, eid)
            return
        if kind == "system":
            self.initial.update(run_models.models_in(self.adapter, obj)[0])
        elif (kind == "assistant" and isinstance(obj.get("message"), dict)
              and obj["message"].get("role", "assistant") == "assistant"):
            names = run_models.models_in(self.adapter, obj)[0]
            self.models.update(names)
            message = obj["message"]
            key, usage = message.get("id"), message.get("usage")
            self._open_message(day if dated else self.day, key, names, usage, eid)
            if names and isinstance(key, str) and 0 < len(key) <= 128 and isinstance(usage, dict):
                counts = _claude_counts(usage)
                unresolved = 0
                if (not counts and "cache_creation" not in usage
                        and all(_count(usage.get(k)) for k in _TOTAL_FIELDS)):
                    unresolved = usage[_TOTAL_FIELDS[3]]
                    counts = (*[usage[k] for k in _TOTAL_FIELDS[:3]], 0, 0)
                prior = self.messages.get(key)
                value = (names[0], counts)
                if (not counts or not dated
                        or prior and (prior != value or self.message_writes.get(key, 0) != unresolved)):
                    self.messages.pop(key, None)
                    self.closed_messages.add(key)
                    self.message_conflict = True
                elif key not in self.closed_messages:
                    self.messages[key] = value
                    self.message_days.setdefault(key, day)
                    self.message_events.setdefault(key, eid)
                    if unresolved:
                        self.message_writes[key] = unresolved
            elif usage:
                self.message_conflict = True
        if not final:
            return
        if self.messages and not obj.get("usage"):
            # A terminal error envelope without counters consumes no calls.
            return
        models, self.models = self.models, set()
        original_messages, self.messages = self.messages, {}
        conflict, self.message_conflict = self.message_conflict, False
        self.closed_messages.update(original_messages)
        messages = {k: v for k, v in original_messages.items() if k not in self.message_writes}
        observed = self.initial or self.history
        if not models and (not obj.get("modelUsage") or
                           len(observed) == 1 and isinstance(obj.get("modelUsage"), dict)
                           and len(obj["modelUsage"]) == 1):
            models = observed
        self.initial = set()
        if self._replay(obj.get("uuid")):
            return
        rows, pending_write = _claude_turn(obj, models, messages)
        if pending_write:
            self.incomplete = True
            self.reason = self.reason or "no_usage"
        if rows and generation is None and not self.snapshot and set(rows) != self.history:
            rows = None
        if not rows:
            self.incomplete = True
            missing_name = obj.get("usage") and not models and not obj.get("modelUsage")
            self.reason = self.reason or ("no_model" if missing_name else "no_usage")
            return
        for name, values in rows.items():
            # A CLI result may sum several prompts. Only distinct assistant
            # receipts reproducing all five counters prove individual tiers.
            keys = [k for k, (m, _) in original_messages.items() if m == name or
                    re.sub(r"\[1[mM]\]$", "", m) == name]
            calls = [messages[k][1] for k in keys if k in messages]
            if not any(values) and (self.entries or pending_write):
                continue
            if calls and tuple(map(sum, zip(*calls))) == values:
                for key in keys:
                    if key in messages:
                        counts = messages[key][1]
                        self._observed(dict(day=self.message_days[key], model=name, tokens=counts,
                                            context_tokens=sum(counts) - counts[1]), self.message_events[key])
            else:
                entry = dict(day=day, model=name, tokens=values)
                if pending_write:
                    entry["unresolved_writes"] = obj["usage"]["cache_creation_input_tokens"]
                # The quote day and event ID must come from the same observation.
                # Only a matching individual message can time the whole receipt.
                source = eid if not keys and not conflict else None
                if len(keys) == 1 and not conflict:
                    key, = keys
                    counts = original_messages[key][1]
                    before = sum(counts[3:]) + self.message_writes.get(key, 0)
                    after = sum(values[3:]) + entry.get("unresolved_writes", 0)
                    if counts[:3] == values[:3] and before == after:
                        entry["day"] = self.message_days[key]
                        source = self.message_events[key]
                self._observed(entry, source)

    def _open_message(self, day, key, names, usage, eid):
        # A message without an ID cannot be told from a repeat. Its session record supplies it later.
        if (not isinstance(key, str) or not 0 < len(key) <= 128 or not isinstance(usage, dict)
                or key in self.closed_calls):
            return
        values = [usage.get(k, 0) for k in _TOTAL_FIELDS]
        if not all(map(_count, values)) or not any(values):
            return
        call = self.open_calls.setdefault(key, [names[0] if names else None, day, eid, values])
        call[3] = list(map(max, call[3], values))

    def include_open(self, original):
        """Count an interrupted turn that no closing report, session or strict receipt covers."""
        if (self.adapter not in ("codex", "claude_code") or getattr(self, "session", False)
                or getattr(self, "retained", False) or getattr(self, "result_only", False) or self.message_tail):
            return original
        codex = self.adapter == "codex"
        if codex:
            self._finish_requests()
        calls, self.open_calls = self.open_calls, {}
        if not calls:
            return original
        from server.usage_backfill import _sums, message_totals
        totals = [sum(c[3][i] for c in calls.values()) for i in range(4)]
        if codex:
            totals = totals[:4] + [totals[0] + totals[1]]
            if original[3] is None and not totals[3]:
                totals[3] = None
        else:
            totals.append(sum(totals))
        total = [a if b is None else b if a is None else a + b for a, b in zip(original, totals)]
        if max(v or 0 for v in total) >= 2**60:
            return original
        if not codex and all(c[0] for c in calls.values()) and (
                message_totals(self.entries) == [v or 0 for v in original]):
            for key, (name, day, eid, values) in calls.items():
                entry = dict(day=day, model=name, tokens=[*values[:3], 0, 0])
                if values[3]:
                    entry["unresolved_writes"] = values[3]
                self._observed(entry, eid)
        matched = _sums(self.entries, True) if codex else message_totals(self.entries)
        self.open_mixed = codex or self.open_mixed or matched != [v or 0 for v in total]
        self.incomplete, self.reason, self.message_tail = True, self.reason or "no_usage", True
        if codex and getattr(self, "thread_endpoint", None):
            # The thread counter of the next lease already contains these calls.
            self.thread_endpoint = [a + (b or 0) for a, b in zip(self.thread_endpoint, totals)]
        return total

    def include_messages(self, original):
        """Count only the open Claude turn, once per unambiguous provider ID.

        A closed result consumes its messages. A retained final or the lease
        session already includes the tail. Neither can be added to it.
        """
        if (self.adapter != "claude_code" or not self.messages or getattr(self, "session", False)
                or self.incomplete or getattr(self, "retained", False)
                or self.open_calls.keys() != self.messages.keys()):
            return original
        from server.usage_backfill import message_totals
        if self.entries:
            if message_totals(self.entries) != original:
                return original
        elif any(v is not None for v in original):
            return original
        tail = []
        for key, (name, values) in self.messages.items():
            writes = self.message_writes.get(key, 0)
            if not any(values) and not writes:
                continue
            entry = dict(day=self.message_days[key], model=name, tokens=list(values))
            context = sum(values) - values[1] + writes
            if writes:
                entry.update(receipt_context=context, unresolved_writes=writes)
            else:
                entry["context_tokens"] = context
            tail.append((entry, self.message_events[key]))
        total = message_totals(self.entries + [e for e, _ in tail])
        if not tail or max(total) >= 2**60:
            return original
        for entry, event in tail:
            self._observed(entry, event)
        self.incomplete, self.reason, self.message_tail = True, "no_usage", True
        return total

    def retained_result(self, result):
        """A legacy task result can replace missing stdout only with matching lease evidence."""
        if (self.adapter != "claude_code" or not self.lease or not self.snapshot or not self.history
                or self.incomplete or self.entries or result.get("type") != "result"
                or any(k in result for k in ("role", "tool_call_id", "tool_result", "tool_output", "tool"))):
            return
        rows, pending_write = _claude_turn(result, self.history, {})
        if rows and set(rows) == self.history:
            self.retained = True
            if pending_write:
                self.incomplete, self.reason = True, "no_usage"
            for name, values in rows.items():
                if pending_write and not any(values):
                    continue
                entry = dict(day=self.day, model=name, tokens=values)
                if pending_write:
                    entry["unresolved_writes"] = result["usage"]["cache_creation_input_tokens"]
                self.entries.append(entry)

    def _replay(self, key):
        if isinstance(key, str) and 0 < len(key) <= 128:
            if key in self.seen:
                return True
            self.seen.add(key)
        return False

    def _gemini(self, day, obj, generation, eid):
        """Model only from the lease's verified gemini.init; usage only from the four
        reported counters. Total tokens, request fields and defaults are never evidence."""
        kind = obj.get("type")
        if kind == "gemini.init":
            self.models.update(run_models.models_in("gemini", obj)[0])
            return
        if kind != "turn.completed":
            return
        key = obj.get("turn_id")
        if key is not None and (not isinstance(key, str) or not 0 < len(key) <= 128):
            self.incomplete = True
            self.reason = self.reason or "no_usage"
            return
        replay_key = ("gemini", key)
        if replay_key in self.seen:
            return
        self.seen.add(replay_key)
        counts = _gemini_counts(obj.get("usage"))
        if counts is None:
            u = obj.get("usage")
            if (day == self.day and len(self.models) == 1 and isinstance(u, dict)
                    and _count(u.get("input_tokens")) and _count(u.get("output_tokens"))
                    and "thinking_tokens" not in u and _count(u.get("cached_input_tokens", 0))
                    and u.get("cached_input_tokens", 0) <= u["input_tokens"]):
                self.unsplit.append((next(iter(self.models)), u["input_tokens"] + u["output_tokens"]))
            self.incomplete = True
            self.reason = self.reason or "no_usage"
            return
        models = self.models or (self.history if generation is None else ())
        if len(models) != 1:
            self.incomplete = True
            self.reason = self.reason or "no_model"
            return
        raw, out, read, think = counts
        # input_tokens already includes the cached subset. Thinking is separate from
        # output and priced at the output rate; the turn total bounds every request.
        self._observed(dict(day=day, model=next(iter(models)),
                            tokens=[raw - read, out, read, 0, 0, 0, 0, think], input_bound=raw), eid)

    def _codex(self, day, obj, info, eid=None):
        kind = obj.get("type")
        if kind not in ("turn.started", "response.completed", "turn.completed"):
            return
        turn_key = codex_reporting._key(obj, "turn_id")
        if kind == "turn.started" or (turn_key and self.turn_key and turn_key != self.turn_key):
            # An explicit change of turn also closes a stream missing its boundary.
            self._finish_requests()
            self.models.clear()
        self.turn_key = turn_key or self.turn_key
        if kind == "turn.started":
            return

        reported = info and info[0] == "reported"
        model = info[2].get("model") if reported else None
        if model or kind == "response.completed" or "model" in obj:
            self.models.add(model)
        response = obj.get("response")
        if isinstance(response, dict):
            # Use the same opaque identity for raw and projected completions.
            # An anonymous receipt can stand alone but cannot join another fragment.
            key = codex_reporting._key(response, "id")
            if "id" in response:
                raw = response["id"]
                if (not isinstance(raw, str) or not raw.strip() or len(raw) > 256
                        or response.get("usage_key", key) != key):
                    key = None
            has_usage = "usage" in response
            valid = (reported and _request_count(response) in (None, 1)
                     and (kind != "response.completed" or _request_count(obj) in (None, 1)))
            usage = response.get("usage")
            counts = codex_reporting.counters(usage) if valid and has_usage else None
            if counts and "total_tokens" in usage:
                total = usage["total_tokens"]
                if not _count(total) or total != counts[0] + counts[1]:
                    counts = None

            if not key and kind == "turn.completed" and model and counts and self.requests:
                # Legacy envelopes echo the last complete receipt without its ID.
                last = next(reversed(self.requests))
                if self.headers.get(last) == model and self.requests[last][1] == counts:
                    key = last
            key = key or object()
            # Absence is fillable. Rejected fields and disagreements stay rejected
            # for this response, even if a later echo repeats one of the values.
            if not valid or (not model and ("model" in response or not has_usage)):
                self.headers[key] = None
            elif model and self.headers.setdefault(key, model) != model:
                self.headers[key] = None
            if has_usage:
                if counts and key not in self.requests and key not in self.response_keys and (
                        self.turn_open or turn_key and turn_key not in self.seen):
                    self.open_calls[key] = [model, day, eid, [*counts[:3], sum(n or 0 for n in counts[3:])]]
                first_day, previous, first_event = self.requests.setdefault(key, (day, counts, eid))
                if previous != counts:
                    self.requests[key] = (first_day, None, first_event)

        if kind != "turn.completed":
            return
        models, self.models = self.models, set()
        turn_key, self.turn_key = self.turn_key, None
        if self._replay(turn_key):
            self.requests.clear()
            self.headers.clear()
            return
        self.request_counts.append(_request_count(obj))
        if self.requests:
            self._finish_requests(obj)
            return

        headers, self.headers = self.headers, {}
        n = _request_count(obj)
        if n is not None and n < len(headers):
            self.incomplete = True
            return
        counts = codex_reporting.counters(obj.get("usage"))
        if counts and "total_tokens" in obj["usage"]:
            total = obj["usage"]["total_tokens"]
            if not _count(total) or total != counts[0] + counts[1]:
                self.incomplete = True
                self.reason = self.reason or "usage_mismatch"
                return
        # Legacy turn-only totals have no request split. A response header
        # cannot vouch for unobserved calls, or for another response's model.
        covered = not headers or (len(headers) == 1 and n is None) or (
            n == len(headers) and (n == 1 or all(isinstance(k, str) for k in headers)))
        if reported and counts and self.rollout:
            if not models and not headers:
                models = {self.rollout}     # the turn named no model: this lease's only rollout model
            elif models != {self.rollout} and None not in models:
                self.incomplete = True      # the response's own model disagrees: never priced
                self.reason = self.reason or "no_model"
                return
        u = obj.get("usage")
        if (reported and not counts and not headers and day == self.day and model and models == {model}
                and self.rollout in (None, model) and isinstance(u, dict)):
            if u.keys() == {"total_tokens"} and _count(u["total_tokens"]):
                self.unsplit.append((model, u["total_tokens"]))
            elif (u.keys() <= {"input_tokens", "output_tokens", "total_tokens", "request_count"}
                  and _count(u.get("input_tokens")) and _count(u.get("output_tokens"))):
                total = u["input_tokens"] + u["output_tokens"]
                if u.get("total_tokens", total) == total:
                    self.unsplit.append((model, total))
        if (not reported or not counts or not covered or len(models) != 1
                or None in models or None in headers.values()):
            self.incomplete = True
            self.reason = self.reason or ("no_model" if counts else "no_usage")
            return
        model = next(iter(models))
        if any(k in self.response_keys for k in headers):
            if len(headers) != 1 or self.response_keys[next(iter(headers))] != (model, counts):
                self.incomplete = True
            return
        for key in headers:
            if isinstance(key, str):
                self.response_keys[key] = (model, counts if len(headers) == 1 else None)
        # A CLI turn can represent many API calls even if it names one model.
        entry = _codex_entry(day, model, counts, single=n == 1)
        if n and n > 1:
            entry["request_count"] = n
        # A turn explicitly summing several unobserved requests cannot
        # establish one common instant for all of them.
        self._observed(entry, eid if n in (None, 1) and len(headers) <= 1 else None)

    def _finish_requests(self, turn=None):
        """Use the individual responses OR the turn, never both. Reconcile supplied totals."""
        requests, self.requests = self.requests, {}
        headers, self.headers = self.headers, {}
        self.turn_key = None
        gaps = len(headers.keys() - requests.keys())
        observed = len(requests) + gaps
        n = _request_count(turn) if turn is not None else None
        if n is not None and n < observed:
            self.incomplete = True
            return
        if gaps:
            self.incomplete = True
            self.reason = self.reason or "no_usage"
        if not requests:
            return
        if self.rollout:
            # A receipt without any model field takes the lease's single rollout model. A receipt whose
            # own model differs is rejected (None), never repriced at either model.
            headers = {**{key: self.rollout for key in requests if key not in headers},
                       **{key: (name if name in (None, self.rollout) else None) for key, name in headers.items()}}
        counted = [(day, headers.get(key), counts) for key, (day, counts, _) in requests.items() if counts]
        if len(counted) != len(requests) or any(not r[1] for r in counted):
            self.incomplete = True
            self.reason = self.reason or ("no_usage" if len(counted) != len(requests) else "no_model")
        if n is not None and n > observed:
            self.incomplete = True
            # More calls than receipts require room in the rollup for the missing usage.
            if counted and "usage" in turn and _rollup_matches(turn["usage"], counted, 0):
                return
            gaps += n - observed
            self.reason = self.reason or "no_usage"
        if turn is not None and counted and "usage" in turn and not _rollup_matches(
                turn["usage"], counted, gaps + len(requests) - len(counted)):
            self.incomplete = True
            return
        # Replays participate in reconciliation, but never add a second charge.
        for key, (day, counts, eid) in requests.items():
            name = headers.get(key)
            if isinstance(key, str):
                if key in self.response_keys:
                    if self.response_keys[key] != (name, counts):
                        self.incomplete = True
                    continue
                self.response_keys[key] = (name, counts)
            if name and counts:
                self._observed(_codex_entry(day, name, counts, single=True), eid)

    def refines(self, old):
        """Recovered request boundaries must reproduce every model/day/cache subtotal."""
        self._finish_requests()
        if self.incomplete or not self.entries or not any(
                "context_tokens" in e or "request_count" in e for e in self.entries):
            return False

        def totals(entries):
            sums = Counter()
            for entry in entries:
                for field, value in zip(FIELDS, entry["tokens"]):
                    sums[entry["day"], entry["model"], field] += value
            return sums

        return totals(self.entries) == totals(old["entries"])

    def save(self, conn, task_id, part, original, *, previous=None, prepare=None, live=False):
        if self.adapter not in BUCKETS:
            return
        self._finish_requests()
        evidence = dict(adapter=self.adapter, entries=self.entries, incomplete=self.incomplete or not self.entries)
        if self.adapter == "codex" and self.reason == "no_context" and hasattr(self, "replay_history"):
            evidence["source"] = "thread_delta"
        elif getattr(self, "session", False):
            evidence["source"] = "session"
        elif getattr(self, "result_only", False):
            evidence["source"] = "result"
            if getattr(self, "result_model", None):
                evidence["result_model"] = self.result_model
        elif self.message_tail:
            evidence["source"] = "messages"
            if self.open_mixed:
                evidence["open"] = True
        elif self.request_counts and all(n and n > 0 for n in self.request_counts):
            evidence["request_count"] = sum(self.request_counts)
        if self.interrupted_tokens is not None and not getattr(self, "session", False):
            # A complete earlier turn is not proof the worker delivered its
            # last one. Keep its quotes, but ask for a lease-local comparison.
            evidence.update(interrupted_tokens=self.interrupted_tokens, incomplete=True)
            self.reason = self.reason or "no_usage"
        if evidence["incomplete"]:
            # Every incomplete path without its own reason is a counter contradiction (see REASONS).
            evidence["reason"] = self.reason or ("usage_mismatch" if self.incomplete else
                                                 "no_model" if all(map(_count, original[:2])) else "no_usage")
        if (not self.entries and evidence.get("reason") == "no_usage" and self.unsplit
                and len({m for m, _ in self.unsplit}) == 1 and _count(original[4]) and original[4]
                and (original[1] or 0) + (original[2] or 0) <= original[4]
                and sum(n for _, n in self.unsplit) == original[4]):
            evidence["unsplit"] = dict(model=self.unsplit[0][0], day=self.day, counters=list(original))
        key = (_evidence_key(task_id, part, self.day, original, evidence)
               if self.entries or "unsplit" in evidence or "interrupted_tokens" in evidence else None)
        return save_evidence(conn, task_id, part, evidence, key=key, previous=previous, prepare=prepare,
                             meter=self if live else None)


def _quote(conn, day, adapter, model, *, context_tokens=None, input_bound=None, required=()):
    if official_prices is None:
        return
    try:
        # Only indexed, local reads. A sum may prove the short tier only.
        if hasattr(official_prices, "quote_for_usage"):
            quote = official_prices.quote_for_usage(conn, day, adapter, model, context_tokens=context_tokens,
                                                    input_bound=input_bound, required=required)
        elif context_tokens is not None:
            quote = official_prices.price_for(conn, day, adapter, model, context_tokens=context_tokens)
        elif input_bound is not None and hasattr(official_prices, "price_for_turn"):
            quote = official_prices.price_for_turn(conn, day, adapter, model, input_bound)
        else:
            quote = official_prices.price_for(conn, day, adapter, model)
        return _validated_quote(quote, day, adapter)
    except Exception:
        # A feed outage or malformed quote must not roll back a task's finish.
        return


def _validated_quote(quote, day, adapter):
    try:
        if not isinstance(quote, dict):
            return
        stamp, source = quote["as_of"], quote["source"]
        if date.fromisoformat(stamp).isoformat() != stamp:
            return
        note = {}
        if quote.get("fallback") is True:
            effective = quote["effective_day"]
            if (date.fromisoformat(effective).isoformat() != effective or stamp == day == effective
                    or max(stamp, day) > effective or effective > official_prices._today()):
                return
            note = dict(fallback=True, effective_day=effective)
        elif stamp > day:
            return  # unmarked future quotes are not historical evidence
        url = urlsplit(source)
        if adapter == "codex":
            domains = ("openai.com",)
        elif adapter == "gemini":
            domains = ("google.dev",)
        else:
            domains = ("anthropic.com", "claude.com")
        if url.scheme != "https" or url.username is not None or not any(
                url.hostname == domain or (url.hostname or "").endswith("." + domain)
                for domain in domains):
            return
        rates = {k: quote[k] for k in FIELDS if quote.get(k) is not None}
        if any(not isinstance(v, str) or not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,24})?", v)
               for v in rates.values()):
            return
        return dict(as_of=stamp, source=source, **rates, **note)
    except (ValueError, TypeError, KeyError, AttributeError):
        return


COUNTERS = ("input_tokens", "output_tokens", "cache_read", "cache_write", "tokens")


def _evidence_key(task_id, part, day, original, evidence):
    """Bind the immutable projection to the actual lease ledger at ingestion.

    Replays, partial turns and response-only usage can legitimately have
    different legacy totals. Preserve both sides, excluding mutable quotes.
    """
    # Old five-counter rows keep their original seven-slot hash; Gemini adds thinking.
    facts = [(e["model"], e["day"], e.get("context_tokens"),
              list(e["tokens"]) + [0] * max(0, 7 - len(e["tokens"]))) for e in evidence["entries"]]
    if any("unresolved_writes" in e or "receipt_context" in e for e in evidence["entries"]):
        facts.append([(e.get("unresolved_writes"), e.get("receipt_context")) for e in evidence["entries"]])
    if "unsplit" in evidence:
        facts.append(evidence["unsplit"])
    if "interrupted_tokens" in evidence:
        facts.append({"interrupted_tokens": evidence["interrupted_tokens"]})
    if "request_count" in evidence or any("request_count" in e for e in evidence["entries"]):
        facts.append([evidence.get("request_count"), [e.get("request_count") for e in evidence["entries"]]])
    data = [task_id, part, day, evidence["adapter"], original, evidence["incomplete"], facts]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def _valid_entries(evidence, day, adapter):
    """Validate normalized historical data before using it, even when events were pruned."""
    entries = evidence.get("entries")
    if (adapter not in BUCKETS or evidence.get("adapter") != adapter or not isinstance(entries, list)
            or not entries or type(evidence.get("incomplete")) is not bool):
        return False
    for entry in entries:
        if (not isinstance(entry, dict) or not isinstance(entry.get("model"), str)
                or not run_models.MODEL_RE.fullmatch(entry["model"])):
            return False
        stamp, tokens = entry.get("day"), entry.get("tokens")
        if not isinstance(stamp, str) or not isinstance(day, str) or stamp > day:
            return False
        try:
            if date.fromisoformat(stamp).isoformat() != stamp:
                return False
        except ValueError:
            return False
        if not isinstance(tokens, list) or not all(map(_count, tokens)):
            return False
        if adapter == "gemini":
            if len(tokens) not in (7, 8) or any(tokens[3:7]):
                return False
        elif len(tokens) not in (5, 7):
            return False
        if any(not _count(entry[k]) for k in ("unresolved_writes", "receipt_context") if k in entry):
            return False
        if "request_count" in entry and (not _count(entry["request_count"]) or not entry["request_count"]):
            return False
        if "quote" in entry:
            quote = _validated_quote(entry["quote"], stamp, adapter)
            if not quote:
                return False
            entry["quote"] = quote
        if adapter == "codex":
            if any(tokens[3:5]) or ("context_tokens" in entry and "input_bound" in entry):
                return False
            # A legacy normalized sum can only prove the short tier.
            inputs = sum(tokens) - tokens[1]
            key = "context_tokens" if "context_tokens" in entry else "input_bound"
            if not _count(entry.setdefault(key, inputs)) or entry[key] != inputs:
                return False
        elif adapter == "gemini":
            if "context_tokens" in entry and "input_bound" in entry:
                return False
            # Inclusive input (ordinary + cached); thinking is output-side, not prompt.
            inputs = sum(tokens[:7]) - tokens[1]
            key = "context_tokens" if "context_tokens" in entry else "input_bound"
            if not _count(entry.setdefault(key, inputs)) or entry[key] != inputs:
                return False
        elif any(tokens[5:]) or "input_bound" in entry:
            return False
        elif "context_tokens" in entry and (not _count(entry["context_tokens"])
                                            or entry["context_tokens"] != sum(tokens) - tokens[1]):
            return False
    return True


def _final_report(task, row):
    if (not task or not row["orders"] or task["adapter"] != row["adapter"] or not task["leased_at"]
            or task["leased_at"][:10] != row["day"] or task["finished_at"][:10] != row["day"]):
        return
    records = [r for r in run_models.load({"run_models": task["run_models"]}) or []
               if r.get("adapter") == row["adapter"] and r.get("worker_id") == task["worker_id"]
               and r.get("lease") == task["leased_at"]]
    if len(records) == 1:
        return records[0]


def _legacy_model(task, row, model):
    """With no saved binding, only accept an unambiguous model on this final lease."""
    record = _final_report(task, row)
    if not record:
        return False
    if row["adapter"] == "claude_code":
        return claude_history(task, task["worker_id"], None, last=True) == {model}
    if row["adapter"] == "gemini":
        return gemini_history(task, task["worker_id"], None, last=True) == {model}
    facts = confirmations({"run_models": json.dumps([record])})
    names = {f[3] for f in facts if f[1] > 0 and f[2] in
             ("turn.completed", "turn.completed.response", "response.completed.response")}
    rollout = _record_rollout(record)
    if names:
        return names == {model} and len({f[1] for f in facts}) == 1 and rollout in (None, model)
    return rollout == model


def _record_rollout(record, lease=None):
    """The single rollout.turn_context model one final-lease record holds, bound to one executor lease."""
    leases = set()
    for source in (record.get("rollout"), record.get("exec_report")):
        if isinstance(source, dict) and type(source.get("executor_lease")) is int:
            leases.add(source["executor_lease"])
    if len(leases) != 1 or (lease is not None and leases != {lease}):
        return None
    return rollout_model({"run_models": json.dumps([record])}, record.get("worker_id"), next(iter(leases)))


def retained_ledger(task, row, meter, completion=None):
    """A pruned final lease can still have split counters and a provider confirmation.

    No inference from the machine, account, CLI launch, model selection or total.
    A lease sum only bounds each GPT request. A positive write needs a separate
    duration breakdown and cannot be recovered from task_tokens alone.
    """
    adapter, day = row["adapter"], row["day"]
    if adapter not in ("codex", "claude_code"):
        return "no_usage"  # Gemini keeps no request-level ledger; thinking/model need events
    raw, out, read, write, total = (row[k] for k in COUNTERS)
    total_only = (raw is None and out is None and _count(total)
                  and (read is None or (_count(read) and read <= total)))
    if not total_only and not all(map(_count, (raw, out, read, total))):
        return "no_usage"
    if adapter == "claude_code" and not total_only and not _count(write):
        return "no_usage"
    if write is not None and not _count(write):
        return "no_usage"
    inclusive = adapter == "codex"
    if total_only:
        if (read or 0) + (write or 0) > total:
            return "usage_mismatch"
    elif ((inclusive and read + (write or 0) > raw)
            or raw + out + (0 if inclusive else read + write) != total):
        return "usage_mismatch"
    if not task or not row["orders"] or not task["leased_at"] or task["adapter"] != adapter:
        return "no_model"
    if (task["leased_at"][:10] != day or task["finished_at"][:10] != day
            or date.fromisoformat(day).isoformat() != day):
        return "bad_time"
    record = _final_report(task, row)
    if not record:
        return "no_model"
    rollout = _record_rollout(record, meter.lease) if inclusive else None
    if inclusive and not record.get("reported") and rollout:
        model = rollout   # pruned events, but the lease's own rollout named exactly one model
    elif inclusive:
        facts = record.get("reported")
        if (not isinstance(facts, list) or not facts or len(facts) >= run_models.MAX_MODELS
                or not all(isinstance(f, dict) and isinstance(f.get("model"), str)
                           and f.get("source") in ("turn.completed", "turn.completed.response",
                                                   "response.completed.response")
                           and type(f.get("executor_lease")) is int and f["executor_lease"] > 0
                           and (not meter.lease or f["executor_lease"] == meter.lease)
                           and ("at" not in f or str(f["at"])[:10] == day) for f in facts)
                or not any(f["source"].startswith("turn.completed") for f in facts)):
            return "no_model"
        model = facts[0]["model"]
        if rollout and rollout != model:
            return "no_model"   # the completion and the rollout disagree: never priced
    else:
        names = claude_history(task, task["worker_id"], meter.lease, last=True)
        if len(names) != 1:
            return "no_model"
        model = next(iter(names))
    if (not isinstance(model, str) or not run_models.MODEL_RE.fullmatch(model)
            or "/" in model or not _legacy_model(task, row, model)):
        return "no_model"
    if completion is not None:
        # Only a typed, independently confirmed final can prove request
        # count or cache durations. A generic result.model is not proof.
        info = codex_reporting.metadata(completion)
        if (not inclusive or not info or info[:2] != ("reported", "turn.completed")
                or (info[2].get("model") or rollout) != model):
            return "no_model"
        if total_only:
            if completion.get("usage") == {"total_tokens": total}:
                meter.unsplit.append((model, total))
            return "no_usage"
        counts = codex_reporting.counters(completion.get("usage"))
        n = _request_count(completion)
        if not counts or n == -1:
            return "no_usage"
        if (counts[:3] != (raw, out, read) or (write is not None and sum(v or 0 for v in counts[3:]) != write)
                or completion["usage"].get("total_tokens", total) != total):
            return "usage_mismatch"
        entry = _codex_entry(day, model, counts, single=n == 1)
        if n and n > 1:
            entry["request_count"] = n
        meter.entries.append(entry)
    elif total_only or write:
        meter.unsplit.append((model, total))
        return "no_usage"
    elif inclusive:
        meter.entries.append(_codex_entry(day, model, (raw, out, read, 0, 0), single=False))
    else:
        meter.entries.append(dict(day=day, model=model, tokens=[raw, out, read, 0, 0]))


def evidence_issue(row, evidence, task):
    """Return a public reason when a saved projection cannot be verified."""
    day, adapter = row["day"], row["adapter"]
    if "unsplit" in evidence:
        basis = evidence["unsplit"]
        original = [row[k] for k in COUNTERS]
        if (not isinstance(basis, dict) or basis.get("day") != day or basis.get("counters") != original
                or row["amount"] is not None or evidence.get("entries") != [] or evidence.get("adapter") != adapter
                or row["evidence_key"] != _evidence_key(row["task_id"], row["part"], day, original, evidence)):
            return "evidence_conflict"
        return
    if not _valid_entries(evidence, day, adapter):
        return "no_usage"
    original = [row[k] for k in COUNTERS]
    if row["evidence_key"] != _evidence_key(row["task_id"], row["part"], day, original, evidence):
        if adapter == "claude_code" and any("context_tokens" in e for e in evidence["entries"]):
            return "evidence_conflict"  # no legacy Claude projection had verified per-request context
        # The old format has no independent request binding. Reconstruct the
        # five task_tokens columns, without adding Codex's cached subsets twice.
        totals = [0] * len(FIELDS)
        models = set()
        for entry in evidence["entries"]:
            if entry["day"] != day:
                return "bad_time"
            models.add(entry["model"])
            for i, n in enumerate(entry["tokens"]):
                totals[i] += n
        raw, out, read, five, hour, half, long, think = totals
        write = five + hour
        if adapter == "codex":
            write = half + long
            raw += read + write
            total = sum(totals)
        elif adapter == "gemini":
            write = None  # Gemini task_tokens keep cache_write unknown; thinking is not in tokens
            raw += read
            total = raw + out
        else:
            total = sum(totals)
        expected = [raw, out, read, write, total]
        for i, (known, value) in enumerate(zip(original, expected)):
            if known is None and adapter == "codex" and i == 3 and not write:
                continue  # old Codex turns omit a zero write field
            if known is None and adapter == "gemini" and i == 3:
                continue
            if not _count(known) or known != value:
                return "no_usage"
        if row["evidence_key"] is not None:
            return "evidence_conflict"  # conflicting binding, even if aggregate counts still match
        if len(models) != 1 or not _legacy_model(task, row, next(iter(models))):
            return "no_model"
    if row["amount"] is None:
        # No previously costed entry to freeze. Load an actual dated quote.
        for entry in evidence["entries"]:
            entry.pop("quote", None)
    else:
        # A damaged snapshot must never replace a previously confirmed amount.
        with localcontext() as ctx:
            ctx.prec = 72
            prior = [e for e in evidence["entries"] if "quote" in e]
            if not prior or sum(_cost(e["quote"], e["tokens"]) for e in prior) != Decimal(row["amount"]):
                return "evidence_conflict"


def _cost(quote, tokens):
    return sum(Decimal(quote[k]) * n for k, n in zip(FIELDS, tokens) if n) / Decimal(10**6)


def _estimate(conn, day, adapter, model, context, required, average=None):
    """Keep the selected model, rates and threshold together. Never publish an imputed rate."""
    if not hasattr(official_prices, "related_models"):
        return
    for candidate in chain((model,), official_prices.related_models(conn, adapter, model)):
        quote = _quote(conn, day, adapter, candidate, **context)
        standard = quote is None
        if standard:
            # The mean is a pricing assumption, never a request receipt.
            quote = _quote(conn, day, adapter, candidate, context_tokens=average or 1)
        if not quote:
            continue
        missing = [k for k in required if k not in quote]
        if all(k.startswith("cache_write_") for k in missing):
            return quote, candidate, standard, missing


def _unsplit_weights(basis):
    """Cost unknown categories at the ordinary input rate, retaining actual reported subsets.
    Temporary price weights only. Do not write back as request evidence or task counters."""
    _, out, read, _, total = basis["counters"]
    return [total - (out or 0) - (read or 0), out or 0, read or 0]


def _borrowed_since(previous, estimates):
    """Start at the first actual substitution, not the order date or the quote date."""
    prior = {}
    if previous is not None and previous["estimated_amount"] is not None:
        try:
            meta = json.loads(previous["price_info"])
            if isinstance(meta, dict) and isinstance(meta.get("borrowed_since"), dict):
                prior = meta["borrowed_since"]
        except (ValueError, TypeError, RecursionError):
            pass
    current = time()
    return {item["model"]: prior.get(item["model"], current) for item in estimates}


def model_equivalent(conn, day, adapter, model, input_tokens, output_tokens):
    """Approximate public API value for direct answers, using the resolved model and local price feed."""
    quote = _quote(conn, day, adapter, model, context_tokens=input_tokens, required=("input", "output"))
    if quote and "input" in quote and "output" in quote:
        return float(_cost(quote, (input_tokens, output_tokens)))
    return None


def mean_context(raw, count):
    # Integer thresholds are inclusive. Ceil preserves a mean just above the boundary.
    if _count(raw) and _count(count) and count:
        return (raw + count - 1) // count


def needs_requests(evidence):
    entries = evidence.get("entries")
    return int(isinstance(entries, list) and any(
        isinstance(e, dict) and "context_tokens" not in e for e in entries))


def _compact(evidence):
    """Group identical frozen rates once at write time. Request facts stay in usage_usd."""
    grouped = {}
    for entry in evidence["entries"]:
        header = {k: v for k, v in entry.items() if k not in ("context_tokens", "input_bound", "tokens", "request_count")}
        header["per_request"] = "context_tokens" in entry
        key = json.dumps(header, sort_keys=True)
        if key not in grouped:
            grouped[key] = dict(header, tokens=list(entry["tokens"]))
        else:
            totals = grouped[key]["tokens"]
            for i, value in enumerate(entry["tokens"]):
                if i == len(totals):
                    totals.append(0)
                totals[i] += value
    return json.dumps(dict(evidence, entries=list(grouped.values())), separators=(",", ":"))


@contextmanager
def _settlement_write(conn):
    # The journal, receipt and compact projections must become visible together.
    if hasattr(conn, "transaction"):
        with conn.transaction():
            yield
        return
    conn.execute("SAVEPOINT settlement_write")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO settlement_write")
        raise
    finally:
        conn.execute("RELEASE settlement_write")


def save_evidence(conn, task_id, part, evidence, *, refreshed=None, key=None, previous=None, posted_at=None,
                  prepare=None, meter=None):
    amount, pending = None, False
    fallback_amount = Decimal(0)
    estimate = None
    evidence.pop("estimated", None)
    adapter = evidence["adapter"]
    substitutions, alerts, requested = {}, set(), set()
    estimate_reason = None
    mean = None
    unsplit = evidence.get("unsplit")
    evidence.pop("input_estimate", None)
    missing = evidence["incomplete"]
    reason = evidence.get("reason") if missing and evidence.get("reason") in REASONS else None
    dates, sources, stale = set(), set(), False
    with localcontext() as ctx:
        ctx.prec = 72
        entries = evidence["entries"]
        if unsplit:
            entries = [dict(day=unsplit["day"], model=unsplit["model"], tokens=_unsplit_weights(unsplit),
                            input_bound=unsplit["counters"][-1])]
        for entry in entries:
            day = entry["day"]
            entry.pop("input_estimate", None)
            entry.pop("standard_estimate", None)
            entry.pop("mean_context", None)
            entry.pop("model_estimate", None)
            if not unsplit and "quote" not in entry and adapter == "gemini" and len(entry["tokens"]) != 8:
                # A legacy entry without a thinking counter can be read for
                # reconciliation but cannot establish a new zero-thinking charge.
                missing = True
                reason = reason or "no_usage"
                continue
            if "quote" not in entry and ("/" in entry["model"] or entry["model"].lower() in ("relay", "teamrelay")):
                missing = True
                reason = reason or "no_model"
                continue
            context = dict(context_tokens=entry.get("context_tokens"), input_bound=entry.get("input_bound"))
            if evidence["adapter"] == "claude_code" and "context_tokens" not in entry:
                if "receipt_context" in entry:
                    context["context_tokens"] = entry["receipt_context"]
                else:
                    context["input_bound"] = (sum(entry["tokens"]) - entry["tokens"][1]
                                              + entry.get("unresolved_writes", 0))
            required = tuple(k for k, n in zip(FIELDS, entry["tokens"]) if n)
            quote = entry.get("quote")
            if refreshed and quote and entry.get("price_estimated") and not (
                    entry.get("model_alias") or entry.get("cache_ttl_estimated")):
                # Gateway receipts used to freeze the substitute forever. Replace it only
                # with a complete official quote for the same observed request.
                current = _times(_quote(conn, day, adapter, entry["model"], required=required, **context),
                                  entry.get("price_rate"))
                if current and all(k in current for k in required):
                    quote = current
                    for field in ("price_model", "price_estimated", "price_reference"):
                        entry.pop(field, None)
            # Pending is lease-wide. A pending sibling must not reopen either
            # an exact-day quote or an already verified current estimate.
            provisional = quote is None or (
                previous is not None and previous["pending"] and quote["as_of"] < quote.get("effective_day", day)
                and evidence.get("source") not in ("messages", "receipts", "session")
                and "unresolved_writes" not in entry)
            if not unsplit and (not quote or (refreshed and provisional)):
                fresh = _quote(conn, day, evidence["adapter"], entry["model"], required=required, **context)
                if fresh and all(k in fresh for k in required):
                    quote = fresh
            if not quote or any(k not in quote for k in required):
                missing = True
                why = "no_rate"
                if hasattr(official_prices, "missing_reason"):
                    why = official_prices.missing_reason(conn, day, evidence["adapter"], entry["model"], **context)
                model = entry["model"]
                if (why in ("no_rate", "no_context") and model not in requested
                        and hasattr(official_prices, "request_recheck")):
                    official_prices.request_recheck(conn, adapter, model)
                    requested.add(model)
                average = mean_context(context["input_bound"], entry.get("request_count"))
                if unsplit:
                    average = mean_context(unsplit["counters"][0], evidence.get("request_count"))
                fallback = _estimate(conn, day, adapter, model, context, required, average)
                if fallback:
                    rates, priced_as, standard, at_input = fallback
                    if standard and average:
                        mean = entry["mean_context"] = average
                    if unsplit:
                        reason = None
                        evidence["input_estimate"] = dict(rates, reason="unsplit_tokens")
                    elif at_input:
                        entry["input_estimate"] = dict(rates, at_input=at_input, reason="missing_write_rate")
                    if priced_as != model:
                        meta = dict(model=model, priced_as=priced_as, reason="missing_official_price",
                                    as_of=rates["as_of"], source=rates["source"], standard_tier=standard)
                        substitutions[model, priced_as, rates["as_of"], standard] = meta
                        entry["model_estimate"] = dict(rates, **meta)
                    elif standard:
                        entry["standard_estimate"] = rates
                    weights = {**rates, **dict.fromkeys(at_input, rates["input"])}
                    estimate = (estimate or Decimal(0)) + _cost(weights, entry["tokens"])
                    # Retain eligibility for session recovery and daily repricing.
                    if unsplit:
                        estimate_reason = "no_usage"
                    elif why == "pending":
                        pending = True
                        estimate_reason = "pending"
                    elif standard:
                        estimate_reason = "no_context"
                    else:
                        estimate_reason = estimate_reason or "no_rate"
                    continue
                if (why == "no_rate" and hasattr(official_prices, "related_models")
                        and not _quote(conn, day, adapter, model, context_tokens=1)):
                    alerts.add(model if official_prices._source(adapter, model) else "unknown")
                pending |= why == "pending" or not hasattr(official_prices, "missing_reason")
                reason = why if unsplit else reason or why
                continue
            if entry.get("price_estimated") and not (entry.get("cache_ttl_estimated") or entry.get("model_alias")):
                pending = True
            entry["quote"] = quote  # freeze the exact rates, date and URL across refreshes
            dates.add(quote["as_of"])
            effective = quote.get("effective_day", day)
            stale |= quote["as_of"] < effective
            if (provisional and quote["as_of"] < effective and entry["model"] not in requested
                    and hasattr(official_prices, "request_recheck")):
                official_prices.request_recheck(conn, adapter, entry["model"])
                requested.add(entry["model"])
            pending |= bool(provisional and refreshed in (None, effective) and quote["as_of"] < effective)
            sources.add(quote["source"])
            charge = _cost(quote, entry["tokens"])
            amount = (amount or Decimal(0)) + charge
            if quote.get("fallback") or entry.get("estimated") or entry.get("price_estimated"):
                fallback_amount += charge
    if estimate is not None:
        evidence["estimated"] = True
    accurate = [max(dates), sorted(sources), stale] if dates else None
    info = json.dumps(accurate) if dates else None
    if mean or substitutions or alerts or (reason and estimate is not None):
        # Keep the frozen amount's provenance separate from replaceable estimates.
        details = dict(accurate=accurate, unpriced=bool(reason), alerts=sorted(alerts))
        if mean:
            details["mean_context"] = mean
        if substitutions:
            estimates = list(substitutions.values())
            details.update(estimated=True, estimates=estimates, reason="missing_official_price",
                           borrowed_since=_borrowed_since(previous, estimates),
                           as_of=max(item["as_of"] for item in estimates))
            names = sorted({item["priced_as"] for item in estimates})
            details["priced_as"] = names[0] if len(names) == 1 else names
        info = json.dumps(details)
        if alerts and (previous is None or previous["price_info"] != info):
            _LOG.warning("Official price alert: no_series_price (%s)", ", ".join(sorted(alerts)))
    reason = reason or estimate_reason
    values = (json.dumps(evidence), str(amount) if amount is not None else None, missing, info, pending,
              reason or ("other" if missing else None), key, str(estimate) if estimate is not None else None)
    before = None
    if previous is not None and previous["present"] is not None:
        fields = ("evidence", "amount", "incomplete", "price_info", "pending", "reason", "evidence_key", "estimated_amount")
        before = tuple(previous[k] for k in fields)
        if previous["reviewed"] and values == before:
            return
    compact = None
    if len(evidence["entries"]) > 1 or fallback_amount:
        compact = (_compact(evidence), str(fallback_amount) if fallback_amount else None)
    from server import usage_lines, usage_finance
    # Recovery has its own read connection. Validate and partition receipts,
    # including the OLD balance for late postings, before acquiring a writer.
    plan = None
    if prepare is not None or hasattr(conn, "reader"):
        source = prepare if prepare is not None else usage_lines.read(conn, task_id, part, live=True)
        if source is None:
            return
        plan = usage_lines.prepare(source, values, previous, posted_at or refreshed, compact, conn)
        if prepare is not None:
            return values, compact, plan
    with _settlement_write(conn):
        if plan is not None and not conn.execute(
                "SELECT 1 FROM usage_ledger WHERE task_id=? AND part=? AND generation=?",
                (task_id, part, source["generation"])).fetchone():
            return
        if before is not None:
            changed = conn.execute("""UPDATE usage_usd SET evidence=?,amount=?,incomplete=?,price_info=?,pending=?,
                reason=?,evidence_key=?,estimated_amount=?,reviewed=1 WHERE task_id=? AND part=? AND evidence IS ? AND amount IS ?
                AND incomplete IS ? AND price_info IS ? AND pending IS ? AND reason IS ? AND evidence_key IS ?
                AND estimated_amount IS ?""",
                (*values, task_id, part, *before))
        else:
            changed = conn.execute("""INSERT INTO usage_usd
                (task_id,part,evidence,amount,incomplete,price_info,pending,reason,evidence_key,estimated_amount,reviewed)
                VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id,part) DO NOTHING""",
                (task_id, part, *values, int(previous is not None)))
        if not changed.rowcount:
            return
        if plan is not None:
            usage_lines.publish(conn, task_id, part, plan)
        else:
            from server import internal_settlement
            verified = json.loads(values[0])
            pieces = usage_finance.index(conn, task_id, part, values[0], verified)
            if not hasattr(conn, "transaction") and conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='usage_ledger'").fetchone():
                usage_lines.publish_live(conn, task_id, part)
            postings = {}
            if pieces and previous is not None:
                postings = usage_finance.record_posting(conn, task_id, part, previous, pieces, posted_at or refreshed)
            deltas = internal_settlement.task_delta(verified, pieces, previous)
            # Only the winning original receipt insert can establish usage.
            # A recovery plan published by usage_lines always looks it up.
            initial = meter is not None and previous is None and refreshed is None and posted_at is None
            if deltas or (initial and pieces is not None):
                day = conn.execute("SELECT day FROM task_tokens WHERE task_id=? AND part=?", (task_id,part)).fetchone()[0]
                internal_settlement.post_task(conn, task_id, part, day, adapter, deltas, postings,
                                              meter=meter if initial else None)
        if compact:
            conn.execute("INSERT OR REPLACE INTO usage_cost_summary VALUES(?,?,?,?)",
                         (task_id, part, *compact))


def money(amount):
    # One report adds up the same stored amounts several times, the next report nearly all of them again.
    return _money_text(amount) if type(amount) is str else None if amount is None else _money(amount)


def _money(amount):
    try:
        value = Decimal(amount)
        if value.is_finite() and value >= 0 and math.isfinite(float(value)):
            return value
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        pass


_money_text = lru_cache(maxsize=32768)(_money)


class _Aggregate:
    """One SQLite result per existing detail group, keeping SQL REAL out of money sums."""
    def __init__(self):
        self.amount = None
        self.reasons = Counter()
        self.info = set()

    def step(self, amount, incomplete, info, reason):
        if amount is not None:
            value = money(amount)
            if value is None:
                self.reasons["other"] += 1
                return
            self.amount = (self.amount or Decimal(0)) + value
        if incomplete or amount is None:
            self.reasons[reason if reason in REASONS else "other"] += 1
        if amount is not None and isinstance(info, str) and info:
            self.info.add(info)

    def finalize(self):
        return json.dumps([str(self.amount) if self.amount is not None else None, self.reasons, sorted(self.info)])


class _DisplayAggregate(_Aggregate):
    """Keep the frozen subtotal for reconciliation while displaying all priced tokens."""
    def __init__(self):
        super().__init__()
        self.estimate = self.blended = self.claude = Decimal(0)

    def step(self, amount, incomplete, info, reason, estimated, supplement, share):
        extra = (money(estimated) or 0) + (money(supplement) or 0)
        if extra:
            self.estimate += extra
            if share is not None:
                self.blended += extra
                self.claude += extra * Decimal(share)
            if amount is None or money(amount) is None:
                return
            incomplete = False
        super().step(amount, incomplete, info, reason)

    def finalize(self):
        display = str((self.amount or 0) + self.estimate) if self.estimate else self.amount
        return json.dumps([display, self.reasons, sorted(self.info), self.amount, self.blended, self.claude],
                          default=str)


def _usd(balances, missing):
    total = sum(balances.values()) if balances else None

    def number(value):
        if value is not None:
            result = float(value)
            return result if math.isfinite(result) else None

    return dict(claude=number(balances.get("claude")), gpt=number(balances.get("gpt")),
                gemini=number(balances.get("gemini")), total=number(total), missing=missing)


def summarize(projects, today):
    dates, sources, stale = set(), set(), False
    for project in projects:
        balances, reasons = {}, Counter()
        for detail in project["details"]:
            raw = detail.pop("cost")
            if raw is None:  # All leases filtered out of pricing, still present in token totals.
                detail["usd"] = _usd({}, 0)
                continue
            # An unassigned lease can still have usage. Keep its gaps and any
            # verified amount in the total without guessing a provider.
            bucket = BUCKETS.get(detail["adapter"], "unknown")
            amount, counts, infos, *_ = json.loads(raw)
            for info in infos:
                try:
                    data = json.loads(info)
                    stamp, urls, old = data.get("accurate") if isinstance(data, dict) else data
                    if (date.fromisoformat(stamp).isoformat() != stamp or stamp > today or type(old) is not bool
                            or not isinstance(urls, list) or not all(isinstance(url, str) for url in urls)):
                        continue
                except (ValueError, TypeError, RecursionError):
                    continue
                dates.add(stamp)
                sources.update(urls)
                stale |= old
            priced = {}
            if amount is not None:
                priced[bucket] = Decimal(amount)
                balances[bucket] = balances.get(bucket, Decimal(0)) + priced[bucket]
            reasons.update(counts)
            detail["usd"] = _usd(priced, sum(counts.values()))
        project["usd"] = _usd(balances, sum(reasons.values()))
        if reasons:
            project["usd"]["reasons"] = dict(reasons)
    latest = max(dates, default=None)
    return dict(as_of=latest, sources=sorted(sources), stale=stale or latest != today)


# Local snapshots always win. These standard USD/MTok reference rates only cover
# cold starts (before the first successful fetch) or private model names without
# a priceable family. They are estimates, never inserted into official_prices.
# Sources: official_prices._ANTHROPIC and official_prices._OPENAI, 2026-12-23.
_REFERENCE_RATES = {
    "opus": ("claude-opus-5-5", "4", "20", "0.20", "5", "8"),
    "sonnet": ("claude-sonnet-5-5", "2", "10", "0.10", "2.5", "4"),
    "haiku": ("claude-haiku-4-5", "1", "5", "0.10", "1.25", "2"),
    "fable": ("claude-fable-5-2", "8", "40", "0.20", "10", "16"),
    "astra": ("gpt-6.2-astra", "8", "40", "0.4", "10", "20"),
    "sol": ("gpt-6.2-sol", "2", "10", "0.1", "2.5", "5"),
    "terra": ("gpt-6.1-terra", "1", "5", "0.05", "1.25", "2.5"),
    "luna": ("gpt-6-luna", "0.1", "0.5", "0.01", "0.125", "0.25"),
    "mini": ("gpt-5.4-mini", "0.75", "4.5", "0.075"),
    "nano": ("gpt-5.4-nano", "0.2", "1.25", "0.02"),
    "gpt": ("gpt-5.5", "5", "30", "0.5"),
}


# The dearest listed text model, so that a daily limit is never underestimated (gemini_prices.SOURCE, 2026-12-24).
_GEMINI_REFERENCE = ("gemini-4-carbon", "4", "20", "0.20")


def _series(model):
    """Comparable numeric versions, preserving Opus/Sonnet and GPT product suffixes."""
    if m := re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d+))?", model):
        return m[1], (int(m[2]), int(m[3] or 0))
    if m := re.fullmatch(r"gpt-(\d+)(?:\.(\d+))?(?:-([a-z0-9-]+))?", model):
        return m[3] or "gpt", (int(m[1]), int(m[2] or 0))
    return None, ()


def _public_price_name(model):
    """The catalog's spelling of a channel id: no vendor prefix, version suffix or date."""
    name = re.sub(r"^.*?(?=claude-|gpt-|gemini-)", "", model.lower())
    name = re.sub(r"(-v\d+)?(:\d+)?$", "", name)
    name = re.sub(r"-(?:\d{8}|\d{4}-\d\d-\d\d)$", "", name)
    if name.startswith("claude-"):
        name = name.replace(".", "-")
        name = re.sub(r"^claude-(\d+(?:-\d+)?)-([a-z]+)$", r"claude-\2-\1", name)
    return name


def official_rate(conn, day, adapter, model):
    """Whether the official price list has this very model. An older model's rate does not count."""
    return any(_quote(conn, day, adapter, name, context_tokens=1, required=("input", "output"))
               for name in dict.fromkeys((model, _public_price_name(model))))


def _times(quote, factor):
    """A channel's own price: the official one times its factor. Budget, limits and the channel's cost in the usage
    reports all come from this quote, so they show the same amount."""
    if quote and factor and Decimal(str(factor)) != 1:
        quote = quote | {k: format(Decimal(quote[k]) * Decimal(str(factor)), "f") for k in FIELDS if quote.get(k) is not None}
    return quote


def listed_rates(entry, quote):
    """The official rates behind a charge, for the price columns: without the channel's factor."""
    rates = {k: quote[k] for k in (*FIELDS, "as_of") if k in quote}
    if factor := entry.get("price_rate"):
        for k in FIELDS:
            if rates.get(k) is not None:
                rates[k] = format((Decimal(rates[k]) / Decimal(factor)).quantize(Decimal("1e-12")).normalize(), "f")
    return rates


def _same_model_quote(conn, day, adapter, model, *, context_tokens, required):
    """Only the returned model or its catalog spelling, in that order."""
    def price(name):
        return _quote(conn, day, adapter, name, context_tokens=context_tokens, required=required)

    if quote := price(model):
        return model, quote
    name = _public_price_name(model)
    return name, price(name) if name != model else None


def _gateway_quote(conn, day, adapter, entry):
    """Gateway budget and final ledger share a single frozen quote, including its basis."""
    model = entry["model"]
    tokens = entry["tokens"]
    inputs = sum(tokens) - tokens[1]
    required = tuple(k for k, n in zip(FIELDS, tokens) if n)
    name, quote = _same_model_quote(conn, day, adapter, model, context_tokens=inputs, required=required)
    if quote:
        if name != model:
            entry["price_model"] = name
        return quote
    family, version = _series(name)
    if family:
        candidates = conn.execute("""SELECT model FROM official_prices WHERE adapter=? AND as_of<=?
            UNION SELECT model FROM official_context_prices WHERE adapter=? AND as_of<=?
            UNION SELECT model FROM official_claude_context WHERE adapter=? AND as_of<=?""", (adapter, day) * 3)
        previous = []
        for (other,) in candidates:
            product, number = _series(re.sub(r"-\d{8}$", "", other))
            if product == family and number < version:
                previous.append((number, other))
        for _, older in sorted(previous, reverse=True):
            if quote := _quote(conn, day, adapter, older, context_tokens=inputs, required=required):
                entry.update(price_model=older, price_estimated=True)
                return quote
    if adapter == "gemini":
        basis, inp, out, cached = _GEMINI_REFERENCE
        entry.update(price_model=basis, price_estimated=True, price_reference=True)
        return dict(as_of=min(day, "2026-12-24"), source=official_prices._GEMINI, input=inp, output=out, cache_read=cached)
    claude = adapter == "claude_code"
    default = "opus" if claude else "gpt"
    basis, inp, out, cached, *writes = _REFERENCE_RATES.get(family, _REFERENCE_RATES[default])
    entry.update(price_model=basis, price_estimated=True, price_reference=True)
    source = official_prices._ANTHROPIC if claude else official_prices._OPENAI
    write_keys = FIELDS[3:5] if claude else FIELDS[5:7]
    return dict(as_of=min(day, "2026-12-23"), source=source, input=inp, output=out, cache_read=cached,
                **dict(zip(write_keys, writes or [inp, inp])))


def gateway_charge(conn, day, adapter, model, usage, factor=None):
    """One provider response, normalized to the same evidence and rate snapshot as Meter.save."""
    if adapter == "gemini":
        # Chat Completions counters. Google leaves thinking out of completion_tokens but in total_tokens; it is billed
        # as output. A provider that already counts it there has total = prompt + completion.
        raw, out, total = (usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
        raw, out = usage.get("input_tokens", raw), usage.get("output_tokens", out)
        details = usage.get("prompt_tokens_details")
        read = (details.get("cached_tokens") if isinstance(details, dict) else None) or 0
        if not all(map(_count, (raw, out, read))) or read > raw:
            return None, None, None
        if _count(total) and total > raw + out:
            out = total - raw
        counters = [raw, out, read, 0, raw + out]
        entry = dict(day=day, model=model, tokens=[raw - read, out, read, 0, 0, 0, 0, 0], context_tokens=raw)
    elif adapter == "codex":
        counts = codex_reporting.counters(usage, known_read=0)
        if not counts:
            return None, None, None
        raw, out, read, half, long = counts
        counters = [raw, out, read, (half or 0) + (long or 0), raw + out]
        entry = _codex_entry(day, model, counts, single=True)
        if codex_reporting.counters(usage) is None:
            entry["missing_cache"] = True
    else:
        raw, out = usage.get("input_tokens"), usage.get("output_tokens")
        read = usage.get("cache_read_input_tokens", 0)
        normalized = dict(usage, cache_read_input_tokens=read)
        if "cache_creation" not in normalized:
            normalized.setdefault("cache_creation_input_tokens", 0)
        counts = _claude_counts(normalized)
        write = sum(counts[3:]) if counts else normalized.get("cache_creation_input_tokens")
        if not all(map(_count, (raw, out, read, write))):
            return None, None, None
        counters = [raw, out, read, write, raw + out + read + write]
        entry = dict(day=day, model=model, tokens=counts, context_tokens=raw + read + write)
        if "cache_read_input_tokens" not in usage or not ({"cache_creation_input_tokens", "cache_creation"} & usage.keys()):
            entry["missing_cache"] = True
        if not counts:
            if not write or normalized.get("cache_creation") is not None:
                return counters, None, None
            # Some compatible Messages endpoints report a total without a TTL
            # split. Use the default five-minute tariff only for gateway estimates.
            entry.update(tokens=[raw, out, read, write, 0], price_estimated=True, cache_ttl_estimated=True)
    # Channel IDs (e.g. a Bedrock profile ARN) may exceed the CLI ledger's
    # 80-character identifier limit. Quote the original within catalog bounds
    # and retain a stable, opaque identifier for the historical evidence.
    if not run_models.MODEL_RE.fullmatch(model):
        alias = "channel-alias-" + hashlib.sha256(model.encode()).hexdigest()
        if len(model) > 200:
            entry["model"] = alias
        entry.update(price_estimated=True, model_alias=True)
    quote = entry["quote"] = _times(_gateway_quote(conn, day, adapter, entry), factor)
    if factor and Decimal(str(factor)) != 1:
        entry["price_rate"] = str(factor)
    if entry.get("model_alias"):
        entry["model"] = alias
    return counters, entry, _cost(quote, entry["tokens"])
