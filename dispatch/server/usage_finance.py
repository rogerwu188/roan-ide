"""Financial projection over validated request receipts. No inferred usage or live lookups."""
import json
from decimal import Decimal, localcontext
from functools import lru_cache

from server import usage_costs

REASONS = {
    "no_usage": ("暂无用量", "No usage"),
    "no_model": ("未记录模型", "Model not recorded"),
    "no_context": ("缺少单次请求大小", "Missing per-request input sizes"),
    "unsplit": ("缺少输入、输出或缓存明细", "Missing input, output or cache breakdown"),
    "ttl": ("缺少缓存写入时长", "Missing cache write duration"),
    "no_rate": ("缺少可用单价", "Missing unit price"),
    "conflict": ("记录冲突", "Conflicting records"),
    "bad_time": ("用量时间无效", "Invalid usage timestamp"),
    "unknown_adapter": ("缺少执行器信息", "Missing executor"),
    "media": ("缺少媒体美元单价", "Missing USD rate for media"),
    "api": ("缺少请求用量明细", "Missing request usage details"),
}
CONFLICT = ("evidence_conflict", "usage_mismatch")
COUNTERS = ("input", "cache_read", "cache_write", "output", "tokens")
PREPARING = "preparing"   # receipts not read yet; no amount is shown for the order until they are


def previous(model, name):
    """Legacy price discovery can also suggest a newer model. Only predecessors qualify."""
    if not isinstance(name, str) or not isinstance(model, str):
        return False
    series = getattr(usage_costs.official_prices, "_series", None)
    if not series:
        return False
    current, older = series(model), series(name)
    return bool(current and older and current[0] == older[0] and older[1] < current[1])


def reason(row, evidence):
    if row["reason"] in CONFLICT:
        return "conflict"
    if evidence.get("source") == "receipts" and evidence.get("uncovered") in ("ttl", "no_usage", "no_model"):
        return evidence["uncovered"]
    if evidence.get("source") == "messages" and any(
            e.get("unresolved_writes") for e in evidence.get("entries", []) if isinstance(e, dict)):
        return "ttl"
    if not row["tokens"] or evidence.get("source") == "messages":
        return "no_usage"
    if row["reason"] in ("bad_time", "unknown_adapter", "no_model"):
        return row["reason"]
    if row["adapter"] == "claude_code" and row["cache_write"]:
        return "ttl"
    if evidence.get("unsplit") or row["reason"] == "no_usage" or None in (
            row["input_tokens"], row["output_tokens"], row["cache_read"]):
        return "unsplit"
    if row["reason"] in ("no_rate", "no_context"):
        return row["reason"]
    return "no_model"


def classify(entry, adapter, quote):
    if entry["model"] in ("unknown", "auto", "relay", "teamrelay") or entry.get("model_alias"):
        return "no_model", None
    if entry.get("usage_conflict"):
        return "conflict", None
    if entry.get("missing_cache"):
        return "unsplit", None
    if entry.get("cache_ttl_estimated"):
        return "ttl", None
    if entry.get("input_estimate") or entry.get("estimated"):
        return "unsplit", None
    # An official quote is only frozen once its tier is proven: a flat price, one request, or a turn
    # total inside the short tier. Request sizes matter only where the tier is still open.
    if (entry.get("standard_estimate") or entry.get("mean_context")
            or not ("quote" in entry or "context_tokens" in entry or entry.get("per_request"))):
        return "no_context", None
    if not quote or entry.get("price_reference") or any(
            not quote.get(k) or not Decimal(quote[k]) for k, n in zip(usage_costs.FIELDS, entry["tokens"]) if n):
        return "no_rate", None
    if "quote" in entry and not entry.get("price_estimated"):
        return None, None
    meta = entry.get("model_estimate") or {}
    if not isinstance(meta, dict) or meta.get("model", entry["model"]) != entry["model"]:
        return "conflict", None
    if meta.get("standard_tier"):
        return "no_context", None
    name = meta.get("priced_as") or entry.get("price_model")
    if previous(entry["model"], name):
        return None, name
    return "no_rate", None


def counters(row):
    prompt, read, write, out, total = (row[k] for k in ("input_tokens", "cache_read", "cache_write",
                                                        "output_tokens", "tokens"))
    if row["adapter"] in ("codex", "gemini") and prompt is not None:
        prompt = max(0, prompt - (read or 0) - (write or 0))
    return (prompt, read, write, out, total)


