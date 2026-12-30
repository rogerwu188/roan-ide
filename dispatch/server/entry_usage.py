"""Durable UTC totals for model-key answers and metered Responses interruptions. No per-request payloads or identifiers."""
import json
from datetime import date
from decimal import Decimal, localcontext

from common.executors import CLOUD_PLATFORMS
from server import entry_vouchers, internal_settlement, run_models, site_reset, usage_costs, usage_finance

REST = "kind='submitter' AND client='program' AND client_type='rest'"
CLOUD = {v: k.lower() for k, v in CLOUD_PLATFORMS.items()}
OFFICIAL_GPT = ("openai", "azure")  # reporting vendors, after model_channels.sold_as
SCHEMA = entry_vouchers.SCHEMA + """
CREATE TABLE IF NOT EXISTS usage_answer_corrections(
    call TEXT PRIMARY KEY, stamp INTEGER NOT NULL, previous TEXT NOT NULL, current TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_worker_attempts(
    call TEXT PRIMARY KEY, bucket TEXT NOT NULL, tokens TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS assist_principals(
    key_id TEXT PRIMARY KEY, member TEXT NOT NULL, project TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS openai_usage_daily(
    day TEXT NOT NULL, key_id TEXT NOT NULL, model TEXT NOT NULL, channel TEXT NOT NULL,
    adapter TEXT NOT NULL, requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
    cache_read INTEGER NOT NULL, cache_write INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    usd TEXT, estimated_usd TEXT,
    PRIMARY KEY(day,key_id,model,channel)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS openai_usage_finance(
    day TEXT, key_id TEXT, model TEXT, channel TEXT, parts TEXT NOT NULL,
    PRIMARY KEY(day,key_id,model,channel)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS openai_usage_reprice(
    day TEXT, key_id TEXT, model TEXT, channel TEXT, adapter TEXT, tokens TEXT, basis TEXT, n INTEGER,
    PRIMARY KEY(day,key_id,model,channel,tokens,basis)) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS settlement_answer_changed AFTER INSERT ON openai_usage_finance
BEGIN
    INSERT INTO internal_dirty_days SELECT owner,NEW.day,1 FROM internal_origin WHERE primary_site=0
        ON CONFLICT(owner,day) DO UPDATE SET version=version+1;
END;
CREATE TRIGGER IF NOT EXISTS settlement_answer_updated AFTER UPDATE OF parts ON openai_usage_finance
WHEN OLD.parts IS NOT NEW.parts
BEGIN
    INSERT INTO internal_dirty_days SELECT owner,NEW.day,1 FROM internal_origin WHERE primary_site=0
        ON CONFLICT(owner,day) DO UPDATE SET version=version+1;
END;
CREATE TRIGGER IF NOT EXISTS openai_usage_forget AFTER DELETE ON openai_usage_daily
BEGIN
    DELETE FROM openai_usage_finance WHERE day=OLD.day AND key_id=OLD.key_id AND model=OLD.model AND channel=OLD.channel;
    DELETE FROM openai_usage_reprice WHERE day=OLD.day AND key_id=OLD.key_id AND model=OLD.model AND channel=OLD.channel;
END;
"""


def channel(adapter, account):
    if account == "subscription" and adapter in usage_costs.BUCKETS:
        return usage_costs.BUCKETS[adapter] + "_subscription"
    if account in CLOUD:
        return CLOUD[account]
    if account == "api":
        return "api"
    if account == "TeamRelay":
        return "relay:TeamRelay"
    if account == "relay" or (account or "").startswith("relay:"):
        return account
    return "unknown"


def direct_channel(vendor, name):
    if vendor == "bedrock":
        return "bedrock"
    if vendor in OFFICIAL_GPT or vendor in ("anthropic", "google"):
        return "api"
    return "relay:" + name


def site_factor(channel, host="", managed_by=None, multiplier=None):
    """Freeze the channel multiplier to remove from posted USD. Zero marks exempt usage."""
    host = (host or "").lower().split(":")[0].rstrip(".")
    if managed_by or host == "relay.example.com" or host.endswith(".relay.example.com"):
        return "0"
    if channel in ("bedrock", "vertex", "foundry", "api", "relay") or channel.startswith("relay:"):
        return str(multiplier or 1)
    return "0"


def worker_usage(adapter, prompt, output, cache):
    """The entry worker's legacy input includes all cache hits and writes, even for Claude."""
    read, write = cache.get("cache_read", 0), cache.get("cache_write", 0)
    if read + write > prompt:
        read = write = 0
    if adapter == "codex":
        long = min(write, cache.get("cache_write_12h", 0))
        return dict(input_tokens=prompt, output_tokens=output, cached_tokens=read,
                    cache_write_30m=write - long, cache_write_12h=long)
    usage = dict(input_tokens=prompt - read - write, output_tokens=output,
                 cache_read_input_tokens=read, cache_creation_input_tokens=write)
    if write and "cache_write_1h" in cache and cache["cache_write_1h"] <= write:
        long = cache["cache_write_1h"]
        usage["cache_creation"] = dict(ephemeral_5m_input_tokens=write - long, ephemeral_1h_input_tokens=long)
    return usage


def daily_parts(row):
    if row["parts"]:
        parts = json.loads(row["parts"])
        if not isinstance(parts, dict):
            raise ValueError("invalid finance parts")
        for part in parts.values():
            if not isinstance(part, dict) or not isinstance(part.get("quotes", []), list):
                raise ValueError("invalid finance line")
            if "usd" in part:
                part["usd"] = Decimal(part["usd"])
        return parts
    counts = [row[k] for k in ("input_tokens", "cache_read", "cache_write", "output_tokens")]
    counts.append(sum(counts))
    parts = {}
    model = row["model"]
    amount = usage_costs.money(row["usd"])
    if amount is not None and model not in ("unknown", "auto") and (amount or not counts[-1]):
        parts["legacy"] = dict(model=model, counts=counts, usd=amount, requests=row["requests"])
    if row["estimated_usd"] is not None or not parts:
        # Old mixed rollups retained no counter split. Never double their tokens.
        parts["gap"] = dict(model=model, counts=[None]*5 if parts else counts, requests=0 if parts else row["requests"],
                            reason="no_model" if model in ("unknown", "auto") else "api")
    return parts


