"""Mirror reconciliation summaries. No identities, provider names or billing terms cross the socket."""
import csv
import io
import json
import re
import secrets
import time
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Literal

from fastapi import Depends, HTTPException, Response
from fastapi.responses import JSONResponse

from common import config
from server import attachment_relay, mirror_storage, site_models, site_relay
from server import i18n, usage_costs, site_link_wire
from server import settlement_schedule, site_identity as sites, usage_lines, usage_report, internal_settlement, settlement_review

COUNTS = ("orders", "requests", *usage_report.COUNTERS, "unposted_orders", "unposted_batches", "unposted")
FIELDS = ("kind", "model", "source", *COUNTS, "confirmed_usd")
INTERNAL_FIELDS = FIELDS + internal_settlement.MEASURES
SOURCES = ("api", "subscription", "unassigned")
KINDS = ("task", "api", "assist")


def daily_rows(db, first, today, settlement=None, as_of=None, evidence=None):
    """Reduce the exact same subtotals as the unfiltered administrator report, before any UI visibility rules.
    A dict in evidence asks for each row's price basis and receives the pieces priced without a receipt."""
    remote = mirror_storage.remote_accounting()
    if remote:
        if not db.settlement_site:
            raise ValueError("unregistered site")
        settlement = site_models.owner(db.settlement_site), dict(measure=True, extended=True, revision=0)
    query = usage_report.Query(today, first, today, usage_report.Scope(None, None, admin=True),
                               {}, {}, settlement=settlement,
                               settlement_as_of=as_of if as_of is not None else time.time_ns())
    grouped = {}
    with usage_report.snapshot(db) as conn, localcontext() as ctx:
        ctx.prec = 72
        # Share the mirror's read-only recovery, but keep the uncut snapshot
        # and original channel keys used by upstream accounting.
        if settlement:
            query = replace(query, review=settlement_review.for_display(conn, query))
        # Never publish a partial day during an upgrade.
        rebuilding = {r[0] for r in conn.execute(
            "SELECT DISTINCT day FROM usage_ledger WHERE day BETWEEN ? AND ? AND version!=?",
            (first, today, usage_lines.VERSION))}
        pending = conn.execute("SELECT 1 FROM usage_jobs WHERE name IN ('history','answers')").fetchone()
        for row in usage_report._subtotals(conn, query, first, today):
            if row["day"] in rebuilding:
                continue
            kind = "task"
            if row.get("requests"):
                kind = "api" if row["member"] == usage_report.EXTERNAL else "assist"
            source = "subscription" if row["channel"] in (
                "gpt_subscription", "claude_subscription", "gemini_subscription", "subscription") else "api"
            if evidence is not None and (row.get("unassigned") or row["channel"] in (None, "", usage_report.UNKNOWN)):
                source = "unassigned"
            model = row["model"] or usage_report.UNKNOWN
            if remote and not site_link_wire.public_model(model):
                # Aggregate private aliases before grouping, retaining their totals.
                public = usage_costs._public_price_name(model)
                model = public if site_link_wire.public_model(public) else usage_report.UNKNOWN
            key = kind, model, source
            total = grouped.setdefault(row["day"], {}).setdefault(key, {})
            usage_report.add(total, row)
            if row.get("_slices") and settlement[1].get("extended"):
                usage_report.collect_slices(total.setdefault("_slices", {}), row)
                counts = total.setdefault("_counts", {})
                for i, family in enumerate(dict.fromkeys(f for f, _ in row["_slices"])):
                    counts[family] = counts.get(family, 0) + (0 if i else row.get("tokens") or 0)
            # API daily batches can contain both posted and unposted requests.
            missing = sum(p.get("requests", 0) for p in row.get("finance_lines", ()) if p.get("pending_reason"))
            total["unposted"] = total.get("unposted", 0) + row.get("unposted_orders", 0) + missing
        if query.review and evidence is not None:
            evidence.update(wanted=query.review.tariffs.wanted)
        for groups in grouped.values():
            for total in groups.values():
                # A rate still in transit has a price but no slice yet.
                parts = total.get("_slices", {}).values()
                if (sum(a for a, _ in parts) != total.get("official_usd", 0)
                        or sum(b for _, b in parts) != total.get("settlement_usd", 0)):
                    total.pop("_slices", None)
    days = {}
    for day, groups in grouped.items():
        days[day] = [dict(kind=kind, model=model, source=source,
                          confirmed_usd=usage_report.public(total.get("confirmed_usd")),
                          **(dict(slices=dict(revision=settlement[1]["revision"], tokens=total["_counts"],
                                              parts=[[f, r, format(a, "f"), format(b, "f")]
                                                     for (f, r), (a, b) in total["_slices"].items()]))
                             if "_slices" in total else {}),
                          **({"review": total["review"]} if "review" in total else {}),
                          **({"basis": total.get("settlement_basis", {})}
                             if settlement and evidence is not None else {}),
                          **{k: total.get(k, 0) for k in COUNTS},
                          **(dict(official_usd=usage_report.public(total.get("official_usd")),
                                  settlement_usd=usage_report.public(total.get("settlement_usd")),
                                  settlement_pending=total.get("settlement_pending", 0)) if settlement else {}))
                     for (kind, model, source), total in groups.items()]
    if remote:
        from server import site_amounts
        days = {day: [site_amounts.measure(row) for row in rows] for day, rows in days.items()}
    return days, rebuilding, bool(pending)


