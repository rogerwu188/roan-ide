"""Public, per-event facts only. Reconstruct both prices on the primary."""
import json
import re
from bisect import bisect_right
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext

from server import internal_settlement, official_prices
from server import site_identity as sites, usage_costs

ADAPTERS = {family: adapter for adapter, family in usage_costs.BUCKETS.items()}
EVENT = re.compile("[0-9a-f]{64}")
FIELDS = {"event", "stamp", "used_stamp", "time_key", "day", "kind", "family", "model", "official",
          "proof"}
PUBLIC = FIELDS
BASIS = {"day", "as_of", "source", "model", "tokens", "rates"}
CONTEXT = {"context_tokens", "input_bound", "receipt_context"}
UNIT_FIELDS = CONTEXT | {"unresolved_writes"}
OPTIONAL = UNIT_FIELDS | {"fallback", "effective_day", "units"}
NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,29})(?:\.[0-9]{1,40})?")
INVALID = (ValueError, TypeError, KeyError, ArithmeticError, RecursionError)


def _day(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError
    return parsed


def _amount(value):
    # Decimal.__str__ in internal_events may use scientific notation for small amounts.
    if type(value) is not str or not re.fullmatch(r"[0-9]{1,30}(?:\.[0-9]{1,40})?(?:E-[0-9]{1,2})?", value):
        raise ValueError
    return format(Decimal(value), "f")


def usage_time(owner, item, through):
    """Check the server's event binding independently of the transport batch.
    The old single-clock format cannot attest when a repair was used.
    """
    booked, used = item.get("stamp"), item.get("used_stamp")
    if (type(used) is int and type(booked) is int and 0 < used <= booked <= through < 2**63
            and item.get("time_key") == internal_settlement.time_key(owner, item.get("event"), booked, used)):
        return used


def project(row, *, reader=None, public=False):
    """Never forward the original proof, private model prefix, multiplier or local joins."""
    raw = json.loads(row["proof"], object_pairs_hook=sites._unique)
    if type(raw) is not dict:
        raise ValueError
    if (reader is not None and row["family"] == "claude" and row["kind"] == "task"
            and raw.get("units") == [] and not UNIT_FIELDS & raw.keys() and "fallback" not in raw):
        with localcontext() as ctx:
            ctx.prec = 80
            raw = internal_settlement.recover_nonwrites(reader, row, raw)
    proof = {k: raw[k] for k in BASIS | OPTIONAL if k in raw}
    item = {k: row[k] for k in (PUBLIC if public else FIELDS) - {"proof"}}
    model = item["model"]
    if proof["model"] != model:
        if type(model) is not str or proof["model"] != usage_costs._public_price_name(model):
            raise ValueError
        item["model"] = proof["model"]
    for key in ("official",):
        item[key] = _amount(item[key])
    # The channel rate stays local. Contradictory coverage cannot prove that
    # the multiplier was removed, even if the public totals look plausible.
    with localcontext() as ctx:
        ctx.prec = 80
        factor = Decimal(_amount(raw["multiplier"]))
        covered = Decimal(_amount(row["covered"]))
        if not Decimal("0.1") <= factor <= 5 or Decimal(item["official"]) * factor != covered:
            raise ValueError
    item["proof"] = proof
    _validate(item, public=public)
    return item


def _tier(part, adapter, kind):
    """Only a full request can prove the long tier, including a delayed TTL split."""
    tokens = part["tokens"]
    context = CONTEXT & part.keys()
    inputs = sum(tokens[:7]) - tokens[1]
    if "unresolved_writes" in part:
        # These writes contribute to context only. TTL supplements retain
        # the separate, write-only receipt_context contract below.
        writes = part["unresolved_writes"]
        if (kind != "task" or adapter != "claude_code" or any(tokens[3:])
                or not usage_costs._count(writes) or not writes
                or context not in ({"input_bound"}, {"context_tokens"})):
            raise ValueError
        inputs += writes
    # Missing write rates can change which publication is eligible. Another
    # unit's required TTL must not force this one onto a fallback.
    required = tuple(k for k, n in zip(usage_costs.FIELDS, tokens) if n)
    if not context:
        return None, False, required  # Flat publications only.
    key, = context
    size = part[key]
    if not usage_costs._count(size):
        raise ValueError
    if key == "receipt_context":
        if adapter != "claude_code" or any(tokens[:3]) or not any(tokens[3:5]) or size < inputs:
            raise ValueError
    elif size != inputs:
        raise ValueError
    return size, key != "input_bound", required


def _tiers(proof, adapter, kind):
    if "units" not in proof:
        return {_tier(proof, adapter, kind)}
    units, tokens = proof["units"], proof["tokens"]
    if (type(units) is not list or not units or UNIT_FIELDS & proof.keys()
            or (kind == "api" and len(units) != 1)):
        raise ValueError
    totals = [0] * len(tokens)
    tiers = set()
    for part in units:
        if type(part) is not dict or not part.keys() <= UNIT_FIELDS | {"tokens", "count"}:
            raise ValueError
        values, count = part["tokens"], part["count"]
        if (not usage_costs._count(count) or not count or type(values) is not list or len(values) != len(tokens)
                or not all(map(usage_costs._count, values)) or not any(values)):
            raise ValueError
        tiers.add(_tier(part, adapter, kind))
        for i, value in enumerate(values):
            totals[i] += value * count
    if totals != tokens:
        raise ValueError
    return tiers


def _validate(item, *, public=False):
    fields = PUBLIC if public else FIELDS
    if (type(item) is not dict or item.keys() != fields or not EVENT.fullmatch(item["event"])
            or type(item["stamp"]) is not int or type(item["used_stamp"]) is not int
            or not 0 < item["used_stamp"] <= item["stamp"] < 2**63 or not EVENT.fullmatch(item["time_key"])
            or not NUMBER.fullmatch(item["official"])):
        raise ValueError
    adapter = ADAPTERS[item["family"]]
    proof = item["proof"]
    if (type(proof) is not dict or not BASIS <= proof.keys() <= BASIS | OPTIONAL
            or proof["model"] != item["model"] or not official_prices._source(adapter, item["model"])
            or not isinstance(proof["source"], str)):
        raise ValueError
    sources = {source for _, _, source in official_prices._publications(adapter, item["model"])}
    if adapter == "codex" and item["model"] in official_prices._GPT:
        sources.add("https://openai.com/api/pricing/")
    if proof["source"] not in sources:
        raise ValueError
    booked = datetime.fromtimestamp(item["stamp"] // 10**9, timezone.utc).date()
    metered = datetime.fromtimestamp(item["used_stamp"] // 10**9, timezone.utc).date()
    day, used, observed = _day(item["day"]), _day(proof["day"]), _day(proof["as_of"])
    if (used > metered or max(day, observed) > booked or item["kind"] not in ("task", "api")
            or (item["kind"] == "task" and used > day)
            or (item["kind"] == "api" and (used - day).days not in (0, 1))):
        raise ValueError
    if "fallback" in proof or "effective_day" in proof:
        if proof.get("fallback") is not True or _day(proof["effective_day"]) != booked:
            raise ValueError
    elif observed != used:
        raise ValueError

    rates, tokens = proof["rates"], proof["tokens"]
    if (type(rates) is not dict or not rates.keys() <= set(usage_costs.FIELDS)
            or any(not NUMBER.fullmatch(v) for v in rates.values())
            or type(tokens) is not list or len(tokens) not in (5, 7, 8)
            or (item["kind"] == "task" and len(tokens) != len(usage_costs.FIELDS))
            or (item["kind"] == "api" and adapter != "gemini" and len(tokens) == 8)
            or not all(map(usage_costs._count, tokens)) or not any(tokens)
            or (adapter == "gemini" and (len(tokens) != 8 or any(tokens[3:7])))
            or (adapter == "codex" and (any(tokens[3:5]) or any(tokens[7:])))
            or (adapter == "claude_code" and any(tokens[5:]))):
        raise ValueError
    return adapter, booked.isoformat(), _tiers(proof, adapter, item["kind"])