def _add(parts, model, tokens, amount, why, previous, n=1, factor=None, rates=None, origin=None):
    key = "missing:" + why if why else "price:" + (previous or model)
    if origin:
        key = json.dumps([key, origin])
    if factor is not None:
        key = json.dumps([key, factor])
    if rates and not previous:
        # Separate frozen tariffs in the details/CSV. Keep the old key for
        # predecessor prices so reprice can subtract them by original basis.
        key = json.dumps([key, rates], sort_keys=True, separators=(",", ":"))
    part = parts.setdefault(key, dict(model=model, counts=[0]*5, reason=why, priced_as=previous, requests=0))
    if origin:
        part["usage_origin"] = origin
    if factor is not None:
        part["site_factor"] = factor
    part["requests"] += n
    for i, value in enumerate((tokens[0], tokens[2], sum(tokens[3:7]), tokens[1], sum(tokens[:7]))):
        part["counts"][i] += value * n
    if not why:
        part["usd"] = part.get("usd", 0) + amount * n
        if rates and rates not in part.setdefault("quotes", []):
            part["quotes"].append(rates)
    if n < 0:
        # Only reprice subtracts. A missing or contradictory finance line
        # cannot be replaced by a negative balance or silently discarded.
        remaining = [*part["counts"], part.get("usd", 0)]
        if part["requests"] < 0 or min(remaining) < 0 or not part["requests"] and any(remaining):
            raise ValueError("inconsistent pending finance line")
    if not part["requests"]:
        del parts[key]
    return key


def queue_price(db, identity, adapter, tokens, previous, amount, factor=None, *, rate=None, voucher=None, live=True):
    # An empty key identifies a provider channel balance. It is never a public key.
    basis = [previous, str(amount), factor]
    if rate is not None:
        basis.extend([rate, voucher])
    raw, basis = json.dumps(tokens), json.dumps(basis)
    with db.conn.transaction():
        ordinal = db.run("""INSERT INTO openai_usage_reprice VALUES(?,?,?,?,?,?,?,1)
            ON CONFLICT DO UPDATE SET n=n+1 RETURNING n""", *identity, adapter, raw, basis).fetchone()[0]
        if identity[1]:
            return internal_settlement.queue_answer(db.conn, (*identity, raw, basis), adapter, ordinal, live=live)


def _queued_price(conn, cursor, adapter, n):
    day, key, model, channel, raw, basis = cursor
    try:
        tokens, saved = json.loads(raw), json.loads(basis)
    except (ValueError, TypeError, RecursionError):
        return
    if (not usage_costs._count(n) or not n or not isinstance(model, str) or not isinstance(channel, str)
            or not isinstance(tokens, list) or len(tokens) < 3 or not all(map(usage_costs._count, tokens))
            or not isinstance(saved, list) or len(saved) not in (2, 3, 5)):
        return
    previous, old = saved[:2]
    factor = saved[2] if len(saved) >= 3 else None
    rate = receipt = None
    if len(saved) == 5:
        rate, call = saved[3:]
        # Channel balances have their own metering day and no call hash.
        if not isinstance(rate, str) or not rate or (not key and call is not None):
            return
        if key and call is None:
            # A rate-only batch is unambiguous outside direct_channel()'s
            # namespace. Never downgrade a direct call with a lost hash.
            if not channel or channel in ("api", "bedrock", "relay") or channel.startswith("relay:"):
                return
        elif key:
            if adapter != "codex" or n != 1 or not isinstance(call, str) or not call or not any(tokens):
                return
            receipt = entry_vouchers.lookup(conn, call)
            if not entry_vouchers.matches_pending(receipt, cursor[:4], tokens, rate, factor, previous, old):
                return
            if channel == "api" and receipt["vendor"] not in (*OFFICIAL_GPT, "api"):
                return
            day = receipt["day"]
    required = tuple(k for k, v in zip(usage_costs.FIELDS, tokens) if v)
    inputs = sum(tokens) - tokens[1]
    entry = dict(model=model, day=day, tokens=tokens, context_tokens=sum(tokens[:7])-tokens[1])
    if adapter == "codex":
        name, quote = usage_costs._same_model_quote(conn, day, adapter, model, context_tokens=inputs, required=required)
        if name != model:
            entry["price_model"] = name
    else:
        quote = usage_costs._quote(conn, day, adapter, model, context_tokens=inputs, required=required)
    if not quote or not all(k in quote for k in required):
        return
    if rate is not None and any(not Decimal(quote[k]) for k in required):
        return
    entry["quote"] = quote
    return entry, previous, old, factor, rate, receipt


