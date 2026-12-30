"""Private accounting evidence for individual direct Responses calls.

Only opaque local joins survive access-log expiration. No provider identifiers,
raw responses, key IDs, channel names, request contents or arbitrary metadata.
The daily projection and any gateway settlement commit with the voucher.
"""
import hashlib
import json
from datetime import date
from decimal import Decimal
from urllib.parse import urlsplit

from server import run_models, usage_costs, usage_finance

SCHEMA = """
CREATE TABLE IF NOT EXISTS openai_usage_vouchers(
    call_hash TEXT PRIMARY KEY, request_hash TEXT NOT NULL, bucket_hash TEXT NOT NULL,
    day TEXT NOT NULL, model TEXT NOT NULL, vendor TEXT NOT NULL, tokens TEXT NOT NULL,
    price_rate TEXT NOT NULL, site_factor TEXT, pricing TEXT, usd TEXT, revised TEXT
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS voucher_request ON openai_usage_vouchers(request_hash);
CREATE INDEX IF NOT EXISTS voucher_bucket ON openai_usage_vouchers(bucket_hash);
CREATE TABLE IF NOT EXISTS openai_usage_reviews(
    call_hash TEXT PRIMARY KEY, request_hash TEXT NOT NULL, bucket_hash TEXT NOT NULL,
    reason TEXT NOT NULL, origin TEXT NOT NULL, details TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS review_request ON openai_usage_reviews(request_hash);
CREATE INDEX IF NOT EXISTS review_bucket ON openai_usage_reviews(bucket_hash);
"""


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def recorded(db, rid):
    return db.one("SELECT 1 FROM openai_usage_vouchers WHERE request_hash=?", _digest("request", rid))


def reviewed(db, rid):
    return db.one("SELECT 1 FROM openai_usage_reviews WHERE request_hash=?", _digest("request", rid))


def claimed(db, rid, reservation):
    # A pre-upgrade single request has no attempt identifier. Only two distinct
    # reservations establish that a retry isn't the same invocation replayed.
    calls = _digest("call", rid, reservation), _digest("call", rid, None)
    return db.one("""SELECT 1 FROM openai_usage_reviews WHERE call_hash IN (?,?)
                     UNION ALL SELECT 1 FROM openai_usage_vouchers WHERE call_hash IN (?,?) LIMIT 1""", *calls, *calls)


def review(db, rid, identity, entry, reason, origin, *, saved_usd=None, reservation=None, row=None):
    """Keep numeric evidence and opaque joins for unresolved calls. Missing cache is not a zero read.
    An old float is a reconciliation hint, never a confirmed bill or a length estimate.
    """
    if "partial" in entry:
        details = entry["partial"]
    elif "total_only" in entry:
        details = dict(total_tokens=entry["total_only"])
    else:
        tokens = entry["tokens"]
        details = dict(input_tokens=sum(tokens[:7]) - tokens[1], output_tokens=tokens[1])
        if not entry.get("missing_cache") and reason not in ("conflict", "ttl", "unsplit") and origin == "reported":
            details["cache_read"] = tokens[2]
            if len(tokens) == 7:
                details.update(cache_write_30m=tokens[5], cache_write_12h=tokens[6])
        # This binding can only corroborate an independently authenticated
        # provider export after expiration. Do not bind guessed counters or aliases.
        if (row and origin in ("legacy", "reported") and reason in ("api", "unsplit") and not row["estimated"]
                and row["adapter"] == "codex" and row["worker_id"] is None and row["status"] == 200
                and entry.get("vendor", "openai") == "openai" and entry.get("price_rate", "1") == "1"
                and row["platform"] in ("官方 API", "Official API")
                and (row["model"] or "").removeprefix("codex/") == identity[2]
                and (row["input_tokens"], row["output_tokens"]) == (details["input_tokens"], details["output_tokens"])):
            details["binding"] = _digest("official", rid, *identity, row["platform"],
                                         row["input_tokens"], row["output_tokens"])
        if row and origin in ("legacy", "estimate") and entry.get("missing_cache"):
            for field in ("input_tokens", "output_tokens"):
                if not usage_costs._count(row[field]):
                    details.pop(field)
    if origin in ("legacy", "estimate") and usage_costs.money(str(saved_usd)) is not None:
        details["saved_usd"] = str(Decimal(str(saved_usd)))
    return db.run("""INSERT INTO openai_usage_reviews VALUES(?,?,?,?,?,?)
                     ON CONFLICT(call_hash) DO NOTHING""",
                  _digest("call", rid, reservation), _digest("request", rid), _digest("bucket", *identity),
                  reason, origin, json.dumps(details, separators=(",", ":"))).rowcount


def reviews(db, identity):
    return db.all("SELECT * FROM openai_usage_reviews WHERE bucket_hash=?", _digest("bucket", *identity))


def review_total(details):
    """Keep any reported remainder undirected. A smaller total cannot erase known usage."""
    known = details.get("input_tokens", 0) + details.get("output_tokens", 0)
    if "input_tokens" in details and "output_tokens" in details:
        return known
    return max(known, details.get("total_tokens", 0))


