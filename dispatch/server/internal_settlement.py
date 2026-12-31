"""Append verified increments in the receipt transaction. No public budget reads this journal."""
import json
import time
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, localcontext
from urllib.parse import urlsplit

from server import mirror_storage
from server import site_link_client
from server import entry_vouchers, settlement_cover, site_models, settlement_schedule, site_identity, usage_costs, usage_finance

SCHEMA = """
CREATE TABLE IF NOT EXISTS internal_answer_units(
    owner TEXT, call TEXT, bucket TEXT NOT NULL, line TEXT NOT NULL, stamp INTEGER NOT NULL, tokens INTEGER NOT NULL,
    facts TEXT, PRIMARY KEY(owner,call)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS internal_answer_unit_bucket ON internal_answer_units(owner,bucket,line);
CREATE TABLE IF NOT EXISTS internal_origin(
    id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL, primary_site INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS internal_balance_version(
    owner TEXT PRIMARY KEY, version TEXT NOT NULL, fingerprint TEXT NOT NULL,
    status TEXT, verified_at REAL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS internal_events(
    id INTEGER PRIMARY KEY, owner TEXT NOT NULL, event TEXT NOT NULL, stamp INTEGER NOT NULL,
    day TEXT NOT NULL, family TEXT NOT NULL, model TEXT NOT NULL, task TEXT, part INTEGER,
    bucket TEXT, line TEXT, proof TEXT NOT NULL, covered TEXT NOT NULL, official TEXT NOT NULL,
    revision INTEGER, percent TEXT, settled TEXT, posting INTEGER, hidden_since TEXT,
    used_stamp INTEGER, time_key TEXT,
    UNIQUE(owner,event));
CREATE INDEX IF NOT EXISTS internal_task ON internal_events(owner,task,part) WHERE task IS NOT NULL;
CREATE INDEX IF NOT EXISTS internal_answer ON internal_events(owner,bucket) WHERE bucket IS NOT NULL;
CREATE INDEX IF NOT EXISTS internal_late ON internal_events(owner,posting) WHERE posting IS NOT NULL;
CREATE INDEX IF NOT EXISTS internal_pending ON internal_events(owner,stamp) WHERE settled IS NULL;
CREATE TABLE IF NOT EXISTS internal_usage_events(
    owner TEXT, task TEXT, lease INTEGER, event_id INTEGER, stamp INTEGER NOT NULL, binding TEXT NOT NULL,
    PRIMARY KEY(owner,task,lease,event_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS internal_gateway_usage(
    receipt INTEGER PRIMARY KEY, stamp INTEGER NOT NULL, binding TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS internal_task_usage(
    owner TEXT, task TEXT, part INTEGER, stamp INTEGER NOT NULL, binding TEXT NOT NULL,
    units TEXT,
    PRIMARY KEY(owner,task,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS internal_api_usage(
    batch TEXT, ordinal INTEGER, owner TEXT NOT NULL, stamp INTEGER NOT NULL, binding TEXT NOT NULL,
    PRIMARY KEY(batch,ordinal)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS internal_corrections(
    owner TEXT, event TEXT, revision INTEGER, previous TEXT NOT NULL, current TEXT NOT NULL,
    batch TEXT NOT NULL, PRIMARY KEY(owner,event,revision)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS internal_audit_queue(
    owner TEXT, batch TEXT, PRIMARY KEY(owner,batch)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS internal_progress(
    owner TEXT PRIMARY KEY, replay INTEGER NOT NULL, last_id INTEGER NOT NULL);
CREATE VIEW IF NOT EXISTS internal_priced AS SELECT e.*,
    COALESCE((SELECT c.current FROM internal_corrections c
              WHERE c.owner=e.owner AND c.event=e.event ORDER BY c.revision DESC LIMIT 1), e.settled) AS effective
    FROM internal_events e;
CREATE TABLE IF NOT EXISTS internal_task_balance(
    owner TEXT, task TEXT, part INTEGER, amounts TEXT NOT NULL, PRIMARY KEY(owner,task,part)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS internal_dirty_days(
    owner TEXT, day TEXT, version INTEGER NOT NULL, PRIMARY KEY(owner,day)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS display_base_internal(since TEXT PRIMARY KEY, last_id INTEGER NOT NULL);
"""
MEASURES = ("official_usd", "settlement_usd", "settlement_pending")
digest = entry_vouchers._digest