def reprice(conn, stop):
    """Resolve queued tariffs and their vouchers. Normal reports read daily sums."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='openai_usage_reprice'").fetchone():
        return
    cursor = ("",) * 6
    with localcontext() as ctx:
        ctx.prec = 72
        while not stop.is_set():
            rows = conn.execute("""SELECT day,key_id,model,channel,tokens,basis,adapter,n
                FROM openai_usage_reprice WHERE (day,key_id,model,channel,tokens,basis)>(?,?,?,?,?,?)
                ORDER BY day,key_id,model,channel,tokens,basis LIMIT 32""", cursor).fetchall()
            if not rows:
                return
            for day, key, model, channel, raw, basis, adapter, n in rows:
                cursor = (day, key, model, channel, raw, basis)
                priced = _queued_price(conn, cursor, adapter, n)
                if not priced:
                    continue
                entry, previous, old, factor, rate, receipt = priced
                tokens, quote = entry["tokens"], entry["quote"]
                voucher = receipt["call_hash"] if receipt else None
                # Re-read after obtaining the writer, including concurrent completions.
                conn.execute("SAVEPOINT api_price")
                try:
                    changed = conn.execute("""DELETE FROM openai_usage_reprice
                        WHERE (day,key_id,model,channel,tokens,basis)=(?,?,?,?,?,?) AND adapter=? AND n=?""",
                        (*cursor, adapter, n))
                    if not changed.rowcount:
                        continue
                    if "price_model" in entry:
                        # The exact returned ID may have been published while waiting for the writer.
                        if _queued_price(conn, cursor, adapter, n) != priced:
                            raise ValueError("model quote or voucher changed during repricing")
                    elif voucher and entry_vouchers.lookup(conn, voucher) != receipt:
                        raise ValueError("Responses voucher changed during repricing")
                    if key and rate is not None and not voucher and entry_vouchers.has_calls(conn, cursor[:4]):
                        raise ValueError("rate batch conflicts with individual calls")
                    if rate is not None:
                        quote = usage_costs._times(quote, rate)
                    elif not key and (own := conn.execute("SELECT price_rate FROM media_providers WHERE id=?",
                                                        (channel,)).fetchone()):
                        quote = usage_costs._times(quote, own[0])
                    charge = usage_costs._cost(quote, tokens)
                    if not key:
                        row = conn.execute("SELECT usd FROM gateway_confirmed WHERE channel=? AND day=?",
                                           (channel, day)).fetchone()
                        delta = charge - (Decimal(old) if previous else 0)
                        value = Decimal(row[0] if row else 0) + delta * n
                        conn.execute("INSERT OR REPLACE INTO gateway_confirmed VALUES(?,?,?)",
                                     (channel, day, str(value)))
                    else:
                        row = conn.execute("""SELECT parts FROM openai_usage_finance
                            WHERE (day,key_id,model,channel)=(?,?,?,?)""", cursor[:4]).fetchone()

                        def settle(row, count):
                            parts = daily_parts(row)
                            _add(parts, model, tokens, Decimal(old) if previous else None,
                                 None if previous else "no_rate", previous, -count, factor)
                            new_factor = factor if rate is not None or factor in (None, "0") else "1"
                            line = _add(parts, model, tokens, charge, None, None, count, new_factor,
                                        usage_costs.listed_rates({"price_rate": rate}, quote))
                            return json.dumps(parts, default=str), line

                        parts, line = settle(row, n)
                        if voucher:
                            entry_vouchers.resolve(conn, voucher, tokens, quote, rate, charge,
                                                   price_model=entry.get("price_model"))
                        posting = None
                        if not previous:
                            posting = conn.execute("""INSERT INTO usage_late_postings
                                (day,caller,model,channel,adapter,usd,tokens,requests) VALUES(?,?,?,?,?,?,?,?)""",
                                (*cursor[:4], adapter, str(charge*n), sum(tokens[:7])*n, n)).lastrowid
                        hidden = site_reset.reposted(conn, cursor, lambda r, count: settle(r, count)[0],
                                                     charge, sum(tokens[:7]), posting)
                        entry.update(quote=quote, price_rate=rate or "1")
                        call = voucher or entry_vouchers._digest("reprice", cursor, posting, parts)
                        posted = internal_settlement.post_answer(
                            conn, cursor[:4], line, adapter, entry, call, n=n, posting=posting,
                            hidden=hidden, repriced_voucher=bool(voucher), queue=cursor)
                        if rate is not None and not posted:
                            raise ValueError("unverified API settlement")
                        conn.execute("""UPDATE openai_usage_finance SET parts=?
                            WHERE (day,key_id,model,channel)=(?,?,?,?)""", (parts, *cursor[:4]))
                except (ValueError, TypeError, KeyError, IndexError, ArithmeticError, RecursionError):
                    # Inconsistent evidence stays queued without starving other calls.
                    conn.execute("ROLLBACK TO api_price")
                except Exception:
                    conn.execute("ROLLBACK TO api_price")
                    raise
                finally:
                    conn.execute("RELEASE api_price")
            if hasattr(stop, "wait"):
                stop.wait(0.05)


def consistent(usage, total):
    return all(type(usage[k]) is int and usage[k] == expected
               for k, expected in (("total_tokens", total), ("request_count", 1)) if k in usage)


def partial_receipt(usage):
    """Keep measured directions alongside the total when a full receipt failed validation."""
    known = {k: usage[k] for k in ("input_tokens", "output_tokens") if usage_costs._count(usage.get(k))}
    if not any(known.values()):
        return
    # If both directions were supplied, a malformed direction or cache split
    # prevented normalization. Never turn the surviving fields into a quote.
    conflict = "input_tokens" in usage and "output_tokens" in usage
    reads = [source[k] for source in (usage, usage.get("input_tokens_details")) if isinstance(source, dict)
             for k in ("cached_tokens", "cached_input_tokens") if k in source]
    if "input_tokens" in known and reads:
        if all(usage_costs._count(n) and n == reads[0] for n in reads) and reads[0] <= known["input_tokens"]:
            known["cache_read"] = reads[0]
        else:
            conflict = True
    if usage_costs._count(usage.get("total_tokens")):
        known["total_tokens"] = usage["total_tokens"]
    if conflict or not consistent(usage, entry_vouchers.review_total(known)):
        return dict(partial=known, usage_conflict=True)
    return dict(partial=known)


def response_counts(receipt):
    """The gateway's ordinary input excludes reads and both cache-write durations."""
    entry = receipt and receipt[2]
    if not entry or "tokens" not in entry or any(entry.get(k) for k in ("estimated", "usage_conflict", "input_estimate")):
        return
    tokens = entry["tokens"]
    return sum(tokens[:7]) - tokens[1], tokens[1]


