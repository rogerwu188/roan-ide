"""Read-only usage estimates in USD per million text tokens.

D18.2 calls init_prices at schema setup and refresh_prices at startup and daily
on a dedicated background connection (UTC). Only refresh_prices does I/O over
HTTPS. Prefer a usage-day observation. Otherwise select the same model's
latest official snapshot and evaluate its terms as of the current UTC day.

Sources below are public API Markdown documents. Only standard, unambiguous
rates fit this interface. Excludes
priority, batch or regional adjustments. OpenAI cached input is a read; its
30m/12h writes cannot stand in for Anthropic 5m/1h writes. Missing keys are
unknown. Claude version IDs checked against
https://platform.claude.com/docs/en/about-claude/model-deprecations.md
"""
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import NamedTuple

import httpx

try:
    from server import gemini_prices
except ModuleNotFoundError as exc:
    if exc.name != "server.gemini_prices":
        raise
    gemini_prices = None  # The Claude/GPT feed keeps working without the Gemini module.

_OPENAI = "https://developers.openai.com/api/docs/pricing.md"
_ANTHROPIC = "https://platform.claude.com/docs/en/about-claude/pricing.md"
_GEMINI = gemini_prices.SOURCE if gemini_prices is not None else None
_CODEX = {
    f"https://developers.openai.com/api/docs/models/{model}.md": model
    for model in ("gpt-5.3-codex", "gpt-5.2-codex")
}
_SOURCES = {_OPENAI: "codex", _ANTHROPIC: "claude_code", **dict.fromkeys(_CODEX, "codex")}
if _GEMINI is not None:
    _SOURCES[_GEMINI] = "gemini"
# Compatibility only for snapshots predating price_models. Never filter imports by these sets.
_GPT = {
    "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.2", "gpt-5.1",
    "gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini",
}
_TIERED = {
    "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra",
    "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol", "gpt-6.1-terra", "gpt-6-luna",
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
}
_CONTEXT_HEADER = ["Model"] + [
    f"{tier} context {metric}" for tier in ("Short", "Long")
    for metric in ("input", "output", "cached input", "30m write", "12h write")
]
_FLAT_HEADER = ["Model", "Input", "Output", "Cached input"]
_LEGACY_CLAUDE = {
    "Claude Fable 5.2": "claude-fable-5-2",
    "Claude Fable 5.1": "claude-fable-5-1",
    "Claude Fable 5": "claude-fable-5",
    "Claude Opus 5.5": "claude-opus-5-5",
    "Claude Opus 5": "claude-opus-5",
    "Claude Opus 4.8": "claude-opus-4-8",
    "Claude Opus 4.7": "claude-opus-4-7",
    "Claude Opus 4.6": "claude-opus-4-6",
    "Claude Opus 4.5": "claude-opus-4-5-20251101",
    "Claude Sonnet 5.5": "claude-sonnet-5-5",
    "Claude Sonnet 5": "claude-sonnet-5",
    "Claude Sonnet 4.6": "claude-sonnet-4-6",
    "Claude Haiku 4.5": "claude-haiku-4-5-20251001",
}
_DATED = {name: model for name, model in _LEGACY_CLAUDE.items() if re.search(r"-[0-9]{8}$", model)}
_GPT_ID = re.compile(r"gpt-[a-z0-9]+(?:[.-][a-z0-9]+)*")
_CLAUDE_ID = re.compile(r"claude-[a-z]+-[0-9]+(?:-[0-9]+)*")
_FIELDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
_LOG = logging.getLogger(__name__)
recheck_requested = threading.Event()


class _ContextRates(NamedTuple):
    short_limit: int
    short: tuple
    long: tuple


