"""Reversible pricing for positive ledger balances with missing billing information.

Only the reconciliation projection uses these assumptions. The meter, session repair
and official price registry must never treat an assumed model as a report.
"""
from decimal import Decimal
from functools import lru_cache

from server import official_prices, token_usage, usage_costs


def default_model(adapter, day):
    if adapter == "claude_code":
        return "claude-opus-5-5" if day < "2026-12-23" else "claude-opus-5-6"
    if adapter == "codex":
        return "gpt-6.3-astra"


def structure(row):
    """Claude counts cache separately. An inclusive prompt points to Codex.
    With no cached subset the two identities are indistinguishable."""
    raw, out, read, write, total = (row[k] for k in usage_costs.COUNTERS)
    cached = (read or 0) + (write or 0)
    if cached > 0 and raw is not None and out is not None:
        if raw + out + cached == total:
            return "claude_code"
        if raw + out == total and cached <= raw:
            return "codex"


def positive(raw):
    if raw is None:
        return None
    value = usage_costs.money(raw)
    return value if value and value > 0 else None


def outstanding(row):
    """A complete reversible quote is already money, even on a retryable receipt."""
    if positive(row["estimated_amount"]):
        return bool(token_usage.parse(row["price_info"]).get("unpriced"))
    return not positive(row["amount"]) or bool(row["incomplete"])


def _weights(row, adapter, basis):
    # Convert inclusive and exclusive prompts to disjoint categories using the
    # authoritative total. Preserve a known output/cache subset on total-only rows.
    raw, out, read, write, total = (row[k] for k in usage_costs.COUNTERS)
    out, read, write = (n if usage_costs._count(n) else 0 for n in (out, read, write))
    if out + read + write > total:
        basis["counter_conflict"] = True
        out = read = write = 0
    if raw is None or row["output_tokens"] is None:
        basis["unsplit"] = True
    counts = [total - out - read - write, out, read, 0, 0, 0, 0]
    if write:
        index = 3 if adapter == "claude_code" else 5
        counts[index] = write
        basis["write_ttl"] = "5m" if index == 3 else "30m"
    return counts


def _remaining(row, adapter, basis):
    """Never charge the entire lease a second time for an unpriced sibling."""
    counts = _weights(row, adapter, basis)
    evidence = token_usage.parse(row["evidence"])
    entries = evidence.get("entries")
    valid = entries and usage_costs._valid_entries(evidence, row["day"], adapter)
    if not positive(row["amount"]) and not positive(row["estimated_amount"]):
        if valid and len(entries) == 1 and sum(entries[0]["tokens"][:7]) == row["tokens"]:
            entry = entries[0]
            basis.pop("write_ttl", None)
            if entry.get("context_tokens"):
                basis["context"] = entry["context_tokens"]
            return entry["tokens"]
        return counts
    if not valid:
        return
    covered = 0
    uncovered = []
    for entry in entries:
        if not any(entry.get(key) for key in ("quote", "standard_estimate", "model_estimate", "input_estimate")):
            uncovered.append(entry)
            continue
        tokens = entry["tokens"]
        covered += sum(tokens[:7])
        for i, n in enumerate(tokens[:7]):
            counts[i] -= n
    if 0 < covered < row["tokens"]:
        basis["remaining"] = row["tokens"] - covered
        if len(uncovered) == 1 and sum(uncovered[0]["tokens"][:7]) == basis["remaining"]:
            entry = uncovered[0]
            if official_prices._source(adapter, entry["model"]):
                basis["uncovered_model"] = entry["model"]
                basis.pop("model_day", None)
            if entry.get("context_tokens"):
                basis["context"] = entry["context_tokens"]
            basis.pop("write_ttl", None)
            return entry["tokens"]
        if min(counts) < 0:
            basis["unsplit"] = True
            return [basis["remaining"], 0, 0]
        return counts