def frames(day, rows):
    """One day per frame. Even a day with thousands of model names can be replaced atomically."""
    message = dict(op="site_usage_rows", day=day, rows=rows)
    limit = attachment_relay.MAX_FRAME
    if len(json.dumps(message)) + 1 < limit:  # same ASCII encoding and newline as _exchange
        yield message
        return
    if mirror_storage.remote_accounting():
        from server import site_amounts
        rows = list(site_amounts.fragments(rows, limit))
    batch = secrets.token_hex(16)
    # No part number can have more digits than the row count.
    overhead = len(json.dumps(dict(message, rows=[], batch=batch, part=len(rows), more=False))) + 1
    part, chunk = 0, []
    size = 0
    for row in rows:
        length = len(json.dumps(row)) + 2
        if size + length + overhead >= limit:
            if not chunk or length + overhead >= limit:
                raise ValueError("oversized usage row")
            yield dict(message, rows=chunk, batch=batch, part=part, more=True)
            part, chunk, size = part + 1, [], 0
        chunk.append(row)
        size += length
    yield dict(message, rows=chunk, batch=batch, part=part, more=False)


def report(app, today, recent):
    db, plan = app.db, app.db.plan
    settlement = None
    key = site_models.owner(plan.site)
    as_of = time.time_ns()
    if mirror_storage.remote_accounting():
        from server import site_link_client
        as_of = site_link_client.accounting_time(as_of)
    # Older peers still receive the original wire format, never synthetic par charges.
    if mirror_storage.remote_accounting():
        if db.settlement_site != plan.site:
            return
        settlement = key, dict(extended=True, replay="self3")
    # Replay old days once when upgrading from journal-only summaries.
    if settlement:
        marker = "site_usage_schedule:" + key
        try:
            # An older primary has no such call. It keeps its strict row format.
            _mix(None)
            evidence = {}
        except (mirror_storage.StorageError, ValueError):
            evidence = None
        except OSError:
            return
        generation = str(settlement[1]["replay"]) + ("v5" if settlement[1].get("extended") else "v4")
        # Replay once after upgrading from the version that merged write lifetimes and tiers.
        complete = generation + "c"
    else:
        marker, generation = "site_usage_rows:" + key, "posted"
        evidence, complete = None, "posted"
    # Replay once more when an upgraded primary can store the price basis.
    saved = db.one("SELECT value FROM meta WHERE key=?", marker)
    if evidence is not None:
        generation = complete
    initial = not saved or saved["value"] not in (generation, complete)
    refresh = initial or time.monotonic() >= db.next_usage_rows
    start = recent if refresh else today - timedelta(days=1)
    # A late repair or a recovered connection can settle a date outside the
    # rolling window. Acknowledge each replacement only if it is still current.
    dirty = dict(db.conn.execute("""SELECT day,version FROM internal_dirty_days
        WHERE owner=? AND day<=? ORDER BY day LIMIT 32""", (key, today.isoformat()))) if settlement else {}
    first = "0001-01-01" if initial else start.isoformat()
    days, rebuilding, pending = daily_rows(db, first, today.isoformat(), settlement, as_of, evidence)
    if evidence and _fetch_mix(db, evidence["wanted"]):
        days, rebuilding, pending = daily_rows(db, first, today.isoformat(), settlement, as_of, evidence)
    for day in dirty:
        if day < first:
            extra, skipped, _ = daily_rows(db, day, day, settlement, as_of, evidence)
            if not skipped:
                days[day] = extra.get(day, [])
    # Empty replacements remove a date's final row after a correction.
    for i in range((today - start).days + 1):
        day = (today - timedelta(days=i)).isoformat()
        if day not in rebuilding:
            days.setdefault(day, [])
    for day in sorted(days, reverse=True):
        for message in frames(day, days[day]):
            try:
                if site_relay.send_usage(message) != {"ok": True}:
                    return
            except (mirror_storage.StorageError, OSError, ValueError):
                # Older primaries reject the unknown op. Retry the entire window on the next poll.
                return
        if day in dirty:
            db.run("DELETE FROM internal_dirty_days WHERE owner=? AND day=? AND version=?", key, day, dirty[day])
    if refresh and not rebuilding and not (initial and pending):
        if initial:
            db.run("INSERT OR REPLACE INTO meta VALUES(?,?)", marker, generation)
        db.next_usage_rows = time.monotonic() + 6 * 3600