def init_prices(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS official_prices (
        adapter TEXT NOT NULL, model TEXT NOT NULL, as_of TEXT NOT NULL,
        source TEXT NOT NULL, input TEXT NOT NULL, output TEXT NOT NULL,
        cache_read TEXT NOT NULL, cache_write_5m TEXT, cache_write_1h TEXT,
        PRIMARY KEY(adapter, model, as_of))""")
    conn.execute("CREATE INDEX IF NOT EXISTS official_prices_day ON official_prices(as_of, source)")
    # Keep old snapshots intact. An older reader must never see a tier as a flat rate.
    conn.execute("""CREATE TABLE IF NOT EXISTS official_context_prices (
        adapter TEXT NOT NULL, model TEXT NOT NULL, as_of TEXT NOT NULL,
        source TEXT NOT NULL, short_limit INTEGER NOT NULL,
        short_input TEXT NOT NULL, short_output TEXT NOT NULL, short_read TEXT NOT NULL,
        short_write_30m TEXT NOT NULL, short_write_12h TEXT NOT NULL,
        long_input TEXT NOT NULL, long_output TEXT NOT NULL, long_read TEXT NOT NULL,
        long_write_30m TEXT NOT NULL, long_write_12h TEXT NOT NULL,
        PRIMARY KEY(adapter, model, as_of))""")
    conn.execute("CREATE INDEX IF NOT EXISTS official_context_day ON official_context_prices(as_of, source)")
    conn.execute("""CREATE TABLE IF NOT EXISTS official_price_lease (
        day TEXT PRIMARY KEY, owner TEXT NOT NULL, expires INTEGER NOT NULL)""")
    # Claude writes have different durations. Never expose them as GPT writes.
    conn.execute("""CREATE TABLE IF NOT EXISTS official_claude_context (
        adapter TEXT NOT NULL, model TEXT NOT NULL, as_of TEXT NOT NULL,
        source TEXT NOT NULL, short_limit INTEGER NOT NULL,
        short_input TEXT NOT NULL, short_output TEXT NOT NULL, short_read TEXT NOT NULL,
        short_write_5m TEXT NOT NULL, short_write_1h TEXT NOT NULL,
        long_input TEXT NOT NULL, long_output TEXT NOT NULL, long_read TEXT NOT NULL,
        long_write_5m TEXT NOT NULL, long_write_1h TEXT NOT NULL,
        PRIMARY KEY(adapter, model, as_of))""")
    conn.execute("CREATE INDEX IF NOT EXISTS claude_context_day ON official_claude_context(as_of,source)")
    conn.execute("""CREATE TABLE IF NOT EXISTS price_models (
        adapter TEXT, model TEXT, source TEXT, tiered INTEGER, PRIMARY KEY(adapter,model,source,tiered))
        WITHOUT ROWID""")
    conn.execute("""CREATE TABLE IF NOT EXISTS price_rechecks (
        day TEXT, source TEXT, attempts INTEGER, next_try INTEGER, requested INTEGER,
        PRIMARY KEY(day,source)) WITHOUT ROWID""")
    conn.execute("""CREATE TABLE IF NOT EXISTS official_price_health (
        source TEXT PRIMARY KEY, failures INTEGER NOT NULL, failure TEXT) WITHOUT ROWID""")
    # Gemini Standard text rates live in their own table so the existing Claude/GPT
    # tables and old snapshots keep their exact shape and meaning.
    conn.execute("""CREATE TABLE IF NOT EXISTS official_gemini_prices (
        adapter TEXT NOT NULL, model TEXT NOT NULL, as_of TEXT NOT NULL,
        source TEXT NOT NULL, short_limit INTEGER,
        input TEXT NOT NULL, output TEXT NOT NULL, cache_read TEXT NOT NULL,
        long_input TEXT, long_output TEXT, long_cache_read TEXT, periods TEXT,
        PRIMARY KEY(adapter, model, as_of))""")
    conn.execute("CREATE INDEX IF NOT EXISTS official_gemini_day ON official_gemini_prices(as_of, source)")
    # Snapshots saved before dated periods were stored keep NULL here; they are only
    # quotable on their own as_of day, never extrapolated past an unknown expiry.
    gemini_columns = {r[1] for r in conn.execute("PRAGMA table_info(official_gemini_prices)")}
    if "periods" not in gemini_columns:
        conn.execute("ALTER TABLE official_gemini_prices ADD COLUMN periods TEXT")
    # Older snapshots may predate explicit cache-write columns. NULL is an
    # unknown rate, never a zero or a rate borrowed from a newer snapshot.
    for table, fields in (("official_prices", ("cache_write_5m", "cache_write_1h")),
                          ("official_context_prices", ("short_write_30m", "short_write_12h",
                                                       "long_write_30m", "long_write_12h"))):
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for field in fields:
            if field not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {field} TEXT")


def _done(conn, day):
    # An old flat-only OpenAI import is not a completed tiered publication.
    rows = conn.execute(
        """SELECT source,adapter FROM official_prices WHERE as_of=? AND source<>?
           UNION SELECT source,adapter FROM official_context_prices WHERE as_of=?
           UNION SELECT source,adapter FROM official_claude_context WHERE as_of=?
           UNION SELECT source,adapter FROM official_prices WHERE as_of=? AND source=? AND EXISTS
             (SELECT 1 FROM price_models m WHERE m.source=official_prices.source
              AND m.adapter=official_prices.adapter AND m.model=official_prices.model)""",
        (day, _OPENAI, day, day, day, _OPENAI)).fetchall()
    if _GEMINI is not None:
        rows = rows + conn.execute(
            "SELECT source,adapter FROM official_gemini_prices WHERE as_of=?", (day,)).fetchall()
    return {r[0] for r in rows if r[0] in _SOURCES and _SOURCES[r[0]] == r[1]}


def catalog(conn, day, *, exhausted=False):
    """Public snapshot health. Never consult tasks or return arbitrary stored URLs."""
    stamps = [(src, stamp) for src, adapter, stamp in conn.execute("""
        SELECT source,adapter,MAX(as_of) FROM official_prices WHERE as_of<=? GROUP BY source,adapter
        UNION ALL
        SELECT source,adapter,MAX(as_of) FROM official_context_prices WHERE as_of<=? GROUP BY source,adapter
        UNION ALL
        SELECT source,adapter,MAX(as_of) FROM official_claude_context WHERE as_of<=? GROUP BY source,adapter
        """, (day, day, day)) if src in _SOURCES and _SOURCES[src] == adapter]
    if _GEMINI is not None:
        stamps += [(src, stamp) for src, adapter, stamp in conn.execute("""
            SELECT source,adapter,MAX(as_of) FROM official_gemini_prices WHERE as_of<=?
            GROUP BY source,adapter""", (day,)) if src in _SOURCES and _SOURCES[src] == adapter]
    latest = max((stamp for _, stamp in stamps), default=None)
    if latest == day:
        status = "ready" if _done(conn, day) == _SOURCES.keys() else "partial"
    elif latest:
        status = "stale"
    else:
        status = "unavailable" if exhausted else "pending"
    return dict(as_of=latest, sources=sorted({src for src, _ in stamps}), status=status)


def _source(adapter, model):
    if not isinstance(model, str) or len(model) > 128:
        return
    if adapter == "gemini" and gemini_prices is not None and gemini_prices.publication_model(model):
        return _GEMINI
    if adapter == "claude_code" and _CLAUDE_ID.fullmatch(model):
        return _ANTHROPIC
    if adapter == "codex" and _GPT_ID.fullmatch(model) and not model.endswith(("-fast", "-batch", "-priority")):
        return _OPENAI


def _series(model):
    """Compare numeric components, preserving variants such as astra vs sol and flash vs flash-lite."""
    name = re.sub(r"-(?:[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})$", "", model)
    match = re.fullmatch(r"(claude-[a-z]+)-([0-9]+(?:-[0-9]+)*)", name)
    if match:
        return match[1], tuple(map(int, match[2].split("-")))
    match = re.fullmatch(r"(gpt|gemini)-([0-9]+(?:\.[0-9]+)*)([a-z]*)(-[a-z0-9.-]+)?", name)
    if match:
        return match[1] + match[3] + (match[4] or ""), tuple(map(int, match[2].split(".")))


def related_models(conn, adapter, model):
    """Search only provider publications. Estimates never enter the model registry."""
    if not _source(adapter, model):
        return
    if adapter == "gemini":
        model = gemini_prices.publication_model(model)
    target = _series(model)
    if not target:
        return
    family, version = target
    try:
        names = {r[0] for r in conn.execute("SELECT model FROM price_models WHERE adapter=?", (adapter,))}
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        return ()   # no feed has been stored yet
    # Earlier installations have official snapshots but no registry yet.
    if adapter == "claude_code":
        names.update(_LEGACY_CLAUDE.values())
    elif adapter == "codex":
        names.update(_GPT, _TIERED, _CODEX.values())
    else:
        names.update(gemini_prices.TEXT_MODELS)
    lower, higher = [], []
    for name in names:
        if name == model or not _source(adapter, name):
            continue
        other = _series(name)
        if other and other[0] == family:
            (lower if other[1] <= version else higher).append((other[1], name))
    for _, name in sorted(lower, reverse=True) + sorted(higher):
        yield name


def _publications(adapter, model):
    """Only canonical IDs and the provider's own text documents are quotable."""
    if not isinstance(model, str):
        return
    if adapter == "gemini" and gemini_prices is not None:
        base = gemini_prices.publication_model(model)
        if base:
            yield "official_gemini_prices", base, _GEMINI
        return
    source = _source(adapter, model)
    if not source:
        return
    if adapter == "codex":
        for url, name in _CODEX.items():
            if model == name:
                yield "official_prices", model, url
        yield "official_context_prices", model, source
        if model in _TIERED:
            return  # historical flat imports for these models were unsafe
    else:
        yield "official_claude_context", model, source
    yield "official_prices", model, source


_COLUMNS = {
    "official_prices": "input,output,cache_read,cache_write_5m,cache_write_1h",
    "official_context_prices": """short_limit,short_input,short_output,short_read,short_write_30m,
        short_write_12h,long_input,long_output,long_read,long_write_30m,long_write_12h""",
    "official_claude_context": """short_limit,short_input,short_output,short_read,short_write_5m,
        short_write_1h,long_input,long_output,long_read,long_write_5m,long_write_1h""",
    "official_gemini_prices": """short_limit,input,output,cache_read,long_input,long_output,
        long_cache_read,periods""",
}


def _snapshot(conn, publication, adapter, day, *, exact):
    table, model, source = publication
    # A pre-Markdown OpenAI import used the public API pricing page for flat GPT rates.
    legacy = "https://openai.com/api/pricing/" if model in _GPT else source
    op = "=" if exact else "<="
    return conn.execute(f"""SELECT as_of,source,{_COLUMNS[table]} FROM {table}
        WHERE adapter=? AND model=? AND as_of{op}? AND source IN (?,?)
          AND date(as_of,'+0 days')=as_of ORDER BY as_of DESC LIMIT 1""",
        (adapter, model, day, source, legacy)).fetchone()


def _rates(row, table, adapter, effective, inputs, single):
    """Keep tier selection and every rate on the same snapshot and validity window."""
    stamp, source = row[:2]
    limit = None
    fields = _FIELDS if adapter == "claude_code" else _FIELDS[:3]
    if table == "official_gemini_prices":
        limit, *values, periods = row[2:]
        if periods is not None:
            period = gemini_prices.period_for(periods, effective)
            if period is None:
                return None, "no_rate"
            limit = period.get("short_limit")
            values = [period.get(prefix + key) for prefix in ("", "long_") for key in _FIELDS[:3]]
        elif stamp != effective:
            return None, "no_rate"  # no validity information in a legacy Gemini snapshot
        if limit is None and any(v is not None for v in values[3:]):
            return None, "no_rate"
    elif table in ("official_context_prices", "official_claude_context"):
        limit, *values = row[2:]
        if adapter == "codex":
            fields = (*_FIELDS[:3], "cache_write_30m", "cache_write_12h")
        if limit is None:
            return None, "no_rate"
    else:
        values = row[2:]
    if limit is not None:
        if type(limit) is not int or limit <= 0:
            return None, "no_rate"
        if type(inputs) is not int or inputs <= 0 or (not single and inputs > limit):
            return None, "no_context"
        if inputs > limit:
            values = values[len(fields):]
    rates = {k: v for k, v in zip(fields, values) if v is not None}
    if (not all(key in rates for key in _FIELDS[:3]) or any(
            not isinstance(v, str) or not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,24})?", v)
            or Decimal(v) <= 0 for v in rates.values())):
        return None, "no_rate"
    if table == "official_gemini_prices":
        rates["thinking"] = rates["output"]
    return dict(as_of=stamp, source=source, **rates), None