def _tariff(conn, day, adapter, model, context):
    """Use the local snapshot, then a predecessor, then the dated site default.
    Use the estimated context when available."""
    default = default_model(adapter, day)
    for name in dict.fromkeys((model, default)):
        if not name:
            continue
        target = official_prices._series(name)
        for candidate in (name, *official_prices.related_models(conn, adapter, name)):
            if candidate != name and official_prices._series(candidate) > target:
                continue
            quote = usage_costs._quote(conn, day, adapter, candidate, context_tokens=context or 1)
            if quote:
                return candidate, quote, False
    if default:
        # Reuse the gateway's offline reference schedule, never a zero rate.
        family = "opus" if adapter == "claude_code" else "astra"
        name, inp, out, cached, short, long = usage_costs._REFERENCE_RATES[family]
        writes = usage_costs.FIELDS[3:5] if adapter == "claude_code" else usage_costs.FIELDS[5:7]
        return name, dict(input=inp, output=out, cache_read=cached, **dict(zip(writes, (short, long)))), True


class Pricing:
    """Bound caches to one read batch. No recovery or network requests here."""
    def __init__(self, conn):
        self.conn = conn
        self.tariff = lru_cache(maxsize=256)(lambda *args: _tariff(conn, *args))
        self.daily = lru_cache(maxsize=64)(self._daily)

    def _daily(self, day):
        # Only existing priced Claude/GPT settlements. Do not feed this
        # projection's own results back into the mean on subsequent runs.
        dollars = {"claude": Decimal(0), "gpt": Decimal(0)}
        tokens = 0
        for row in self.conn.execute("""SELECT k.adapter,k.tokens,u.amount,u.estimated_amount,
                u.incomplete,u.price_info FROM task_tokens k JOIN usage_usd u USING(task_id,part)
                WHERE k.day=? AND k.tokens>0 AND k.adapter IN ('claude_code','codex')""", (day,)):
            if not outstanding(row):
                dollars[usage_costs.BUCKETS[row["adapter"]]] += (
                    (positive(row["amount"]) or 0) + (positive(row["estimated_amount"]) or 0))
                tokens += row["tokens"]
        return dollars, tokens

    def estimate(self, row, adapter, model, basis):
        if not row["tokens"] or row["tokens"] <= 0 or not outstanding(row):
            return
        counts = _remaining(row, adapter, basis)
        if not counts:
            return  # no verifiable remainder on a partial, keep the gap visible
        day = row["day"]
        if adapter in ("codex", "claude_code") and not basis.get("context") and not basis.get("remaining"):
            evidence = token_usage.parse(row["evidence"])
            n = evidence.get("request_count") or (row["request_count"] if "request_count" in row.keys() else None)
            raw = row["input_tokens"]
            if adapter == "claude_code" and raw is not None:
                raw += (row["cache_read"] or 0) + (row["cache_write"] or 0)
            if average := usage_costs.mean_context(raw, n):
                basis.update(context=average, mean_context=average)
        model = basis.get("uncovered_model", model)
        if adapter and (schedule := self.tariff(day, adapter, model, basis.get("context"))):
            name, rates, reference = schedule
            if adapter == "codex" and not basis.get("context"):
                basis["short"] = True
            quote = {k: v for k, v in rates.items() if k in (*usage_costs.FIELDS, "as_of")}
            for key, n in zip(usage_costs.FIELDS, counts):
                if n and key not in quote:
                    quote[key] = quote["input"]
                    basis["unsplit"] = True
            basis.update(model=model, priced_as=name, quote=quote, reference=reference)
            return usage_costs._cost(quote, counts)
        dollars, tokens = self.daily(day)
        n = sum(counts[:7])
        if not tokens:
            # Empty day: equal blend of the two default schedules for this
            # token mix. This final fallback is explicit in the order detail.
            basis["empty_day"] = True
            dollars = {}
            for provider in ("claude_code", "codex"):
                _, rates, _ = self.tariff(day, provider, default_model(provider, day), None)
                weights = _weights(row, provider, {})
                rates = {**dict.fromkeys(usage_costs.FIELDS, rates["input"]), **rates}
                dollars[usage_costs.BUCKETS[provider]] = usage_costs._cost(rates, weights)
            tokens = 2 * row["tokens"]
        total = sum(dollars.values())
        basis.update(daily=True, claude_share=str(dollars["claude"] / total))
        return total * n / tokens