def record_attempt(db, rid, adapter, model, channel, usage, attempt):
    """Close one metered worker attempt even if no response reached the caller."""
    if not usage or not adapter:
        return
    inp, out = usage.get("input", 0), usage.get("output", 0)
    if not usage_costs._count(inp) or not usage_costs._count(out) or not inp + out:
        return
    with db.conn.transaction(), localcontext() as ctx:
        ctx.prec = 72
        req = db.one("SELECT at,key_id FROM openai_requests WHERE id=?", rid)
        if not req:
            return
        day = req["at"][:10]
        model = model or "unknown"
        identity = day, req["key_id"], model, channel or "unknown"
        read, write = usage.get("cache_read", 0), usage.get("cache_write", 0)
        if read + write > inp:
            read = write = 0
        vector = [inp-read-write, out, read, 0, 0, 0, 0]
        idx = 3 if adapter == "claude_code" else 5
        long = min(write, usage.get(usage_costs.FIELDS[idx+1], 0))
        vector[idx:idx+2] = [write-long, long]
        call = entry_vouchers._digest("worker", rid, attempt)
        if db.run("INSERT OR IGNORE INTO usage_worker_attempts VALUES(?,?,?)",
                  call, entry_vouchers._digest("bucket", *identity), json.dumps(vector)).rowcount:
            _append(db, identity, adapter, dict(model=model, tokens=vector), None, "api", None, False,
                    None, origin="session", call=call)


def _replace_incomplete(db, identity, call, entry):
    """Replace one attempt in the same transaction as its first complete receipt."""
    prior = db.one("""SELECT reason,details FROM openai_usage_reviews WHERE call_hash=? AND bucket_hash=?""",
                   call, entry_vouchers._digest("bucket", *identity))
    if not prior or not entry_vouchers.valid_basis(entry, identity[0]):
        return False
    data = json.loads(prior["details"])
    if not data or data.keys() - {"total_tokens", "input_tokens", "cache_read", "output_tokens"}:
        return False
    if not all(usage_costs._count(v) for v in data.values()):
        return False
    inp, read, out = (data.get(k, 0) for k in ("input_tokens", "cache_read", "output_tokens"))
    if read > inp:
        return False
    if data.keys() == {"total_tokens"}:
        key = "total_only"
    else:
        key = "partial:" + ("conflict:" if prior["reason"] == "conflict" else "") + ",".join(sorted(data))
    row = db.one("""SELECT parts FROM openai_usage_finance
                    WHERE day=? AND key_id=? AND model=? AND channel=?""", *identity)
    parts = json.loads(row["parts"]) if row else {}
    old = parts.get(key)
    if not old or old["requests"] < 1:
        return False
    previous = [inp-read, read, 0, out, entry_vouchers.review_total(data)]
    for i, n in enumerate(previous):
        if n:
            if (old["counts"][i] or 0) < n:
                return False
            old["counts"][i] -= n
    old["requests"] -= 1
    if not old["requests"]:
        if any(old["counts"]):
            return False
        del parts[key]
    if not db.run("""UPDATE openai_usage_daily SET requests=requests-1, input_tokens=input_tokens-?,
                  cache_read=cache_read-?,output_tokens=output_tokens-?
                  WHERE day=? AND key_id=? AND model=? AND channel=? AND requests>0
                  AND input_tokens>=? AND cache_read>=? AND output_tokens>=?""",
                  inp-read, read, out, *identity, inp-read, read, out).rowcount:
        return False
    db.run("INSERT INTO usage_answer_corrections VALUES(?,?,?,?)", call, internal_settlement.time.time_ns(),
           prior["details"], json.dumps(entry["tokens"]))
    db.run("DELETE FROM openai_usage_reviews WHERE call_hash=?", call)
    db.run("UPDATE openai_usage_finance SET parts=? WHERE day=? AND key_id=? AND model=? AND channel=?",
           json.dumps(parts), *identity)
    return True


def post_gateway(db, rid, reservation, name, entry, *, terminal_error=False):
    """Project a metered call before formatting can fail or discard its usage.

    True claims the invocation, False is a replay. None leaves partial evidence
    to the regular pending-usage path. The caller owns the settlement transaction.
    """
    if not any(entry.get("tokens", ())) and not entry.get("total_only") and not entry.get("partial"):
        return
    if "total_only" in entry or "partial" in entry:
        why, previous = "conflict" if entry.get("usage_conflict") else "api", None
    else:
        why, previous = usage_finance.classify(entry, "codex", entry["quote"])
    row = db.one("SELECT at,key_id,usage_recorded FROM openai_requests WHERE id=?", rid)
    if not row:
        return False
    vendor = entry["vendor"]
    identity = row["at"][:10], row["key_id"], entry["model"], direct_channel(vendor, name)
    factor = entry.get("site_factor")
    call = entry_vouchers._digest("call", rid, reservation)
    replacing = False
    if (reservation is None and row["usage_recorded"]) or entry_vouchers.claimed(db, rid, reservation):
        if why or entry_vouchers.lookup(db.conn, call) or not _replace_incomplete(db, identity, call, entry):
            return False
        replacing = True
    if why and why != "no_rate":
        # A retry has one HTTP status but can have several distinct receipts.
        # Keep an unresolved attempt separate from a paid sibling in either order.
        if not (vendor in OFFICIAL_GPT or terminal_error or row["usage_recorded"] or why in ("api", "conflict")):
            return
        if not entry_vouchers.review(db, rid, identity, entry, why, "reported", reservation=reservation):
            return False
        _append(db, identity, "codex", entry, None, why, None, False, factor, origin="reported", call=call)
        return True
    with localcontext() as ctx:
        ctx.prec = 72
        voucher = entry_vouchers.save(db, rid, identity, vendor, entry, why, previous, factor, reservation=reservation)
        if not voucher:
            return False
        amount = usage_costs._cost(entry["quote"], entry["tokens"])
        estimated = why or entry.get("price_estimated")
        _append(db, identity, "codex", entry, amount, why, previous, estimated, factor, voucher=voucher, live=not replacing)
        if replacing:
            # Retain the original measurement clock but remove the call from
            # the aggregate of still-unsplit requests in this bucket.
            db.run("UPDATE internal_answer_units SET line=? WHERE call=? AND bucket=?",
                   entry_vouchers._digest("replaced", call), call, entry_vouchers._digest("bucket", *identity))
    return True


def metered(db, rid):
    return db.one("SELECT 1 FROM openai_requests WHERE id=? AND metered_tokens IS NOT NULL", rid)