def _lookup(conn, day, adapter, model, inputs, *, single, required=(), trace=False, today=None,
            before_today=False):
    # A delayed settlement receipt must replay the schedule at booking, including
    # the fallback selection, without moving the clock for live price lookups.
    if today is None:
        today = _today()
    try:
        if date.fromisoformat(day).isoformat() != day or day > today:
            return None, "no_rate"
    except (TypeError, ValueError):
        return None, "no_rate"
    publications = list(_publications(adapter, model))
    if not publications:
        return None, "no_rate"
    # One indexed seek per supported table and date. Do not use the closest older price to
    # estimate a gap, or search past an expired schedule for an older offer.
    for exact in ((True, False) if day < today else (False,)):
        effective = day if exact else today
        # A frozen fallback can predate today's feed. Exclude only today's
        # observation, never move the effective date or skip a prior snapshot.
        through = ((date.fromisoformat(today) - timedelta(days=1)).isoformat()
                   if before_today and not exact else effective)
        candidates = [(row, pub[0]) for pub in publications
                      if (row := _snapshot(conn, pub, adapter, through, exact=exact)) is not None]
        if not candidates:
            continue
        row, table = max(candidates, key=lambda pair: pair[0][0])
        quote, reason = _rates(row, table, adapter, effective, inputs, single)
        if reason == "no_context":
            # A different day's higher threshold cannot prove a missing split.
            return None, reason
        if quote and all(key in quote for key in required):
            if trace and (effective != day or quote["as_of"] != day):
                # The current schedule can take effect after the document date.
                quote.update(fallback=True, effective_day=effective)
            return quote, None
        # An old snapshot lacking a required write duration is not a usable
        # quote. Retry the whole entry at current rates, never just the write.
    return None, "no_rate"


