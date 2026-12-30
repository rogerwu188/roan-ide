"""Public, undiscounted text rates for the usage page. No refresh or usage reads."""
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from server import gemini_prices, official_prices as prices


def _latest(conn, table, fields, public, day):
    # One bounded primary-key seek per model supported by the importer. A GROUP BY
    # over historical snapshots would grow with every daily refresh.
    values = ",".join("(?,?,?)" for _ in public)
    args = [value for key in public for value in key]
    if table == "official_gemini_prices":
        extra = " UNION SELECT adapter, model, source FROM price_models WHERE adapter='gemini' AND source=?"
        args.append(prices._GEMINI)
    else:
        extra = """ UNION SELECT adapter, model, source FROM price_models
            WHERE tiered=? AND ((adapter='codex' AND source=?) OR (adapter='claude_code' AND source=?))"""
        args.extend((int(table == "official_context_prices"), prices._OPENAI, prices._ANTHROPIC))
    sql = f"""WITH public(adapter, model, source) AS (VALUES {values}{extra})
        SELECT p.adapter, p.model, p.source, p.as_of, {fields}
        FROM public AS m JOIN {table} AS p ON p.rowid = (
            SELECT rowid FROM {table} WHERE adapter=m.adapter AND model=m.model
              AND as_of<=? AND source=m.source AND date(as_of, '+0 days')=as_of
            ORDER BY as_of DESC LIMIT 1)"""
    args.append(day)
    if table == "official_context_prices":
        sql += """ UNION ALL SELECT p.adapter,p.model,p.source,p.as_of,short_limit,
            short_input,short_output,short_read,short_write_5m,short_write_1h,
            long_input,long_output,long_read,long_write_5m,long_write_1h
            FROM public AS m JOIN official_claude_context AS p ON p.rowid = (
                SELECT rowid FROM official_claude_context WHERE adapter=m.adapter AND model=m.model
                AND as_of<=? AND source=m.source AND date(as_of,'+0 days')=as_of
                ORDER BY as_of DESC LIMIT 1)"""
        args.append(day)
    try:
        rows = conn.execute(sql, args)
        keys = [c[0] for c in rows.description]
        return [dict(zip(keys, row)) for row in rows]
    except sqlite3.Error:
        # An unavailable feed must not prevent displaying the others or usage.
        return []


def _rates(row, prefix="", writes=()):
    # Preserve decimal text, including sub-cent reads. Do not forward arbitrary
    # strings, the source document, or the serialized Gemini schedule.
    keys = ["input", "output", "cache_read", *("cache_write_" + w for w in writes)]
    result = {}
    for key in keys:
        value = row.get(prefix + key)
        result[key] = value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,12})?", value) else None
    return result


def _model(row, day):
    stamp = row["as_of"]
    context = "short_input" in row
    claude = row["adapter"] == "claude_code"
    item = dict(model=row["model"], source=row["source"], as_of=stamp, status="stale")
    if row.get("periods") is not None:
        period = gemini_prices.period_for(row["periods"], day)
        if period is None:
            item["status"] = "expired"
            return item
        item.update(valid_from=period.get("from"), valid_until=period.get("until"))
        row = period
    if stamp < day and not (item.get("valid_from") or item.get("valid_until")):
        return item

    limit = row.get("short_limit")
    if context or limit is not None:
        if type(limit) is not int or not 0 < limit <= 2**53 - 1:
            item["status"] = "unavailable"
            return item
        item["short_limit"] = limit
        writes = ("30m", "12h") if context else ()
        if claude and context:
            for prefix in ("short_cache_write_", "long_cache_write_"):
                for key, duration in zip(writes, ("5m", "1h")):
                    row[prefix + duration] = row.pop(prefix + key)
            writes = ("5m", "1h")
        item["short"] = _rates(row, "short_" if context else "", writes)
        item["long"] = _rates(row, "long_", writes)
    else:
        item["short"] = _rates(row, writes=("5m", "1h") if claude else ())
    item["status"] = "current"
    return item


def _catalog(conn, day):
    flat = [("codex", model, prices._OPENAI) for model in sorted(prices._GPT, reverse=True)]
    flat.extend(("codex", model, source) for source, model in prices._CODEX.items())
    flat.extend(("claude_code", model, prices._ANTHROPIC) for model in prices._LEGACY_CLAUDE.values())
    tiered = [("codex", model, prices._OPENAI) for model in sorted(prices._TIERED, reverse=True)]
    gemini = [("gemini", model, gemini_prices.SOURCE) for model in gemini_prices.TEXT_MODELS]

    rows = _latest(conn, "official_context_prices", """
        short_limit, short_input, short_output, short_read AS short_cache_read,
        short_write_30m AS short_cache_write_30m, short_write_12h AS short_cache_write_12h,
        long_input, long_output, long_read AS long_cache_read,
        long_write_30m AS long_cache_write_30m, long_write_12h AS long_cache_write_12h""", tiered, day)
    rows += _latest(conn, "official_prices",
                    "input, output, cache_read, cache_write_5m, cache_write_1h", flat, day)
    rows += _latest(conn, "official_gemini_prices", """
        short_limit, input, output, cache_read, long_input, long_output, long_cache_read, periods""", gemini, day)

    # Prefer fresh models in the feed's order. Show the newest available Claude
    # of each family before filling the compact view with older minor versions.
    rank = {model: i for i, (_, model, _) in enumerate(tiered + flat + gemini)}
    groups = {"codex": [], "claude_code": [], "gemini": []}
    newest = {}
    for row in rows:
        key = row["adapter"], row["model"]
        if key not in newest or newest[key]["as_of"] < row["as_of"]:
            newest[key] = row
    for row in sorted(newest.values(), key=lambda r: rank.get(r["model"], -1)):
        groups[row["adapter"]].append(_model(row, day))
    for group in groups.values():
        group.sort(key=lambda item: item["status"] != "current")
    leaders = {}
    for item in groups["claude_code"]:
        if item["status"] == "current":
            leaders.setdefault(item["model"].split("-")[1], item["model"])
    groups["claude_code"].sort(key=lambda item: item["model"] not in leaders.values())
    return dict(day=day, gpt=groups["codex"], claude=groups["claude_code"], gemini=groups["gemini"])


def read(db, day):
    """Use a short-lived read snapshot, like token_usage.overview."""
    if not db.path or db.path == ":memory:":
        return _catalog(db.conn, day)
    try:
        uri = Path(db.path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
            conn.execute("BEGIN")
            return _catalog(conn, day)
    except (OSError, sqlite3.Error):
        return None