def project_request(db, rid, name, entry, details):
    """Refresh the access record in the same transaction as the invocation.
    Keep the final normalized receipt independent of the request's running sums.
    """
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if "tokens" not in entry or not usage_costs._count(reasoning) or reasoning > entry["tokens"][1]:
        reasoning = None
    request_hash = entry_vouchers._digest("request", rid)
    with localcontext() as ctx:
        ctx.prec = 72
        inp, out, total, usd, paid = entry_vouchers.request_totals(db.conn, request_hash)
    db.run("""UPDATE openai_requests SET platform=?,adapter='codex',usage_receipt=?,estimated=0,
              usage_recorded=1,input_tokens=?,output_tokens=?,metered_tokens=?,metered_hash=?,usd=?,
              reasoning_tokens=CASE WHEN metered_tokens IS NULL THEN ? ELSE reasoning_tokens+? END
              WHERE id=?""", name, json.dumps(entry), inp, out, total, request_hash, usd, reasoning, reasoning, rid)
    return paid


def _basis(db, entry, day):
    """A missing quote can be looked up for a complete normalized Responses receipt.
    Never replace an invalid quote or infer a cache split from a dollar amount.
    """
    if not entry_vouchers.valid_basis(entry, day):
        return False
    if "quote" not in entry:
        if any(entry.get(k) for k in ("price_reference", "price_estimated", "missing_cache", "estimated",
                                      "usage_conflict", "input_estimate", "model_alias")):
            return False
        quote = usage_costs._gateway_quote(db.conn, entry["day"], "codex", entry)
        entry["quote"] = usage_costs._times(quote, entry.get("price_rate"))
    return True


def _retained(db, row):
    """Only the server's normalized single-request evidence. No prompt, result or provider response ID."""
    try:
        entry = json.loads(row["usage_receipt"])
        if (row["adapter"] != "codex" or not row["platform"] or not isinstance(entry, dict)
                or entry.get("vendor") not in ("openai", "azure", "bedrock", "relay")
                or not run_models.MODEL_RE.fullmatch(entry["model"])
                or (date.fromisoformat(entry["day"]) - date.fromisoformat(row["at"][:10])).days not in (0, 1)
                or entry.get("request_count", 1) != 1):
            return
        if "total_only" in entry and usage_costs._count(entry["total_only"]):
            return entry["vendor"], row["platform"], entry, None
        if not _basis(db, entry, row["at"][:10]):
            return
        amount = usage_costs._cost(entry["quote"], entry["tokens"])
        receipt = (entry["vendor"], row["platform"], entry, amount)
        counts = response_counts(receipt)
        if counts and (row["estimated"] or all(row[k] in (None, n)
                for k, n in zip(("input_tokens", "output_tokens"), counts))):
            return receipt
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError, RecursionError):
        return


INTERRUPTED = "r.status IN (499,500,503,504) AND r.usage_receipt IS NOT NULL"


def record_interrupted(db, rid):
    """Join the two arrivals in either order, under the caller's write transaction."""
    row = db.one(f"SELECT * FROM openai_requests r WHERE id=? AND usage_recorded=0 AND {INTERRUPTED}", rid)
    if row:
        _replay(db, row)


def _replay(db, row):
    with localcontext() as ctx:
        ctx.prec = 72
        receipt = _retained(db, row)
        if not receipt:
            return False
        counts = response_counts(receipt)
        if counts and row["estimated"]:
            db.run("""UPDATE openai_requests SET input_tokens=?,output_tokens=?,estimated=0,usd=?
                      WHERE id=? AND usage_recorded=0""", *counts, float(receipt[3]), row["id"])
        record(db, row["id"], row["at"][:10], row["key_id"], "codex", receipt[2]["model"], None,
               *(counts or (None, None)), False, receipt=receipt, live=False)
        return True