def quote_for_usage(conn, day, adapter, model, *, context_tokens=None, input_bound=None, required=()):
    """Include fallback provenance in the ledger without changing public quote keys."""
    if input_bound is not None and context_tokens is not None:
        return None
    single = context_tokens is not None
    inputs = context_tokens if single else input_bound
    return _lookup(conn, day, adapter, model, inputs, single=single, required=required, trace=True)[0]


def missing_reason(conn, day, adapter, model, *, context_tokens=None, input_bound=None):
    """A pending publication may still change the short threshold for today."""
    single = context_tokens is not None
    inputs = context_tokens if single else input_bound
    _, reason = _lookup(conn, day, adapter, model, inputs, single=single)
    publication = next(_publications(adapter, model), None)
    if publication and day == _today() and publication[2] not in _done(conn, day):
        if adapter == "codex" and model in _TIERED and not inputs:
            return "no_context"
        return "pending"
    return reason or "no_rate"


def price_for_turn(conn, day, adapter, model, input_bound, *, required=()):
    """A turn sum only proves the short tier when it fits the selected limit."""
    return _lookup(conn, day, adapter, model, input_bound, single=False, required=required)[0]


def price_for(conn, day, adapter, model, context_tokens=None, *, required=()):
    """USD/MTok strings with the real observation date and source, or None.

    context_tokens is the inclusive input of ONE request. The selected tier
    applies to the entire request. Gemini thinking uses its output price.
    """
    return _lookup(conn, day, adapter, model, context_tokens, single=True, required=required)[0]