def install(conn):
    conn.executescript(SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(internal_balance_version)")}
    for name, kind in (("status", "TEXT"), ("verified_at", "REAL")):
        if name not in columns:
            conn.execute(f"ALTER TABLE internal_balance_version ADD COLUMN {name} {kind}")
    # gateway_requests keeps its legacy shape and SQLite can reuse a deleted rowid.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='gateway_requests'").fetchone():
        conn.execute("""CREATE TRIGGER IF NOT EXISTS forget_gateway_time AFTER DELETE ON gateway_requests
            BEGIN DELETE FROM internal_gateway_usage WHERE receipt=OLD.rowid; END""")
    # Legacy bookings may themselves have been repairs. Leave their usage
    # unknown. Never backdate them from the tariff clock or a calendar day.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(internal_events)")}
    for name, kind in (("used_stamp", "INTEGER"), ("time_key", "TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE internal_events ADD COLUMN {name} {kind}")
    if "units" not in {r[1] for r in conn.execute("PRAGMA table_info(internal_task_usage)")}:
        conn.execute("ALTER TABLE internal_task_usage ADD COLUMN units TEXT")


def bind(conn, site):
    conn.execute("DELETE FROM internal_origin")
    if site:
        conn.execute("INSERT INTO internal_origin VALUES(1,?,?)", (site_models.owner(site), site.name == "main"))


def _nonwrite_context(entry):
    """Mirror Meter's inclusive input, without billing a write of unknown duration."""
    tokens, writes = entry["tokens"], entry["unresolved_writes"]
    size = tokens[0] + tokens[2] + writes
    if (not usage_costs._count(writes) or not usage_costs._count(size) or any(tokens[3:])
            or "context_tokens" in entry or "input_bound" in entry):
        raise ValueError
    if "receipt_context" in entry:
        # Only an individual assistant message can establish the long tier.
        if (entry.get("request_count", 1) != 1 or not usage_costs._count(entry["receipt_context"])
                or entry["receipt_context"] != size):
            raise ValueError
        return dict(context_tokens=size)
    return dict(input_bound=size)


def _basis(entry, adapter):
    """Build a stable receipt key, including for subtraction of previously frozen usage."""
    quote = usage_costs._validated_quote(entry.get("quote"), entry["day"], adapter)
    model = entry["model"]
    priced = entry.get("price_model", model)
    if (not quote or entry.get("price_estimated") or entry.get("model_estimate")
            or priced != model and priced != usage_costs._public_price_name(model)
            or usage_finance.classify(entry, adapter, quote) != (None, None)
            or adapter == "gemini" and len(entry["tokens"]) != 8):
        return
    multiplier = Decimal(entry.get("price_rate", "1"))
    if not multiplier.is_finite() or not Decimal("0.1") <= multiplier <= 5:
        return
    rates = {}
    for name in usage_costs.FIELDS:
        if name in quote:
            value = Decimal(quote[name]) / multiplier
            if value.normalize().as_tuple().exponent < -24 or value * multiplier != Decimal(quote[name]):
                return
            rates[name] = format(value.normalize(), "f")
    url = urlsplit(quote["source"])
    # Keep the official publication and the context used to select its tier.
    # Never retain URL parameters or a channel identifier.
    context = {k: entry[k] for k in ("context_tokens", "input_bound") if k in entry}
    source = "https://" + url.hostname + url.path
    if quote.get("fallback"):
        if quote["source"] != source or (adapter != "claude_code" and entry.get("unresolved_writes")):
            return
        if adapter == "claude_code" and entry.get("unresolved_writes"):
            context = _nonwrite_context(entry)
        elif adapter == "claude_code" and not context:
            inputs = sum(entry["tokens"]) - entry["tokens"][1]
            if "receipt_context" in entry:
                # A late TTL split can carry the original full request size
                # while proving only the previously missing writes.
                if any(entry["tokens"][:3]) or entry["receipt_context"] < inputs:
                    return
                context["context_tokens"] = entry["receipt_context"]
            else:
                context["input_bound"] = inputs
        if "context_tokens" in context and entry.get("request_count", 1) != 1:
            return
        context.update(fallback=True, effective_day=quote["effective_day"])
    elif quote["as_of"] != entry["day"]:
        return
    return dict(day=entry["day"], as_of=quote["as_of"], source=source, model=priced,
                multiplier=str(multiplier), rates=rates, **context)


def _matches_quote(conn, adapter, basis, tokens):
    """Prove the complete tariff against the same local publication and tier as the meter."""
    required = tuple(k for k, n in zip(usage_costs.FIELDS, tokens) if n)
    current = usage_costs._quote(conn, basis["day"], adapter, basis["model"], required=required,
                                 context_tokens=basis.get("context_tokens"), input_bound=basis.get("input_bound"))
    if not current or any(current.get(k) != basis.get(k) for k in ("fallback", "effective_day", "as_of", "source")):
        return False
    listed = {k: Decimal(current[k]) for k in usage_costs.FIELDS if k in current}
    return listed == {k: Decimal(v) for k, v in basis["rates"].items()}


def _unit(entry, adapter, width):
    """Preserve the original tier evidence before the journal adds counters."""
    tokens = tuple(entry["tokens"])
    tokens += (0,) * (width - len(tokens))
    context = {k: entry[k] for k in ("context_tokens", "input_bound", "receipt_context") if k in entry}
    single = "context_tokens" in context or "receipt_context" in context
    if entry.get("unresolved_writes") and adapter == "claude_code":
        context = dict(_nonwrite_context(entry), unresolved_writes=entry["unresolved_writes"])
    elif entry.get("unresolved_writes") or (single and entry.get("request_count", 1) != 1):
        return tokens, None
    if adapter == "claude_code" and not context and any(tokens[:3]):
        # Closed turns without individual message receipts prove at most a
        # short tier. A write-only supplement cannot establish this bound.
        context["input_bound"] = sum(tokens[:5]) - tokens[1]
    return tokens, tuple(context.items())


def _proof(basis, tokens, units):
    # Keep the original grouping, event key and amounts independent of relay
    # metadata. Never infer a multiplicity from the final input sum.
    proof = dict(basis, tokens=tokens)
    proof.pop("context_tokens", None)
    proof.pop("input_bound", None)
    parts = [(values, context, n) for (values, context), n in units.items() if n]
    if any(n < 0 or context is None for _, context, n in parts):
        # A component-wise increment need not be a set of whole receipts.
        return dict(proof, units=[])
    if len(parts) == 1:
        values, context, count = parts[0]
        if count == 1 and values == tuple(tokens):
            # Preserve the existing single-receipt wire shape and digest.
            proof.update(context)
            return proof
    proof["units"] = [dict(context, tokens=list(values), count=n) for values, context, n in parts]
    return proof


def _check_writes(entries, pieces):
    """The retained non-write units still carry the original write count after repair."""
    turns, messages, bounds = Counter(), Counter(), Counter()
    supplements = []
    for entry in entries:
        key = entry["day"], entry["model"]
        tokens = entry["tokens"]
        if writes := entry.get("unresolved_writes"):
            if "receipt_context" in entry:
                messages[key, entry["receipt_context"], writes] += 1
            else:
                turns[key] += writes
                bounds[key] = max(bounds[key], tokens[0] + tokens[2] + writes)
        elif "receipt_context" in entry and not any(tokens[:3]):
            supplements.append((key, entry["receipt_context"], sum(tokens[3:5])))
    # A message fixes the full request size. A closed turn can only bound
    # each request it covers, even when there are several identical turns.
    for key, size, writes in supplements:
        if not 0 < writes <= size:
            raise ValueError
        if messages[key, size, writes]:
            messages[key, size, writes] -= 1
        elif size > bounds[key] or writes > turns[key]:
            raise ValueError
        else:
            turns[key] -= writes
    remaining = sum(turns.values()) + sum(writes * n for (_, _, writes), n in messages.items())
    if remaining:
        # If writes are the only gap, even a smaller claim could move a
        # request below the threshold. Other missing calls can leave a larger gap.
        gap = next((p["counts"] for p in pieces if p.get("uncovered")), None)
        if (not gap or (gap[2] or 0) < remaining
                or (gap[0] == gap[1] == gap[3] == 0 and gap[2] != remaining)):
            raise ValueError


def _groups(evidence, pieces):
    groups = {}
    if evidence["adapter"] == "claude_code" and any(e.get("unresolved_writes") for e in evidence["entries"]):
        _check_writes(evidence["entries"], pieces)
    for entry in evidence["entries"]:
        basis = _basis(entry, evidence["adapter"])
        if basis:
            key = (entry["model"], json.dumps(basis, sort_keys=True, separators=(",", ":")))
            counts, units = groups.setdefault(key, ([0]*len(usage_costs.FIELDS), Counter()))
            units[_unit(entry, evidence["adapter"], len(counts))] += 1
            for i, n in enumerate(entry["tokens"]):
                counts[i] += n
    return groups


def task_delta(evidence, pieces, previous):
    """Subtract only proven coverage of the same model, tariff and counters.
    An old posted amount with no verifiable basis is never a new increment.
    """
    if not any("usd" in piece and not piece.get("priced_as") for piece in pieces or ()):
        return []
    try:
        with localcontext() as ctx:
            ctx.prec = 80
            after = _groups(evidence, pieces)
            before = {}
            if previous is not None and previous["amount"] is not None:
                old = dict(previous, pricing="normal")
                prior = json.loads(old["evidence"])
                verified = usage_finance._verified_parts(old, prior)
                if any(p.get("reason") == "conflict" for p in verified) or not prior.get("entries"):
                    return []
                before = _groups(prior, verified)
                if any(k not in after or any(a < b for a,b in zip(after[k][0], counts))
                       for k, (counts, _) in before.items()):
                    return []
            result = []
            for (model, raw), (counts, units) in after.items():
                old, prior_units = before.get((model, raw), ([0]*len(counts), {}))
                delta = [a-b for a,b in zip(counts, old)]
                if any(delta):
                    units.subtract(prior_units)
                    result.append((model, json.loads(raw), delta, counts, units))
            return result
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError):
        return []


def recover_nonwrites(conn, row, proof):
    """Rebuild only a missing unit list, never an event or its booking time."""
    task, part, model = row["task"], row["part"], row["model"]
    saved = conn.execute("""SELECT k.*,u.evidence,u.evidence_key,u.amount,u.reason
        FROM task_tokens k JOIN usage_usd u USING(task_id,part)
        WHERE k.task_id=? AND k.part=? AND k.day=? AND k.adapter='claude_code'""",
        (task, part, row["day"])).fetchone()
    if not saved or saved["amount"] is None:
        raise ValueError
    data = json.loads(saved["evidence"], object_pairs_hook=site_identity._unique)
    pieces = usage_finance._verified_parts(dict(saved, pricing="normal"), data)
    if not any("usd" in p and p["model"] == model and not p.get("priced_as") for p in pieces):
        raise ValueError
    ledger = [saved[k] for k in usage_costs.COUNTERS]
    if saved["evidence_key"] is not None:
        if saved["evidence_key"] != usage_costs._evidence_key(task, part, row["day"], ledger, data):
            raise ValueError
    else:
        # Without a receipt binding only a single closed turn reproducing
        # the entire ledger can establish a bound, never a long request.
        original, = [e for e in data["entries"] if any(e["tokens"][:3])]
        counts = [*original["tokens"][:3], original["unresolved_writes"]]
        if "receipt_context" in original or counts + [sum(counts)] != ledger:
            raise ValueError

    # The original exact-day group can now include the TTL supplement.
    # Require the whole non-write group and its original cumulative event key.
    basis = {k: v for k, v in proof.items() if k not in ("units", "tokens")}
    raw = json.dumps(basis, sort_keys=True, separators=(",", ":"))
    _, units = _groups(data, pieces)[model, raw]
    original = {unit: n for unit, n in units.items() if any(unit[0][:3])}
    if (not any("unresolved_writes" in dict(context) for _, context in original)
            or digest("task", task, part, model, json.loads(raw), proof["tokens"]) != row["event"]):
        raise ValueError
    return _proof(basis, proof["tokens"], original)


def time_key(owner, event, stamp, used_stamp):
    # Bind the two clocks to the same immutable event across projections.
    # As with the batch digest, the pinned Unix peer authenticates the source.
    return digest("usage-time", owner, event, stamp, used_stamp)


def _save(conn, origin, event, stamp, day, adapter, model, basis, tokens, units, *, used_stamp,
          task=None, part=None, bucket=None, line=None, posting=None, hidden_since=None):
    owner, primary = origin
    family = usage_costs.BUCKETS[adapter]
    official = usage_costs._cost(basis["rates"], tokens)
    covered = official * Decimal(basis["multiplier"])
    if official <= 0:
        return
    if type(used_stamp) is not int or not 0 < used_stamp <= stamp:
        used_stamp = None
    binding = time_key(owner, event, stamp, used_stamp) if used_stamp else None
    # The primary is not a selectable mirror. Its own internal books are at par.
    saved = conn.execute("""INSERT INTO internal_events(owner,event,stamp,day,family,model,task,part,bucket,line,
                    proof,covered,official,revision,percent,settled,posting,hidden_since,used_stamp,time_key)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner,event) DO NOTHING""",
                 (owner,event,stamp,day,family,model,task,part,bucket,line,
                  json.dumps(_proof(basis, tokens, units), separators=(",", ":")), str(covered), str(official),
                  None, None, None,
                  posting, hidden_since, used_stamp, binding))
    if saved.rowcount and not primary and mirror_storage.remote_accounting():
        conn.execute("INSERT OR REPLACE INTO internal_dirty_days VALUES(?,?,?)", (owner, day, saved.lastrowid))
    return bool(saved.rowcount)


def _balance(conn, owner, task, part):
    # A compact join for the single-line monthly scan, independent of the rebuildable usage ledger.
    rows = conn.execute("""SELECT covered,official,settled FROM internal_events
                           WHERE owner=? AND task=? AND part=?""", (owner,task,part))
    totals = _sum(rows)
    conn.execute("INSERT OR REPLACE INTO internal_task_balance VALUES(?,?,?,?)",
                 (owner,task,part,json.dumps(totals, default=str, separators=(",", ":"))))


def observe_usage(conn, task, lease, event_id):
    """Called only for original live meter events, never completion recovery."""
    origin = conn.execute("SELECT owner FROM internal_origin").fetchone()
    if origin:
        stamp = site_link_client.accounting_time(time.time_ns())
        fields = origin[0], task, lease, event_id, stamp
        conn.execute("INSERT INTO internal_usage_events VALUES(?,?,?,?,?,?)",
                     (*fields, digest("meter", *fields)))


def observe_gateway(conn, grant, receipt, request):
    """Bind the server clock to this provider receipt, independently of CLI event ids."""
    origin = conn.execute("""SELECT o.owner,e.task_id FROM internal_origin o
        JOIN events e ON e.id=? AND e.kind='leased'""", (grant["lease"],)).fetchone()
    if not origin or grant.get("task_id", origin[1]) != origin[1]:
        return
    stamp = site_link_client.accounting_time(time.time_ns())
    binding = digest("gateway", *origin, grant["adapter"], receipt, stamp, *request)
    conn.execute("INSERT INTO internal_gateway_usage VALUES(?,?,?)", (receipt, stamp, binding))


def _gateway_observations(conn, owner, task, meter):
    # Only the original five-column row can attest to its time. In particular
    # a missing row must not shift equal-sized requests onto a sibling clock.
    ids = [rid for _, rid in meter.observations]
    rows = conn.execute("""SELECT r.rowid,u.stamp,u.binding,r.lease,r.channel,r.platform,r.counters,r.entry
        FROM gateway_requests r JOIN internal_gateway_usage u ON u.receipt=r.rowid
        WHERE r.rowid IN (SELECT value FROM json_each(?)) AND r.lease=?""", (json.dumps(ids), meter.lease))
    stamps = {rid: stamp for rid, stamp, binding, *request in rows
              if type(stamp) is int and binding == digest("gateway", owner, task, meter.adapter, rid, stamp, *request)}
    # A new publication can arrive between otherwise identical calls.
    # Keep each frozen quote separate from the calls still awaiting a price.
    facts = dict(quoted=defaultdict(list), pending=[])
    for entry, rid in meter.observations:
        if any(entry.get(k) for k in ("estimated", "missing_cache", "model_alias", "cache_ttl_estimated")):
            continue
        unit = [entry["day"], entry["model"], list(entry["tokens"]), 0, stamps.get(rid)]
        if entry.get("price_estimated"):
            facts["pending"].append(unit)
        elif publication := (entry.get("quote") or {}).get("as_of"):
            facts["quoted"][publication].append(unit)
    return facts


def _observations(conn, owner, task, meter):
    if hasattr(meter, "platform"):
        return _gateway_observations(conn, owner, task, meter)
    # Meter has already rejected conflicting generations and subtracted
    # replays. The event id links each remaining counter vector to its clock.
    key = owner, task, meter.lease
    rows = conn.execute("""SELECT event_id,stamp,binding FROM internal_usage_events
        WHERE owner=? AND task=? AND lease=?""", key)
    stamps = {eid: stamp for eid, stamp, binding in rows if binding == digest("meter", *key, eid, stamp)}
    return [[e["day"], e["model"], list(e["tokens"]), e.get("unresolved_writes", 0), stamps.get(eid)]
            for e, eid in meter.observations]


def _task_times(conn, owner, task, part, day, adapter, stamp, meter):
    """Bind the original per-unit measurements even before prices are known.
    A previous completion-only binding cannot attest to the individual times.
    """
    identity = owner, task, part
    ledger = conn.execute("""SELECT input_tokens,output_tokens,cache_read,cache_write,tokens
        FROM task_tokens WHERE task_id=? AND part=? AND day=? AND adapter=?""",
        (task, part, day, adapter)).fetchone()
    if not ledger or not usage_costs._count(ledger[4]) or not ledger[4]:
        return
    if meter is not None:
        facts = _observations(conn, owner, task, meter)
        booked = stamp
        raw = json.dumps(facts, separators=(",", ":"))
        binding = digest("task-units", *identity, day, adapter, *ledger, booked, raw)
        if not conn.execute("""INSERT INTO internal_task_usage VALUES(?,?,?,?,?,?)
                ON CONFLICT DO NOTHING""", (*identity, booked, binding, raw)).rowcount:
            return
    else:
        original = conn.execute("""SELECT stamp,binding,units FROM internal_task_usage
            WHERE owner=? AND task=? AND part=?""", identity).fetchone()
        if not original:
            return
        booked, binding, raw = original
        if not raw or binding != digest("task-units", *identity, day, adapter, *ledger, booked, raw):
            return
        facts = json.loads(raw)
    if isinstance(facts, dict):
        if meter is not None:
            return {pub: _index_times(units, booked) for pub, units in facts["quoted"].items()}
        facts = facts["pending"]
    return _index_times(facts, booked)


def _index_times(facts, booked):
    times = defaultdict(list)
    for used_day, model, values, writes, used in facts:
        vector = tuple(values) + (0,) * (len(usage_costs.FIELDS)-len(values))
        if type(used) is not int or not 0 < used <= booked:
            used = None
        times[used_day, model, vector, writes].append(used)
    return times


def _unit_times(times, day, model, unit):
    values, context = unit
    detail = dict(context or ())
    direct = times.get((day, model, values, detail.get("unresolved_writes", 0)))
    if direct or not any(values[3:5]):
        return direct or []
    # TTL can either complete an unpriced request or add only its writes.
    # Multiple identical supplements are interchangeable only if they cover
    # every matching occurrence. Never pick the first or the last candidate.
    writes = sum(values[3:5])
    if any(values[:3]):
        return times.get((day, model, values[:3] + (0,)*(len(values)-3), writes), [])
    size = detail.get("receipt_context")
    if not size:
        return []
    return [stamp for (d, m, counts, pending), stamps in times.items()
            if (d, m) == (day, model) and pending == writes and counts[0]+counts[2]+pending == size
            for stamp in stamps]


def _split_task(times, model, day, tokens, units):
    if not times or any(n < 0 for n in units.values()):
        yield None, tokens, units
        return
    groups = defaultdict(Counter)
    for unit, n in units.items():
        if not n:
            continue
        stamps = _unit_times(times, day, model, unit)
        if len(stamps) == n:
            for stamp in stamps:
                groups[stamp][unit] += 1
        elif n < len(stamps) and len(set(stamps)) == 1:
            groups[stamps[0]][unit] += n
        else:
            groups[None][unit] += n
    for stamp, parts in groups.items():
        totals = [sum(values[i]*n for (values, _), n in parts.items()) for i in range(len(tokens))]
        yield stamp, totals, parts


def post_task(conn, task, part, day, adapter, deltas, postings, *, meter=None):
    if not deltas and meter is None:
        return
    origin = conn.execute("SELECT owner,primary_site FROM internal_origin").fetchone()
    if not origin:
        return
    stamp = site_link_client.accounting_time(time.time_ns())
    times = _task_times(conn, origin[0], task, part, day, adapter, stamp, meter)
    if not deltas:
        return
    with localcontext() as ctx:
        ctx.prec = 80
        for model, basis, tokens, cumulative, units in deltas:
            # Check only new coverage. Changing today's tariff must never
            # remove a frozen receipt from the prior counters subtracted above.
            if basis.get("fallback") and not _matches_quote(conn, adapter, basis, tokens):
                continue
            event = digest("task", task, part, model, basis, cumulative)
            measured = times.get(basis["as_of"]) if times and hasattr(meter, "platform") else times
            for used, counts, parts in _split_task(measured, model, basis["day"], tokens, units):
                share = event if counts == tokens else digest("task-share", event, used)
                _save(conn, origin, share, stamp, day, adapter, model, basis, counts, parts, task=task, part=part,
                      used_stamp=used, posting=postings.get(model))
        _balance(conn, origin[0], task, part)


def queue_answer(conn, cursor, adapter, ordinal, *, live):
    """Keep the public reprice queue aggregated. Its n is the call's position
    under the writer lock, including calls on either side of a display reset.
    """
    batch = digest("api-queue", cursor, adapter)
    if ordinal == 1:
        # A deleted daily bucket may have discarded an older pending batch.
        conn.execute("DELETE FROM internal_api_usage WHERE batch=?", (batch,))
    origin = conn.execute("SELECT owner FROM internal_origin").fetchone()
    if live and origin:
        stamp = site_link_client.accounting_time(time.time_ns())
        binding = digest("api-time", origin[0], batch, ordinal, stamp)
        conn.execute("INSERT INTO internal_api_usage VALUES(?,?,?,?,?)", (batch, ordinal, origin[0], stamp, binding))
        return stamp


def _queued_times(conn, cursor, adapter, owner, n, excluded):
    # Only the reprice CAS winner reaches here. Any missing positions (old
    # queues, historical replay, another deployment) stay explicitly unknown.
    batch = digest("api-queue", cursor, adapter)
    visible, hidden = Counter({None: n-excluded}), Counter({None: excluded})
    rows = conn.execute("""SELECT ordinal,stamp,binding FROM internal_api_usage
        WHERE batch=? AND owner=? ORDER BY ordinal""", (batch, owner))
    for i, stamp, binding in rows:
        if 1 <= i <= n and binding == digest("api-time", owner, batch, i, stamp):
            counts = hidden if i <= excluded else visible
            counts[None] -= 1
            counts[stamp] += 1
    conn.execute("DELETE FROM internal_api_usage WHERE batch=?", (batch,))
    return visible, hidden


def post_answer(conn, identity, key, adapter, entry, call, *, n=1, posting=None, hidden=None,
                repriced_voucher=False, queue=None, live=True):
    # Called only after the existing reservation/request CAS has won.
    if adapter not in usage_costs.BUCKETS or not call:
        return
    with localcontext() as ctx:
        ctx.prec = 80
        try:
            entry = entry.copy()
            if repriced_voucher:
                # Repricing must already have used this call's metering day.
                receipt = conn.execute("""SELECT day FROM openai_usage_vouchers
                    WHERE call_hash=? AND bucket_hash=? AND model=?""",
                    (call, digest("bucket", *identity), identity[2])).fetchone()
                if not receipt or n != 1 or entry["day"] != receipt[0]:
                    return
            if isinstance(entry.get("tokens"), tuple):
                entry["tokens"] = list(entry["tokens"])
            evidence = dict(entries=[entry], adapter=adapter, incomplete=False)
            if (entry["model"] != identity[2] or adapter == "claude_code" and entry.get("unresolved_writes")
                    or (date.fromisoformat(entry["day"]) - date.fromisoformat(identity[0])).days not in (0, 1)
                    or not usage_costs._valid_entries(evidence, entry["day"], adapter)):
                return
            basis = _basis(entry, adapter)
        except (ValueError, KeyError, AttributeError, TypeError, ArithmeticError):
            return
        if not basis:
            return
        if (repriced_voucher or basis.get("fallback")) and not _matches_quote(conn, adapter, basis, entry["tokens"]):
            return
        origin = conn.execute("SELECT owner,primary_site FROM internal_origin").fetchone()
        if not origin:
            return True  # Verified, but this installation has no internal journal.
        stamp = site_link_client.accounting_time(time.time_ns())
        # A reprice can straddle a display reset. Only the visible share enters
        # the current window. Both shares belong to the uncut settlement book.
        excluded, since = hidden or (0, None)
        unit = _unit(entry, adapter, len(entry["tokens"]))
        if queue is not None:
            visible, baseline = _queued_times(conn, queue, adapter, origin[0], n, excluded)
        else:
            original = stamp if live and posting is None and not repriced_voucher else None
            if not live:
                observed = conn.execute("""SELECT stamp FROM internal_answer_units
                    WHERE owner=? AND call=? AND bucket=?""", (origin[0], call, digest("bucket", *identity))).fetchone()
                if observed:
                    original = observed[0]
            visible, baseline = {original: n-excluded}, {original: excluded}
        saved = 0
        for groups, share, cut in ((visible, n-excluded, None), (baseline, excluded, since)):
            kind = "api-cut" if cut and share < n else "api"
            for used_stamp, count in groups.items():
                if count <= 0:
                    continue
                # Retain the original call key for an unsplit share. Only mixed
                # usage times within one share need distinct settlement events.
                event = digest(kind, call) if count == share else digest(kind, call, used_stamp)
                if _save(conn, origin, event, stamp, identity[0], adapter, identity[2],
                         basis, [v*count for v in entry["tokens"]], {unit: count}, bucket=digest("bucket", *identity),
                         line=digest("line", key), posting=posting, hidden_since=cut, used_stamp=used_stamp):
                    saved += count
        return saved == n


def _sum(rows):
    covered = Decimal(0)
    official = settled = None
    pending = False
    for value, price, cost in rows:
        covered += Decimal(value)
        official = (official or 0) + Decimal(price)
        if cost is None:
            pending = True
        else:
            settled = (settled or 0) + Decimal(cost)
    return [covered, official, settled, pending]


def amounts(balance, confirmed, missing=False):
    covered, price, cost, pending = balance or (0, None, None, False)
    result = {}
    if price is not None and confirmed is not None and Decimal(covered) <= confirmed:
        result["official_usd"] = Decimal(price)
        if cost is not None:
            result["settlement_usd"] = Decimal(cost)
    if pending or missing or Decimal(covered) != (confirmed or 0):
        result["settlement_pending"] = 1
    return result


def _reported(rows, review, parts=None):
    for covered, official, settled, stamp, family, day, *_ in rows:
        if review and review.history and (settled is not None or review.terms.get("measure") or 0 < stamp <= review.as_of):
            rule = review.history.at(family, stamp, day)
            settled = rule.charge(official)
            if parts is not None:
                settlement_schedule.add(parts, family, rule.revision, official, settled)
        yield covered, official, settled


def attach(conn, owner, row, *, task=None, part=None, identity=None, keys=None, review=None, adapter=None):
    if not owner:
        return
    if identity:
        window = getattr(conn, "since", None)
        cutoff = 0
        delayed = ()
        if window and identity[0] == window[:10]:
            baseline = conn.execute("SELECT last_id FROM display_base_internal WHERE since=?", (window,)).fetchone()
            # Without a proven boundary, id > NULL admits no events.
            cutoff = baseline[0] if baseline else None
            if baseline:
                delayed = conn.delayed_ids()
        events = conn.execute("""SELECT id,line,covered,official,effective,stamp,family,day,proof FROM internal_priced
            WHERE owner=? AND bucket=? AND id>? AND (? IS NULL OR hidden_since IS NOT ?)""",
            (owner, digest("bucket", *identity), cutoff, window, window))
        records = (event[1:] for event in events if event[0] not in delayed)
    else:
        records = conn.execute("""SELECT model,covered,official,effective,stamp,family,day,proof FROM internal_priced
            WHERE owner=? AND task=? AND part=?""", (owner,task,part))
    attach_records(row, records, adapter, review, identity=identity, keys=keys)


def attach_records(row, records, adapter, review, *, identity=None, keys=None, evidence=None):
    grouped, gaps = {}, []
    # A single legacy daily line covers the whole bucket, including any
    # frozen tariff keys that survived the loss of the per-line breakdown.
    legacy = review and identity and keys == ["legacy"]
    for name, *values in records:
        grouped.setdefault(digest("line", "legacy") if legacy else name, []).append(values)
    for i, piece in enumerate(row["finance_lines"]):
        key = digest("line", keys[i]) if identity else piece["model"]
        balance, events = None, ()
        if piece.get("no_charge"):
            values = dict(official_usd=Decimal(0), settlement_usd=Decimal(0))
        elif piece.get("pending_reason") or piece.get("priced_as") or piece.get("gap"):
            values = dict(settlement_pending=1)
        else:
            parts = {}
            events = grouped.pop(key, ())
            balance = _sum(_reported(events, review, parts))
            values = amounts(balance, piece.get("confirmed_usd"))
            if review and "official_usd" not in values and piece.get("tokens"):
                values["settlement_pending"] = 1   # tokens without a price are never free
            if "settlement_usd" in values:
                for (family, rev), prices in parts.items():
                    settlement_schedule.add(row.setdefault("_slices", {}), family, rev, *prices)
        piece.update(values)
        if review and values.get("settlement_pending"):
            gaps.append((piece, balance, keys[i] if identity else None, events))
        elif review and not piece.get("no_charge"):
            piece["settlement_basis"] = "receipt"
    # Receipts of a model whose only line is still open belong to that line.
    gaps = [(piece, balance, key, events if balance is not None else grouped.pop(
        digest("line", key) if identity else piece["model"], ())) for piece, balance, key, events in gaps]
    if gaps:
        review.project(row, gaps, adapter, identity, evidence)
    for piece in row["finance_lines"]:
        for field in MEASURES:
            if field in piece:
                row[field] = row.get(field, 0) + piece[field]
        if review and (basis := piece.get("settlement_basis")):
            piece["pricing_basis"] = settlement_cover.PRICING_BASES[basis]
            settlement_cover.merge(row.setdefault("settlement_basis", {}), basis, piece.get("tokens"))
    if row.get("settlement_pending"):
        row["settlement_pending"] = 1


def late(conn, owner, posting, amount, review=None):
    window = getattr(conn, "since", None)
    rows = conn.execute("""SELECT covered,official,effective,stamp,family,day FROM internal_priced
                           WHERE owner=? AND posting=? AND (? IS NULL OR hidden_since IS NOT ?)""",
                        (owner, posting, window, window))
    return amounts(_sum(_reported(rows, review)), amount)