def _mix(model):
    reply = site_relay.send_usage(dict(op="site_usage_mix", model=model))
    counts = reply.get("mix") if type(reply) is dict and set(reply) == {"mix"} else ()
    if counts is not None and (type(counts) is not list or len(counts) != 4 or not sum(
            n if type(n) is int and 0 <= n < 2**63 else -2**70 for n in counts) > 0):
        raise ValueError("invalid token ratio")
    return counts


def _fetch_mix(db, models):
    """Ask the primary only for models this site has never measured. Kept, so a price stays fixed."""
    found = {}
    try:
        for model in sorted(models)[:32]:
            if mirror_storage.remote_accounting() and not site_link_wire.public_model(model):
                continue
            if counts := _mix(model):
                found[model] = counts
    except (mirror_storage.StorageError, OSError, ValueError):
        pass
    if found:
        with db.conn.transaction():
            for model, counts in found.items():
                db.run("INSERT OR IGNORE INTO usage_mix VALUES(?,?,?)", model, json.dumps(counts), time.time_ns())
    return bool(found)


def _values(row):
    if (type(row) is not dict or row.keys() - {"slices", "basis"} not in (
            set(FIELDS), set(INTERNAL_FIELDS), set(INTERNAL_FIELDS + ("review",)))
            or row["kind"] not in KINDS
            or row["source"] not in SOURCES or not isinstance(row["model"], str)
            or not 1 <= len(row["model"]) <= 4096
            or any(type(row[k]) is not int or not 0 <= row[k] < 2**63 for k in COUNTS)):
        raise ValueError("invalid usage row")
    for field in ("confirmed_usd", "official_usd", "settlement_usd"):
        amount = row.get(field)
        if amount is not None and (not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,95})?", amount)):
            raise ValueError("invalid usage amount")


def report_usage(app):
    """Replay three calendar months so late prices and corrected receipts replace earlier totals."""
    from server import site_usage
    plan = app.db.plan
    if not plan.site or sites.local_site(app.PRIMARY_HOST) != plan.site:
        return
    today = date.fromisoformat(app.now()[:10])
    recent = today.replace(day=1)
    for _ in range(2):
        recent = (recent - timedelta(days=1)).replace(day=1)
    if plan.cached and plan.limit:
        _report_amounts(app, today, recent)
    # Even an unlimited mirror has usage. A new-op rejection cannot defer the amount report.
    site_usage.report(app, today, recent)


def _report_amounts(app, today, recent):
    plan = app.db.plan
    refresh = time.monotonic() >= plan.next_reconciliation
    start = recent if refresh else today - timedelta(days=1)
    days = usage_report.official_days(app.db, start.isoformat(), today.isoformat())
    if days:
        reply = site_relay.send_usage(dict(op="site_usage", days=days))
        if mirror_storage.remote_accounting() and reply != {"ok": True}:
            return
        if refresh:
            plan.next_reconciliation = time.monotonic() + 6 * 3600