def _table(lines, header):
    """Require a unique, contiguous table and exact column semantics."""
    def cells(line):
        return [s.strip() for s in line[1:-1].split("|")] if line.startswith("|") and line.endswith("|") else []

    start, = [i for i, line in enumerate(lines) if cells(line) == header]
    divider = cells(lines[start + 1])
    if len(divider) != len(header) or not all(re.fullmatch(":?-{3,}:?", d) for d in divider):
        raise ValueError("unexpected divider")
    rows = {}
    for line in lines[start + 2:]:
        if not line.startswith("|"):
            break
        parts = cells(line)
        if len(parts) != len(header) or parts[0] in rows:
            raise ValueError("ambiguous row")
        rows[parts[0]] = parts[1:]
    return rows


def _amount(cell, claude=False):
    unit = r" / MTok(?:<sup>[0-9]+</sup>)?" if claude else ""
    match = re.fullmatch(r"\$([0-9]{1,6}(?:\.[0-9]{1,12})?)" + unit, cell)
    if not match or Decimal(match[1]) <= 0:
        raise ValueError("invalid rate")
    return match[1]


def _short_limit(before):
    # Bind the inclusive threshold to the snapshot, not the lookup date.
    rule, = [line for line in before if line.startswith("For models and service tiers with **Long**")]
    match = re.fullmatch(
        r"For models and service tiers with \*\*Long\*\* rates, use \*\*Short\*\* for requests "
        r"with up to ([1-9][0-9]{0,2}(?:,[0-9]{3}){1,2}) input tokens, including cached input\. "
        r"Above \1 input tokens, Long rates apply to all input and output tokens in that request\.", rule)
    if not match:
        raise ValueError("unknown context rule")
    return int(match[1].replace(",", ""))