def record(db, rid, day, key, adapter, model, source, prompt, output, estimated, *,
           cache=None, receipt=None, saved_usd=None, prepared=None, factor=None, live=True):
    """One daily contribution per request, independent of gateway reservation settlement."""
    if adapter == "codex":
        row = db.one("""SELECT at,adapter,platform,model,worker_id,status,usage_receipt,
                               input_tokens,output_tokens,estimated,usage_recorded
                        FROM openai_requests WHERE id=? AND key_id=? AND substr(at,1,10)=?""", rid, key, day)
        if not row or row["usage_recorded"]:
            return
        if entry_vouchers.recorded(db, rid) or entry_vouchers.reviewed(db, rid):
            db.run("UPDATE openai_requests SET usage_recorded=1 WHERE id=?", rid)
            return
        if row["usage_receipt"] and (stored := _retained(db, row)):
            receipt = stored
            # A retained receipt and the final status may arrive in either
            # order. The later join cannot establish the invocation time.
            live = False
    measured = adapter == "codex" and response_counts(receipt)
    unsplit = receipt and receipt[2] and receipt[2].get("total_only")
    damaged = not measured and prepared and prepared[0] and prepared[0].get("usage_conflict")
    eligible = f"(status=200 OR ({INTERRUPTED}))" if measured or unsplit is not None or damaged else "status=200"
    if not db.run(f"""UPDATE openai_requests AS r SET usage_recorded=1
                      WHERE id=? AND key_id=? AND substr(at,1,10)=? AND {eligible} AND usage_recorded=0""",
                  rid, key, day).rowcount:
        return
    with localcontext() as ctx:
        ctx.prec = 72
        if receipt:
            vendor, name, entry, amount = receipt
            source = direct_channel(vendor, name)
            factor = (entry or {}).get("site_factor", factor)
            if unsplit is not None:
                if unsplit:
                    identity = day, key, entry["model"], source
                    origin = "estimate" if entry.get("estimated") else "reported"
                    if entry_vouchers.review(db, rid, identity, entry, "api", origin):
                        _append(db, identity, adapter, entry, None, "api", None, False, factor, origin=origin,
                                call=entry_vouchers._digest("call", rid, None), live=live)
                return
            if measured:
                # Caller formatting may have fallen back to text length, or retained a
                # rounded USD field. Neither overrides the actual provider counters.
                estimated, saved_usd = False, None
                if not sum(measured):
                    return
            else:
                estimated = estimated or entry is None
        else:
            entry = None
        if prepared and not entry:
            entry, amount = prepared
        elif not entry:
            usage = worker_usage(adapter, prompt, output, cache or {})
            _, entry, amount = usage_costs.gateway_charge(db.conn, day, adapter, model, usage)
        # Use the actual provider model (including alias resolution) and the very same
        # tariff as the task gateway. Cached input is already excluded in entry.tokens.
        # A saved REAL is not the price evidence. Recompute with the verified
        # per-call basis, even if an older formatter also stored a rounded value.
        direct = adapter == "codex" and (receipt is not None or source == "api" and (
            row["platform"] or saved_usd is not None or prepared is not None))
        if adapter == "codex" and not any(entry["tokens"]):
            # A missing counter was historically coalesced to zero by backfill.
            # Preserve an orphaned charge hint without inventing a token count.
            if (direct and not receipt and entry.get("missing_cache") and usage_costs.money(str(saved_usd))
                    and (row["input_tokens"] is None or row["output_tokens"] is None)):
                identity = day, key, entry["model"], source
                origin = "estimate" if estimated else "legacy"
                if entry_vouchers.review(db, rid, identity, entry, "api", origin, saved_usd=saved_usd, row=row):
                    _append(db, identity, adapter, entry, Decimal(str(saved_usd)) if estimated else None,
                            "api", None, True, factor, origin=origin, amount_only=True)
            return
        verified = False
        if direct and not damaged:
            if measured or prepared and not estimated and not entry.get("missing_cache"):
                verified = _basis(db, entry, day) and (
                    bool(measured) or (entry["context_tokens"], entry["tokens"][1]) == (prompt, output))
                if verified:
                    factor = entry.get("site_factor", factor)
                    saved_usd = None
                else:
                    damaged = True
            elif not prepared and not estimated and cache and "cache_read" in cache:
                saved_usd = None
        if damaged:
            why, previous, saved_usd, amount = "conflict", None, None, None
            entry = dict(entry, quote={})
        else:
            why, previous = usage_finance.classify(entry, adapter, entry["quote"])
        if not damaged and (estimated or saved_usd is not None):
            why, previous = "api", None
        elif not damaged and not receipt and not verified:
            cache = cache or {}
            write = cache.get("cache_write", 0)
            if cache.get("cache_read", 0) + write > prompt or any(
                    cache.get(k, 0) > write for k in ("cache_write_1h", "cache_write_12h")):
                why, previous = "conflict", None
            elif "cache_read" not in cache:
                why, previous = "unsplit", None
            elif adapter == "codex" and write and "cache_write_12h" not in cache:
                why, previous = "ttl", None
        usage_estimate = estimated or entry.get("estimated") or entry.get("input_estimate")
        estimated = usage_estimate or entry.get("price_estimated")
        if adapter == "codex" and source == "api" and why:
            estimated = True
        if saved_usd is not None and (not direct or usage_estimate and amount is None):
            # Only use the old estimate when there is no more reliable estimate.
            saved = usage_costs.money(str(saved_usd))
            if saved:
                amount = saved
        identity = day, key, entry["model"], source
        voucher = origin = None
        if direct and why and why != "no_rate":
            origin = "estimate" if usage_estimate else "legacy" if not receipt and not verified else "reported"
            if not entry_vouchers.review(db, rid, identity, entry, why, origin, saved_usd=saved_usd, row=row):
                return
            if not usage_estimate:
                # Neither a remnant from the access log nor a price calculated
                # with a missing split is a verified amount or a usage estimate.
                amount = None
        if direct and why in (None, "no_rate"):
            vendor = receipt[0] if receipt else ("openai" if row["platform"] in ("官方 API", "Official API") else "api")
            if not why:
                amount = usage_costs._cost(entry["quote"], entry["tokens"])
            voucher = entry_vouchers.save(db, rid, identity, vendor, entry, why, previous, factor)
            if not voucher:
                return
        _append(db, identity, adapter, entry, amount, why, previous, estimated, factor, voucher=voucher,
                origin=origin, call=entry_vouchers._digest("call", rid, None), live=live)