def portions(row, evidence, valid):
    """Partition a lease once. Counter or frozen-charge contradictions invalidate that lease.
    Missing receipts leave only the uncovered remainder for review.
    """
    counts = counters(row)
    unsplit = evidence.get("unsplit")
    default = row.get("reported") or (unsplit.get("model") if isinstance(unsplit, dict) else None)
    if not default and isinstance(evidence.get("result_model"), str):
        default = evidence["result_model"]
    if not isinstance(default, str) or not 0 < len(default) <= 128:
        default = "unknown"

    def gap(code):
        return [dict(model=default, counts=counts, reason=code)]

    if row["pricing"] == "unexecuted":
        return []
    if row["pricing"] == "zero":
        return gap("no_usage")
    if not valid:
        entries = evidence.get("entries")
        if isinstance(entries, list):
            names = {e["model"] for e in entries if isinstance(e, dict) and isinstance(e.get("model"), str)
                     and 0 < len(e["model"]) <= 128}
            if len(names) == 1:
                default = names.pop()
        return gap("conflict" if evidence.get("entries") else reason(row, evidence))
    models = {entry["model"] for entry in evidence["entries"]}
    if len(models) == 1:
        default = next(iter(models))
    if (row["reason"] in CONFLICT or evidence.get("reason") in CONFLICT
            or row["adapter"] in ("codex", "gemini") and row["input_tokens"] is not None
            and row["input_tokens"] < (counts[1] or 0) + (counts[2] or 0)):
        return gap("conflict")
    if row["reason"] == "bad_time":
        return gap("bad_time")
    parts = {}
    remaining = list(counts)
    frozen = Decimal(0)
    for entry in evidence["entries"]:
        model, tokens = entry["model"], entry["tokens"]
        quote = entry.get("quote")
        if quote:
            if any(k not in quote for k, n in zip(usage_costs.FIELDS, tokens) if n):
                return gap("conflict")
            cost = usage_costs._cost(quote, tokens)
            frozen += cost
        else:
            quote = usage_costs._validated_quote(entry.get("model_estimate"), entry["day"], row["adapter"])
        why, borrowed = classify(entry, row["adapter"], quote)
        key = (model, why, borrowed)
        piece = parts.setdefault(key, dict(model=model, counts=[0]*5, reason=why, priced_as=borrowed))
        for i, n in enumerate((tokens[0], tokens[2], sum(tokens[3:7]), tokens[1], sum(tokens[:7]))):
            piece["counts"][i] += n
            if remaining[i] is not None:
                remaining[i] -= n
        if not why:
            piece["usd"] = piece.get("usd", 0) + (cost if "quote" in entry else usage_costs._cost(quote, tokens))
            rates = usage_costs.listed_rates(entry, quote)
            if rates not in piece.setdefault("quotes", []):
                piece["quotes"].append(rates)
    if (any(n is not None and n < 0 for n in remaining)
            or (frozen or row["amount"] is not None) and usage_costs.money(row["amount"]) != frozen
            or (any(remaining) and not evidence.get("incomplete"))):
        return gap("conflict")
    result = list(parts.values())
    if any(remaining) or evidence["incomplete"] and not any(p.get("reason") for p in result):
        code = reason(row, evidence)
        # A partial receipt set is no proof that the remaining calls used the same model.
        if not any(remaining):
            remaining = [None] * 5
        result.append(dict(model="unknown" if code == "no_model" else default, counts=remaining,
                           reason=code, uncovered=True))
    return result