def _standard_rates(lines):
    # Blank lines follow the heading and separate tables. Stop at the first
    # non-table text, even if the next service tier has identical columns.
    heading, = [i for i, line in enumerate(lines) if line == "### Standard pricing data"]
    before = [line for line in lines[:heading] if line]
    if before[-2:] != ["Prices per 1M tokens.", "Standard"]:
        raise ValueError("unknown standard unit")
    rates = {}
    start = heading + 1
    while start < len(lines):
        if not lines[start]:
            start += 1
            continue
        if not lines[start].startswith("|"):
            break
        end = start + 1
        while end < len(lines) and lines[end].startswith("|") and not re.match(r"^\|\s*Model\s*\|", lines[end]):
            end += 1
        table = lines[start:end]
        start = end
        header = [cell.strip() for cell in table[0].strip("|").split("|")]
        if header not in (_CONTEXT_HEADER, _FLAT_HEADER):
            raise ValueError("unexpected standard columns")
        rows = _table(table, header)
        if header == _CONTEXT_HEADER:
            limit = _short_limit(before)
        for model, cells in rows.items():
            if re.fullmatch(r"GPT[- ][0-9][A-Za-z0-9. -]*", model):
                model = model.lower().replace(" ", "-")
            if model in rates:
                raise ValueError("duplicate standard price")
            if _source("codex", model) != _OPENAI:
                continue
            if header == _CONTEXT_HEADER:
                amounts = tuple(map(_amount, cells))
                rates[model] = _ContextRates(limit, amounts[:5], amounts[5:])
            elif cells[-1] == "-":
                # Without a published read rate this is not a complete text quote.
                continue
            elif model in _TIERED:
                raise ValueError("missing context tiers")
            else:
                rates[model] = (*map(_amount, cells), None, None)
    return rates


def _claude_rates(cells):
    base, five, hour, read, out = [_amount(c, True) for c in cells]
    return base, out, read, five, hour