def _append(db, identity, adapter, entry, amount, why, previous, estimated, factor, *,
            voucher=None, origin=None, amount_only=False, call=None, live=True):
    prior = db.one("""SELECT * FROM openai_usage_daily LEFT JOIN openai_usage_finance
                      USING(day,key_id,model,channel) WHERE day=? AND key_id=? AND model=? AND channel=?""",
                   *identity) or {}
    parts = daily_parts(prior) if prior else {}
    line = stamp = None
    if amount_only:
        part = parts.setdefault("amount_only:" + origin, dict(model=entry["model"], reason="api",
                                usage_origin=origin, requests=0, counts=[None]*5))
        part["requests"] += 1
        inp = read = write = out = 0
    elif "partial" in entry:
        data = entry["partial"]
        inp, read, out = (data.get(k) for k in ("input_tokens", "cache_read", "output_tokens"))
        total = entry_vouchers.review_total(data)
        if read is not None:
            inp -= read
        # Separate different known fields so neither a later call nor a display
        # reset can turn an absent counter into a measurement of zero.
        key = "partial:" + ("conflict:" if why == "conflict" else "") + ",".join(sorted(data))
        line = key
        counts = [inp, read, None, out, total]
        part = parts.setdefault(key, dict(model=entry["model"], reason=why, usage_origin=origin, requests=0,
                                          counts=[None] * 5))
        part["requests"] += 1
        for i, value in enumerate(counts):
            if value is not None:
                part["counts"][i] = (part["counts"][i] or 0) + value
        # The NOT NULL daily columns are additive subtotals of known fields.
        inp, read, write, out = inp or 0, read or 0, 0, out or 0
    elif "total_only" in entry:
        # Keep the total outside the four known counter columns. Even a short
        # context price cannot establish input vs output vs cache.
        line = "total_only"
        part = parts.setdefault("total_only", dict(model=entry["model"], reason="api", requests=0,
                                                  counts=[None, None, None, None, 0]))
        part["requests"] += 1
        part["counts"][-1] += entry["total_only"]
        inp = read = write = out = 0
    else:
        inp, out, read, *writes = entry["tokens"]
        write = sum(writes)
        line = _add(parts, entry["model"], entry["tokens"], amount, why, previous, factor=factor, origin=origin,
                    rates=usage_costs.listed_rates(entry, entry["quote"]) if adapter == "codex" and not why else None)
        if not why and not previous and not estimated:
            internal_settlement.post_answer(db.conn, identity, line, adapter, entry, voucher or call, live=live)
        if previous or why == "no_rate":
            stamp = queue_price(db, identity, adapter, entry["tokens"], previous, amount, factor,
                                rate=entry.get("price_rate", "1") if voucher else None, voucher=voucher, live=live)
    if line and live and (why or previous) and (voucher or call):
        n = (entry.get("total_only") or (entry_vouchers.review_total(entry["partial"]) if "partial" in entry
             else sum(entry.get("tokens", ())[:7])))
        if n:
            facts = None
            if "tokens" in entry and why not in ("conflict", "unsplit"):
                vector = list(entry["tokens"])
                if why == "ttl":
                    vector = [*vector[:3], 0, 0, 0, 0]
                    vector[3 if adapter == "claude_code" else 5] = sum(entry["tokens"][3:7])
                facts = json.dumps([entry.get("day") or identity[0], entry.get("context_tokens"), vector])
            db.run("""INSERT OR IGNORE INTO internal_answer_units
                SELECT owner,?,?,?,?,?,? FROM internal_origin WHERE primary_site=0""",
                   voucher or call, entry_vouchers._digest("bucket", *identity), entry_vouchers._digest("line", line),
                   stamp or internal_settlement.time.time_ns(), n, facts)
    db.run("INSERT OR REPLACE INTO openai_usage_finance VALUES(?,?,?,?,?)", *identity, json.dumps(parts, default=str))
    if amount is not None:
        # The daily projection still labels a different publication day as an
        # estimate. Its measured counters can independently qualify for settlement.
        column = "estimated_usd" if estimated or entry.get("quote", {}).get("fallback") else "usd"
        prior[column] = format(Decimal(prior.get(column) or 0) + amount, "f")
    db.run("""INSERT INTO openai_usage_daily
              (day,key_id,model,channel,adapter,requests,input_tokens,cache_read,cache_write,
               output_tokens,usd,estimated_usd) VALUES(?,?,?,?,?,1,?,?,?,?,?,?)
              ON CONFLICT(day,key_id,model,channel) DO UPDATE SET
              requests=requests+1, input_tokens=input_tokens+excluded.input_tokens,
              cache_read=cache_read+excluded.cache_read, cache_write=cache_write+excluded.cache_write,
              output_tokens=output_tokens+excluded.output_tokens,
              usd=excluded.usd, estimated_usd=excluded.estimated_usd""",
           *identity, adapter, inp, read, write, out, prior.get("usd"), prior.get("estimated_usd"))


def backfill(db, since, stop=None):
    """Upgrade retained access records in bounded, restartable batches. Never replay settlement."""
    from server import model_channels

    batch = 8
    while stop is None or not stop.is_set():
        rows = db.all(f"""SELECT r.*,m.target,w.host,p.vendor,p.base_url,p.wire FROM openai_requests r
            LEFT JOIN openai_entry_models m ON m.name=r.model
            LEFT JOIN workers w ON w.id=r.worker_id
            LEFT JOIN media_providers p ON p.name=r.platform
            WHERE (r.status=200 OR ({INTERRUPTED})) AND r.usage_recorded=0 AND r.at>=? LIMIT ?""", since, batch)
        for row in rows:
            if row["usage_receipt"]:
                with db.conn.transaction():
                    if _replay(db, row):
                        continue
            model = row["target"] or row["model"] or "unknown"
            adapter = row["adapter"] or ("claude_code" if model.startswith("claude") else "codex")
            model = model.removeprefix("codex/").removeprefix("claude/").removeprefix("gemini/")
            if model == "auto":
                model = "unknown"  # the original auto selection wasn't retained
            name = row["platform"]
            if name:
                vendor = row["vendor"] or {"AWS Bedrock": "bedrock", "官方 API": "openai",
                                           "Official API": "openai"}.get(name)
                if adapter == "codex" and vendor == "azure":
                    vendor = model_channels.sold_as(row)
                source = direct_channel(vendor, name)
            else:
                account = db.token_account(row["host"], adapter) if row["host"] else None
                source = channel(adapter, account or "subscription")
            inp, out = (row[k] if usage_costs._count(row[k]) else 0 for k in ("input_tokens", "output_tokens"))
            if row["usage_receipt"] or (adapter == "codex" and source == "api"):
                # No verified cache split. Keep the old inclusive counters for review,
                # without selecting a tier or assigning an ordinary-input price.
                entry = dict(model=model, tokens=[inp, out, 0, 0, 0], quote={},
                             missing_cache=True, usage_conflict=bool(row["usage_receipt"]))
                amount = None
            else:
                usage = worker_usage(adapter, inp, out, {})
                with localcontext() as ctx:
                    ctx.prec = 72
                    _, entry, amount = usage_costs.gateway_charge(db.conn, row["at"][:10], adapter, model, usage)
            with db.conn.transaction():
                record(db, row["id"], row["at"][:10], row["key_id"], adapter, model, source,
                       inp, out, row["estimated"],
                       saved_usd=row["usd"], prepared=(entry, amount), live=False)
        if len(rows) < batch or (stop is not None and stop.wait(0.01)):
            return