def _verified_parts(row, evidence):
    try:
        valid = usage_costs._valid_entries(evidence, row["day"], row["adapter"])
        return portions(row, evidence, valid)
    except (AttributeError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        return [dict(reason="conflict")]


def _summary(parts):
    """No task identifiers in cached summaries or public groups."""
    amounts = [p["usd"] for p in parts if "usd" in p]
    borrowed = {p["model"]: p["priced_as"] for p in parts if p.get("priced_as")}
    reasons = sorted({p["reason"] for p in parts if p.get("reason")})
    return [str(sum(amounts)) if amounts else None, reasons, borrowed]


def index(conn, task, part, raw, evidence, *, historical=False):
    """Build the small budget projection once outside the grouped reads. Check for concurrent repairs."""
    row = conn.execute("""SELECT k.day,k.adapter,k.input_tokens,k.output_tokens,k.cache_read,k.cache_write,k.tokens,
                          u.amount,u.reason FROM task_tokens k JOIN usage_usd u USING(task_id,part)
                          WHERE task_id=? AND part=? AND u.evidence IS ?""", (task, part, raw)).fetchone()
    if not row:
        return
    fields = ("day", "adapter", "input_tokens", "output_tokens", "cache_read", "cache_write", "tokens",
              "amount", "reason")
    data = dict(zip(fields, row), pricing="normal")
    with localcontext() as ctx:
        ctx.prec = 72
        parts = _verified_parts(data, evidence)
        value = json.dumps(_summary(parts))
    entries = evidence.get("entries")
    needs = usage_costs.needs_requests(evidence) if isinstance(entries, list) else 0
    if (historical and isinstance(entries, list) and len(entries) > 1
            and usage_costs._valid_entries(evidence, data["day"], data["adapter"])):
        # Upgrade pre-compaction leases once. Preserve the old fallback balance for API clients.
        conn.execute("""INSERT INTO usage_cost_summary(task_id,part,projection)
            SELECT task_id,part,? FROM usage_usd WHERE task_id=? AND part=? AND evidence IS ?
            ON CONFLICT(task_id,part) DO UPDATE SET projection=excluded.projection""",
            (usage_costs._compact(evidence), task, part, raw))
    conn.execute("""INSERT OR REPLACE INTO usage_receipt_status(task_id,part,needs_requests,finance)
        SELECT task_id,part,?,? FROM task_tokens k JOIN usage_usd u USING(task_id,part)
        WHERE task_id=? AND part=? AND u.evidence IS ? AND k.day IS ? AND k.adapter IS ? AND k.input_tokens IS ?
        AND k.output_tokens IS ? AND k.cache_read IS ? AND k.cache_write IS ? AND k.tokens IS ?
        AND u.amount IS ? AND u.reason IS ?""", (needs, value, task, part, raw, *row))
    return parts


def posting_values(task, part, previous, parts, posted_at):
    """Prepare journal increments before publication. Only the repair CAS winner may insert them."""
    from server.token_usage import parse

    def balances(pieces):
        amounts, sizes = {}, {}
        for piece in pieces:
            if "usd" in piece:
                model = piece["model"]
                amounts[model] = amounts.get(model, 0) + piece["usd"]
                sizes[model] = sizes.get(model, 0) + piece["counts"][-1]
        return amounts, sizes

    with localcontext() as ctx:
        ctx.prec = 72
        after, sizes = balances(parts)
        if not after:
            return
        old = dict(previous, pricing="normal")
        before, covered = balances(_verified_parts(old, parse(old["evidence"])))
        # An official price replacing an already posted predecessor is a rate change,
        # not new coverage. A partially posted lease contributes only the increment.
        if sum(sizes.values()) <= sum(covered.values()):
            return
        for model, amount in after.items():
            tokens = sizes[model] - covered.get(model, 0)
            delta = amount - before.get(model, 0)
            if tokens > 0 and delta > 0:
                yield (posted_at and posted_at[:10], old["day"], task, part, old["adapter"],
                       model, str(delta), tokens)


def post(conn, records):
    ids = {}
    for record in records:
        ids[record[5]] = conn.execute("""INSERT INTO usage_late_postings
            (posted_day,day,task_id,part,adapter,model,usd,tokens)
            VALUES(COALESCE(?,date('now')),?,?,?,?,?,?,?)""", record).lastrowid
    return ids


def record_posting(conn, task, part, previous, parts, posted_at):
    return post(conn, posting_values(task, part, previous, parts, posted_at))


_saved = lru_cache(maxsize=32768)(json.loads)


class Aggregate:
    """Same projection in the existing scoped SQL scans for budgets and machine/member views."""
    def __init__(self):
        self.amount = None
        self.pending = set()
        self.borrowed = {}
        self.reasons = set()

    def step(self, task, day, adapter, pricing, amount, reason, inp, out, read, write, tokens, raw, cached):
        saved = json.loads(cached) if cached else ()
        if len(saved) == 4:   # the published ledger line already has an amount for every token
            if saved[0] is not None:
                self.amount = (self.amount or 0) + Decimal(saved[0])
            self.borrowed.update(saved[2])
            return
        if pricing == "unexecuted":
            return
        if pricing == "zero":
            self.pending.add(task)
            self.reasons.add("no_usage")
            return
        if cached:
            value, reasons, borrowed = _saved(cached)   # only read
        elif raw == PREPARING:
            value, reasons, borrowed = None, [PREPARING], {}
        else:
            from server.token_usage import parse
            row = dict(day=day, adapter=adapter, pricing=pricing, amount=amount, reason=reason, input_tokens=inp,
                       output_tokens=out, cache_read=read, cache_write=write, tokens=tokens)
            value, reasons, borrowed = _summary(_verified_parts(row, parse(raw)))
        if reasons:
            self.pending.add(task)
            self.reasons.update(reasons)
        if value is not None:
            self.amount = (self.amount or 0) + Decimal(value)
        self.borrowed.update(borrowed)

    def finalize(self):
        return json.dumps([str(self.amount) if self.amount is not None else None, list(self.pending),
                           self.borrowed, sorted(self.reasons)])