def _parse(source, document):
    lines = [line.strip() for line in document.splitlines()]
    rates = {}
    if source == _ANTHROPIC:
        if "All prices are in USD." not in document:
            raise ValueError("unknown currency")
        rows = _table(lines[lines.index("## Model pricing"):], [
            "Model", "Base input tokens", "5m cache writes", "1h cache writes",
            "Cache hits and refreshes", "Output tokens"])
        tiers = {}
        for name, cells in rows.items():
            name = re.sub(r" \(\[limited availability\]\(https://[^() ]+\)\)$", "", name)
            match = re.fullmatch(
                r"(Claude [A-Za-z]+ [0-9]+(?:\.[0-9]+)*)"
                r"(?: \(for prompts (up to|over|above|longer than|greater than|exceeding) "
                r"([1-9][0-9]{0,2}(?:,[0-9]{3}){1,2}|[1-9][0-9]{3,8}) tokens\))?", name)
            if not match:
                if "prompt" in name.lower():
                    raise ValueError("unknown Claude prompt rule")
                continue
            base, qualifier, threshold = match.groups()
            model = _DATED.get(base, re.sub(r"[ .]", "-", base.lower()))
            if model in rates or (not qualifier and model in tiers):
                raise ValueError("duplicate Claude model")
            if qualifier:
                key = "short" if qualifier == "up to" else "long"
                sides = tiers.setdefault(model, {})
                if key in sides:
                    raise ValueError("duplicate Claude tier")
                sides[key] = int(threshold.replace(",", "")), cells
            else:
                rates[model] = _claude_rates(cells)
        for model, sides in tiers.items():
            if len(sides) != 2:
                _LOG.warning("Incomplete Claude price tiers for %s; keeping previous quote", model)
                continue
            limit, short = sides["short"]
            other, long = sides["long"]
            if limit != other:
                raise ValueError("inconsistent Claude limits")
            rates[model] = _ContextRates(limit, _claude_rates(short), _claude_rates(long))
    elif source == _OPENAI:
        rates = _standard_rates(lines)
    else:
        model = _CODEX[source]
        if f"Model ID: `{model}`" not in lines:
            raise ValueError("wrong model")
        start = lines.index("### Text tokens", lines.index("## Pricing"))
        rows = _table(lines[start:], ["Metric", "Price", "Unit"])
        if set(rows) != {"Input", "Output", "Cached input"} or any(
                unit != "1M tokens" for _, unit in rows.values()):
            raise ValueError("unexpected metrics")
        rates[model] = (*(_amount(rows[k][0]) for k in ("Input", "Output", "Cached input")), None, None)
    if not rates:
        raise ValueError("no supported rates")
    return rates


# Each refresh runs in one thread. Reuse the verified CA store for the
# batch, without sharing cookies or retaining trust settings across days.
_batch_tls = ContextVar("official_prices_tls", default=True)


def _fetch(source):
    if source == _GEMINI and gemini_prices is not None:
        return gemini_prices.fetch(source)
    if _batch_tls.get() is None:
        _batch_tls.set(httpx.create_ssl_context(trust_env=False))
    with httpx.stream("GET", source, timeout=6, follow_redirects=False, trust_env=False,
                      verify=_batch_tls.get()) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("incomplete document")
        data = bytearray()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > 2_000_000:
                raise ValueError("oversized document")
        return data.decode("utf-8")


def _today():
    return datetime.now(timezone.utc).date().isoformat()


@contextmanager
def _write(conn):
    if hasattr(conn, "transaction"):  # server.app._LockedConn
        with conn.transaction():
            yield
    else:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield


def request_recheck(conn, adapter, model):
    """Coalesce misses by source. Never do HTTP on the settlement connection."""
    source = _source(adapter, model)
    day = _today()
    if source and not any(_snapshot(conn, pub, adapter, day, exact=True)
                          for pub in _publications(adapter, model)) and source in _done(conn, day):
        changed = conn.execute("""INSERT INTO price_rechecks VALUES(?,?,0,0,1)
            ON CONFLICT(day,source) DO UPDATE SET requested=1 WHERE requested=0""", (day, source)).rowcount
        if changed:
            recheck_requested.set()


def rechecks_due(conn, day):
    return {r[0] for r in conn.execute("""SELECT source FROM price_rechecks
        WHERE day=? AND requested=1 AND next_try<=?""", (day, int(time.time())))
            if r[0] in (_OPENAI, _ANTHROPIC, _GEMINI)}