def request_totals(conn, request_hash):
    """Read only this request's claimed calls under the settlement writer.

    An inclusive input already contains its cached subset. A total without
    directions contributes only to the total. A partial price is not a bill.
    """
    inputs, outputs, paid = [], [], []
    total = 0
    pending = False
    for raw, usd in conn.execute("SELECT tokens,usd FROM openai_usage_vouchers WHERE request_hash=?",
                                 (request_hash,)).fetchall():
        tokens = json.loads(raw)
        total += sum(tokens)
        inputs.append(sum(tokens) - tokens[1])
        outputs.append(tokens[1])
        if usd is None:
            pending = True
        else:
            paid.append(Decimal(usd))
    for (raw,) in conn.execute("SELECT details FROM openai_usage_reviews WHERE request_hash=?",
                               (request_hash,)).fetchall():
        pending = True
        details = json.loads(raw)
        total += review_total(details)
        if "input_tokens" in details:
            inputs.append(details["input_tokens"])
        if "output_tokens" in details:
            outputs.append(details["output_tokens"])
    return (sum(inputs) if inputs else None, sum(outputs) if outputs else None, total,
            float(sum(paid)) if paid and not pending else None, len(paid))


def matches(rows, receipts):
    """Never clear an unrelated review just because aggregate counts coincide."""
    if not rows:
        return True
    expected = {_digest("request", rid) for rid, _, _, _ in receipts if rid is not None}
    return len(rows) == len(expected) and {row["request_hash"] for row in rows} == expected


def corroborated(rows, identity, verified):
    """Rejoin only a complete, single-attempt legacy set. Recheck the original
    local identity, platform and counters before normal provider verification.
    """
    candidates = {_digest("request", rid): rid for rid in verified if isinstance(rid, str)}
    day, key, model, _ = identity
    restored = []
    for row in rows:
        rid = candidates.get(row["request_hash"])
        if not rid or row["origin"] not in ("legacy", "reported") or row["reason"] not in ("api", "unsplit"):
            return []
        try:
            data = json.loads(row["details"])
            platform = verified[rid]["platform"]
            inp, out = data["input_tokens"], data["output_tokens"]
            if (platform not in ("官方 API", "Official API") or not all(map(usage_costs._count, (inp, out)))
                    or data["binding"] != _digest("official", rid, *identity, platform, inp, out)):
                return []
        except (ValueError, KeyError, TypeError, RecursionError):
            return []
        restored.append(dict(id=rid, at=day, key_id=key, model=model, platform=platform,
                             input_tokens=inp, output_tokens=out, usage_receipt=None))
    return restored


def resolve_reviews(db, identity):
    # Only after explicit reconciliation of the entire unposted bucket.
    db.run("DELETE FROM openai_usage_reviews WHERE bucket_hash=?", _digest("bucket", *identity))


def valid_basis(entry, day):
    """Check normalized server evidence, including a frozen quote when present."""
    try:
        evidence = dict(adapter="codex", incomplete=False, entries=[entry])
        if (entry.get("request_count", 1) != 1 or "context_tokens" not in entry
                or (date.fromisoformat(entry["day"]) - date.fromisoformat(day)).days not in (0, 1)
                or not usage_costs._valid_entries(evidence, entry["day"], "codex")):
            return False
        for model in (entry["model"], entry.get("price_model", entry["model"])):
            if not run_models.MODEL_RE.fullmatch(model) or model.lower().startswith(("sk-", "sk_", "ghp_", "github_pat_")):
                return False
        rate = entry.get("price_rate", "1")
        factor = entry.get("site_factor")
        return (isinstance(rate, str) and Decimal("0.1") <= Decimal(rate) <= 5
                and (factor is None or isinstance(factor, str) and Decimal(factor) in (0, Decimal(rate))))
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return False


def _price(tokens, quote, rate, price_model=None, previous=None):
    # Keep the original tariff, including the selected tier and its effective date.
    # Never persist the feed URL (which might contain query parameters).
    rates = {k: format((Decimal(quote[k]) / Decimal(rate)).normalize(), "f")
             for k in usage_costs.FIELDS if k in quote}
    price = dict(rates=rates, as_of=quote["as_of"], source=urlsplit(quote["source"]).hostname,
                 listed_usd=str(usage_costs._cost(rates, tokens)))
    if quote.get("fallback"):
        price["effective_day"] = quote["effective_day"]
    if price_model:
        price["price_model"] = price_model
    if previous:
        price["previous"] = previous
        price["original_usd"] = str(usage_costs._cost(quote, tokens))
    return json.dumps(price, separators=(",", ":"))


