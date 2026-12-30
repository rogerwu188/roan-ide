"""Admin overview checks on the existing scoped, read-only usage snapshot."""
from collections import defaultdict
from datetime import timedelta
from itertools import groupby

from server import task_times, model_policy, token_usage, usage_costs, usage_guard


def _missing_amounts(conn, where, args, today):
    # Drive the query from today's ledger. A successful run has one final
    # orders=1 part and may have several earlier attempts with separate charges.
    rows = conn.execute(f"""SELECT k.task_id,k.orders,k.tokens,{usage_guard.POSTED},u.amount,u.estimated_amount,h.supplement
        FROM task_tokens k LEFT JOIN usage_usd u USING(task_id,part)
        LEFT JOIN usage_history h ON h.task_id=k.task_id AND h.part=k.part AND h.phase=2
        WHERE k.day=? AND {where} AND EXISTS (
            SELECT 1 FROM tasks t WHERE t.id=k.task_id AND t.kind='run' AND t.status='succeeded')
        ORDER BY k.task_id""", (today, *args))
    completed = missing = 0
    for _, parts in groupby(rows, key=lambda r: r[0]):
        done = tokens = paid = False
        for _, orders, count, entry, accurate, estimate, supplement in parts:
            done |= orders == 1
            tokens |= isinstance(count, int) and count > 0
            paid |= usage_guard.posted(entry) is not None or any((usage_costs.money(v) or 0) > 0 for v in (accurate, estimate, supplement) if v is not None)
        if done:
            completed += 1
            missing += int(tokens and not paid)
    if missing * 20 > completed:
        yield dict(reason="missing_amount_over_5pct", missing=missing, completed=completed)


def _substitutions(conn, where, args, now, prices, active):
    # The retry index includes unresolved older orders even on the first
    # minutes of a new UTC day. Never scan the archive of frozen amounts.
    rows = conn.execute(f"""SELECT k.adapter,u.price_info,u.estimated_amount FROM usage_usd u INDEXED BY usage_quote_retry
        JOIN task_tokens k USING(task_id,part)
        WHERE ({usage_costs.RETRYABLE}) AND {where} AND u.estimated_amount IS NOT NULL
          AND u.price_info IS NOT NULL""", args)
    overdue = {}
    for adapter, raw, amount in rows:
        if not (usage_costs.money(amount) or 0) > 0:
            continue
        meta = token_usage.parse(raw)
        starts, entries = meta.get("borrowed_since"), meta.get("estimates")
        if not isinstance(starts, dict) or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("reason") != "missing_official_price":
                continue
            model, other = entry.get("model"), entry.get("priced_as")
            if not prices._source(adapter, model) or not prices._source(adapter, other):
                continue
            active[adapter].add(model)
            since = starts.get(model)
            if type(since) in (float, int) and 0 < since < now - 86400:
                overdue.setdefault(model, set()).add(other)
    for model, substitutes in sorted(overdue.items()):
        yield dict(reason="fallback_over_24h", model=model, priced_as="、".join(sorted(substitutes)))


def _configured_models(conn, adapter, prices):
    # Reproduce the configured menu without seeding or editing it on this read-only connection.
    row = conn.execute("SELECT value FROM meta WHERE key=?", (model_policy.META_KEY,)).fetchone()
    kind = model_policy.KIND_OF[adapter]
    group = (token_usage.parse(row and row[0]).get("groups") or {}).get(kind) or {}
    names = group["models"] if group else model_policy.SEED_MODELS[kind]
    return sorted({name for name in names if name != model_policy.SMALL and prices._source(adapter, name)})


def _failed_pages(conn, where, args, stamp, prices, active):
    failed = conn.execute("""SELECT source,failures,failure FROM official_price_health
        WHERE failures>=2 ORDER BY source""").fetchall()
    affected = {prices._SOURCES[src] for src, _, _ in failed if src in prices._SOURCES}
    if not affected:
        return
    # A source can fail before the first charge of the day. Include yesterday's
    # models, restricted to the caller's scope. Never return receipt content.
    since = (stamp.date() - timedelta(days=1)).isoformat()
    rows = conn.execute(f"""SELECT k.adapter,u.evidence FROM task_tokens k JOIN usage_usd u USING(task_id,part)
        WHERE k.day BETWEEN ? AND ? AND {where} AND k.tokens>0
          AND k.adapter IN ({','.join('?' * len(affected))})""", (since, stamp.date().isoformat(), *args, *affected))
    for adapter, raw in rows:
        evidence = token_usage.parse(raw)
        entries = evidence.get("entries")
        if isinstance(entries, list):
            for entry in entries or [evidence.get("unsplit")]:
                if isinstance(entry, dict) and prices._source(adapter, entry.get("model")):
                    active[adapter].add(entry["model"])

    labels = {"codex": "OpenAI", "claude_code": "Claude", "gemini": "Gemini"}
    for source, count, failure in failed:
        adapter = prices._SOURCES.get(source)
        if not adapter:
            continue
        if source in prices._CODEX:
            models = [prices._CODEX[source]]
        else:
            models = sorted(active[adapter]) or _configured_models(conn, adapter, prices)
        yield dict(reason="consecutive_price_failures", provider=labels[adapter],
                   models=models, failures=count, failure=failure)


def read(conn, where, args, stamp):
    instant = task_times.timestamp(stamp)
    warnings = list(_missing_amounts(conn, where, args, stamp[:10]))
    prices = usage_costs.official_prices
    if prices is not None and hasattr(prices, "related_models"):
        active = defaultdict(set)
        warnings.extend(_substitutions(conn, where, args, instant.timestamp(), prices, active))
        warnings.extend(_failed_pages(conn, where, args, instant, prices, active))
    warnings.extend(model_policy.warnings(conn, where, args, stamp[:10]))
    return warnings