def refresh_prices(conn, day, *, recheck_only=False, stop=None):
    """Publish validated sources together. Retry failed sources on the next call."""
    if day != _today():
        raise ValueError("can only observe today's UTC prices")
    if getattr(conn, "_c", conn).in_transaction:
        raise ValueError("refresh requires an idle dedicated connection")
    owner = uuid.uuid4().hex
    with _write(conn):
        extra = rechecks_due(conn, day)
        pending = extra if recheck_only else extra | (_SOURCES.keys() - _done(conn, day))
        if not pending:
            return
        now = int(time.time())
        conn.execute("DELETE FROM official_price_lease WHERE expires<=?", (now,))
        if conn.execute("SELECT 1 FROM official_price_lease WHERE day=?", (day,)).fetchone():
            return
        conn.execute("INSERT INTO official_price_lease VALUES (?,?,?)", (day, owner, now + 300))

        for source in extra:
            # Persist the deadline before the fetch, including on crash or parse failure.
            conn.execute("""UPDATE price_rechecks SET attempts=min(7,attempts+1),
                next_try=?+min(21600,300*(1 << attempts)) WHERE day=? AND source=?""", (now, day, source))

    succeeded, failures = set(), {}
    records = []
    context_records = []
    gemini_records = []
    batch = _batch_tls.set(None)
    try:
        for source in sorted(pending):
            # Leave the lease in finally, without publishing a partial batch
            # or recording failures for sources we never reached.
            if stop is not None and stop.is_set():
                return
            try:
                document = _fetch(source)
            except Exception as exc:
                # Each source is isolated: one failing fetch never blocks the others.
                failures[source] = "fetch"
                _LOG.warning("Official price refresh failed for %s (%s)", source, type(exc).__name__)
                continue
            try:
                if source == _GEMINI:
                    gemini_records = gemini_prices.records(document, day)
                    succeeded.add(source)
                    continue
                prices = _parse(source, document)
            except (ValueError, IndexError, KeyError) as exc:
                failures[source] = "parse"
                _LOG.warning("Official price refresh failed for %s (%s)", source, type(exc).__name__)
                continue
            succeeded.add(source)
            for model, values in prices.items():
                key = (_SOURCES[source], model, day, source)
                if isinstance(values, _ContextRates):
                    context_records.append((*key, values.short_limit, *values.short, *values.long))
                else:
                    records.append((*key, *values))
        with _write(conn):
            if day == _today() and conn.execute(
                    "SELECT 1 FROM official_price_lease WHERE day=? AND owner=?", (day, owner)).fetchone():
                # Only real attempts count. Retries of other pages, lease contention,
                # midnight and scheduler restarts do not change a page's streak.
                for source in pending:
                    conn.execute("""INSERT INTO official_price_health VALUES(?,?,?)
                        ON CONFLICT(source) DO UPDATE SET failure=excluded.failure,
                        failures=CASE WHEN excluded.failure IS NULL THEN 0 ELSE failures+1 END""",
                        (source, int(source in failures), failures.get(source)))
                for record in gemini_records:
                    conn.execute("INSERT OR IGNORE INTO price_models VALUES(?,?,?,?)",
                                 (record[0], record[1], record[3], int(record[4] is not None)))
                    conn.execute("""INSERT INTO official_gemini_prices
                        (adapter,model,as_of,source,short_limit,input,output,cache_read,
                         long_input,long_output,long_cache_read,periods)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(adapter,model,as_of) DO NOTHING""", record)
                for source in extra & succeeded:
                    conn.execute("""UPDATE price_rechecks SET requested=0 WHERE day=? AND source=?""",
                                 (day, source))
                for record in context_records:
                    if record[0] == "claude_code":
                        conn.execute("""INSERT INTO official_claude_context VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(adapter,model,as_of) DO NOTHING""", record)
                        continue
                    conn.execute("""INSERT INTO official_context_prices
                        (adapter,model,as_of,source,short_limit,short_input,short_output,short_read,
                         short_write_30m,short_write_12h,long_input,long_output,long_read,long_write_30m,long_write_12h)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(adapter,model,as_of) DO NOTHING""", record)
                for record in records:
                    conn.execute("""INSERT INTO official_prices
                        (adapter,model,as_of,source,input,output,cache_read,cache_write_5m,cache_write_1h)
                        VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(adapter,model,as_of) DO NOTHING""", record)
                for group, tiered in ((records, 0), (context_records, 1)):
                    for adapter, model, _, source, *_ in group:
                        conn.execute("INSERT OR IGNORE INTO price_models VALUES(?,?,?,?)",
                                     (adapter, model, source, tiered))
    finally:
        _batch_tls.reset(batch)
        with _write(conn):
            conn.execute("DELETE FROM official_price_lease WHERE day=? AND owner=?", (day, owner))