def save(db, rid, identity, vendor, entry, why, previous, factor, *, reservation=None):
    """One stable key per upstream invocation, even for identical consecutive bills.
    A pre-upgrade, single-call receipt has no reservation, so use the local request alone.
    """
    call = _digest("call", rid, reservation)
    rate = entry.get("price_rate", "1")
    tokens = entry["tokens"]
    pricing = amount = None
    if not why:
        pricing = _price(tokens, entry["quote"], rate, entry.get("price_model"), previous)
        amount = str(usage_costs._cost(entry["quote"], tokens))
    if db.run("""INSERT INTO openai_usage_vouchers
              (call_hash,request_hash,bucket_hash,day,model,vendor,tokens,price_rate,site_factor,pricing,usd)
              VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(call_hash) DO NOTHING""",
              call, _digest("request", rid), _digest("bucket", *identity), entry["day"], entry["model"],
              vendor, json.dumps(tokens), rate, factor, pricing, amount).rowcount:
        return call


def lookup(conn, call):
    return conn.execute("SELECT * FROM openai_usage_vouchers WHERE call_hash=?", (call,)).fetchone()


def has_calls(conn, identity):
    bucket = _digest("bucket", *identity)
    return conn.execute("""SELECT 1 FROM openai_usage_vouchers WHERE bucket_hash=?
                           UNION ALL SELECT 1 FROM openai_usage_reviews WHERE bucket_hash=? LIMIT 1""",
                        (bucket, bucket)).fetchone() is not None


def matches_pending(row, identity, tokens, rate, factor, previous, old):
    """Bind one unposted call (or its frozen predecessor) to its request bucket."""
    if (not row or row["bucket_hash"] != _digest("bucket", *identity) or row["model"] != identity[2]
            or row["tokens"] != json.dumps(tokens) or row["price_rate"] != rate
            or row["site_factor"] != factor or row["revised"] is not None):
        return False
    if previous is None:
        entry = dict(day=row["day"], model=row["model"], tokens=tokens, context_tokens=sum(tokens)-tokens[1],
                     price_rate=rate, site_factor=factor)
        return row["pricing"] is None and row["usd"] is None and valid_basis(entry, identity[0])
    original = _priced(row, identity)
    if not original:
        return False
    entry, amount = original
    return (entry.get("price_estimated") is True and entry.get("price_model") == previous
            and amount == usage_costs.money(old))


def resolve(conn, call, tokens, quote, rate, amount, *, price_model=None):
    # A predecessor quote remains auditable after the model gets its own price.
    price = _price(tokens, quote, rate, price_model)
    changed = conn.execute("""UPDATE openai_usage_vouchers
        SET revised=CASE WHEN pricing IS NOT NULL THEN ? END, pricing=COALESCE(pricing,?), usd=?
        WHERE call_hash=? AND tokens=? AND price_rate=? AND revised IS NULL""",
        (price, price, str(amount), call, json.dumps(tokens), rate))
    if not changed.rowcount:
        raise ValueError("missing or inconsistent Responses voucher")
    # The short-lived request projection may already have expired. Do not
    # recreate it or change the original receipt when a quote arrives late.
    retained = conn.execute("""SELECT r.metered_hash,r.metered_tokens FROM openai_requests r
        JOIN openai_usage_vouchers v ON v.request_hash=r.metered_hash WHERE v.call_hash=?""", (call,)).fetchone()
    if retained:
        # A damaged or missing sibling cannot supply a request total, but it
        # does not invalidate this independently verified invocation.
        try:
            _, _, total, usd, _ = request_totals(conn, retained[0])
        except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
            return
        if total == retained[1]:
            conn.execute("UPDATE openai_requests SET usd=? WHERE metered_hash=?", (usd, retained[0]))


def _priced(row, identity):
    """Reconstruct the original evidence without consulting a newer tariff."""
    try:
        price = json.loads(row["revised"] or row["pricing"])
        tokens = json.loads(row["tokens"])
        quote = dict(price["rates"], as_of=price["as_of"], source="https://" + price["source"])
        if "effective_day" in price:
            quote.update(fallback=True, effective_day=price["effective_day"])
        quote = usage_costs._validated_quote(quote, row["day"], "codex")
        if not quote or usage_costs._cost(quote, tokens) != Decimal(price["listed_usd"]):
            return
        quote = usage_costs._times(quote, row["price_rate"])
        entry = dict(day=row["day"], model=row["model"], tokens=tokens, context_tokens=sum(tokens)-tokens[1],
                     quote=quote, site_factor=row["site_factor"], price_rate=row["price_rate"])
        if price.get("price_model"):
            entry["price_model"] = price["price_model"]
        if price.get("previous"):
            entry["price_estimated"] = True
        if not valid_basis(entry, identity[0]):
            return
        amount = usage_costs._cost(quote, tokens)
        if (amount != Decimal(row["usd"]) or not amount
                or price.get("previous") and amount != Decimal(price["original_usd"])
                or usage_finance.classify(entry, "codex", quote) != (None, price.get("previous"))):
            return
        return entry, amount
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return


def batch(db, identity):
    """Only for explicit repair of a wholly unposted official bucket, never a report lookup."""
    rows = db.all("SELECT * FROM openai_usage_vouchers WHERE bucket_hash=?", _digest("bucket", *identity))
    receipts = []
    for row in rows:
        if row["vendor"] != "openai" or row["model"] != identity[2] or not row["usd"]:
            return
        receipt = _priced(row, identity)
        if not receipt:
            return
        receipts.append((row["call_hash"], *receipt))
    return receipts