def _verified_response(db, row, model, verified):
    """A pre-upgrade provider export must already be authenticated by the operator.
    Match the *local* request ID, key, UTC day, platform and model. Never accept a
    submitted amount, quote, guessed usage, or the counters of an earlier CLI retry.
    """
    if row["usage_receipt"]:
        saved = _retained(db, row)
        if not saved or not saved[2].get("missing_cache"):
            return saved
    item = verified.get(row["id"])
    day = row["at"][:10]
    if (not isinstance(item, dict) or item.get("day") != day or item.get("key_id") != row["key_id"]
            or item.get("vendor") != "openai" or item.get("platform") != row["platform"]
            or item.get("model") != model or item.get("estimated") or item.get("price_rate", 1) != 1
            or row["platform"] not in ("官方 API", "Official API")
            or (row["model"] or "").removeprefix("codex/") != model):
        return
    usage = item.get("usage")
    if not isinstance(usage, dict) or usage.get("estimated") or usage.get("x_roan_usage") == "estimated":
        return
    counters, entry, amount = usage_costs.gateway_charge(db.conn, day, "codex", model, usage)
    if (entry and consistent(usage, counters[-1])
            and counters[:2] == [row["input_tokens"], row["output_tokens"]]):
        return "openai", row["platform"], entry, amount


def repair_gpt_batch(db, day, key, model, *, verified=None, apply=False):
    """Preview one wholly pending official GPT batch. None means no safe change.

    Optional verified maps local request IDs to independently verified provider
    responses (day, key_id, platform, vendor, model, usage) at the official tariff.
    Apply replaces the pending projection, never replays gateway/budget settlement.
    No startup hook, network lookup, or public write endpoint.
    """
    identity = day, key, model, "api"
    with db.conn.transaction(), localcontext() as ctx:
        ctx.prec = 72
        since = getattr(db.conn, "display_since", None)
        if since and day <= since[:10]:
            return  # cannot attribute a pre-reset batch to the current display window
        daily = db.one("""SELECT * FROM openai_usage_daily LEFT JOIN openai_usage_finance
            USING(day,key_id,model,channel) WHERE (day,key_id,model,channel)=(?,?,?,?)""", *identity)
        if not daily or daily["adapter"] != "codex" or not daily["requests"] or not key:
            return
        old = list(daily_parts(daily).values())
        if (not old or any(p.get("reason") not in ("api", "unsplit") or "usd" in p or p["model"] != model
                           for p in old) or sum(p["requests"] for p in old) != daily["requests"]
                or db.one("SELECT 1 FROM openai_usage_reprice WHERE (day,key_id,model,channel)=(?,?,?,?)", *identity)):
            return
        # Never mix an unmatched partial archive with a possibly pruned access log.
        archived = entry_vouchers.batch(db, identity)
        if archived is None:
            return
        receipts = [(None, call, entry, amount) for call, entry, amount in archived]
        reviews = entry_vouchers.reviews(db, identity)
        if not archived:
            rows = db.all("""SELECT * FROM openai_requests WHERE key_id=? AND at>=? AND at<?
                AND adapter='codex' AND platform IS NOT NULL AND worker_id IS NULL AND usage_recorded=1
                AND status=200 AND (model IN (?,?) OR usage_receipt IS NOT NULL)""",
                key, day, day+"Z", model, "codex/"+model)
            if not rows and verified:
                rows = entry_vouchers.corroborated(reviews, identity, verified)
            for row in rows:
                receipt = _verified_response(db, row, model, verified or {})
                if not receipt:
                    return
                vendor, _, entry, amount = receipt
                if vendor != "openai" or entry["model"] != model:
                    continue
                if not response_counts(receipt) or not sum(entry["tokens"]) or entry_vouchers.recorded(db, row["id"]):
                    return
                receipts.append((row["id"], None, entry, amount))
        if not entry_vouchers.matches(reviews, receipts):
            return
        parts = {}
        exact = estimate = None
        lines = []
        for _, _, entry, amount in receipts:
            why, previous = usage_finance.classify(entry, "codex", entry["quote"])
            if why:
                return
            factor = entry.get("site_factor")
            lines.append(_add(parts, model, entry["tokens"], amount, None, previous, factor=factor,
                              rates=usage_costs.listed_rates(entry, entry["quote"])))
            if previous or entry["quote"].get("fallback"):
                estimate = (estimate or 0) + amount
            else:
                exact = (exact or 0) + amount
        n = sum(p["requests"] for p in parts.values())
        if n != daily["requests"]:
            return
        inp, read, write, out, total = (sum(col) for col in zip(*(p["counts"] for p in parts.values())))
        if (sum(p["counts"][-1] or 0 for p in old) != total or daily["output_tokens"] != out
                or daily["input_tokens"] + daily["cache_read"] + daily["cache_write"] != inp + read + write
                or daily["cache_read"] not in (0, read) or daily["cache_write"] not in (0, write)):
            return
        result = dict(requests=n, tokens=total, confirmed_usd=str((exact or 0) + (estimate or 0)))
        if apply is True:
            db.run("""UPDATE openai_usage_daily SET input_tokens=?,cache_read=?,cache_write=?,usd=?,estimated_usd=?
                WHERE (day,key_id,model,channel)=(?,?,?,?)""",
                inp, read, write, str(exact) if exact else None, str(estimate) if estimate else None, *identity)
            db.run("INSERT OR REPLACE INTO openai_usage_finance VALUES(?,?,?,?,?)", *identity, json.dumps(parts, default=str))
            posting = db.run("""INSERT INTO usage_late_postings(day,caller,model,channel,adapter,usd,tokens,requests)
                             VALUES(?,?,?,?,?,?,?,?)""", *identity, "codex", result["confirmed_usd"], total, n).lastrowid
            for line, (rid, call, entry, amount) in zip(lines, receipts):
                _, previous = usage_finance.classify(entry, "codex", entry["quote"])
                factor = entry.get("site_factor")
                if not call:
                    call = entry_vouchers.save(db, rid, identity, "openai", entry, None, previous, factor)
                internal_settlement.post_answer(db.conn, identity, line, "codex", entry, call, posting=posting)
                if previous:
                    queue_price(db, identity, "codex", entry["tokens"], previous, amount, factor,
                                rate=entry.get("price_rate", "1"), voucher=call, live=False)
            entry_vouchers.resolve_reviews(db, identity)
        return result
