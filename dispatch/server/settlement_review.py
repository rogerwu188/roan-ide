"""Read-only evidence for mirror reconciliation and the uncut upstream summary."""
import json
from datetime import datetime
from decimal import Decimal
from functools import cached_property
from urllib.parse import urlsplit

from server import entry_usage, entry_vouchers, internal_settlement, settlement_cover, settlement_schedule
from server import site_identity
from server import token_usage, usage_costs, usage_finance, usage_lines

INVALID = (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError)


def for_display(conn, query):
    owner = query.internal_owner
    if not owner or not conn.execute(
            "SELECT 1 FROM internal_origin WHERE owner=? AND primary_site=0", (owner,)).fetchone():
        return
    return Review(conn, owner, query.settlement[1], query.settlement_as_of)


def reasons(row, *codes):
    if codes:
        row["settlement_reasons"] = sorted(set(row.get("settlement_reasons", ())).union(codes))


RATE_REASONS = {"rate_history", "booking_time"}
MEASURED_REASONS = {"no_rate", "no_context", "api", "ttl"}


def add_review(target, code, count, tokens):
    counts = target.setdefault("review", {}).setdefault(code, [0, 0])
    counts[0] += count
    counts[1] = None if tokens is None or counts[1] is None else counts[1] + tokens


def collect(target, row):
    """Count a pending portion once, without including its posted siblings."""
    if "review" in row:
        for code, (count, tokens) in row["review"].items():
            add_review(target, code, count, tokens)
        return
    for piece in row.get("finance_lines", ()):
        codes = piece.get("settlement_reasons")
        if not codes:
            continue
        code = next((c for c in codes if c not in RATE_REASONS), codes[0])
        add_review(target, code, piece.get("review_requests", piece.get("requests", 1)),
                   piece.get("review_tokens", piece.get("tokens")))


def _listed(conn, adapter, entry):
    # Use the unrounded frozen tariff, never the display quote or the budget.
    basis = internal_settlement._basis(entry, adapter)
    if not basis:
        return
    factor = entry.get("site_factor")
    if factor is not None and Decimal(factor) not in (0, Decimal(basis["multiplier"])):
        return
    if basis.get("fallback") and not internal_settlement._matches_quote(conn, adapter, basis, entry["tokens"]):
        return
    return usage_costs._cost(basis["rates"], entry["tokens"])


def _task_price(conn, raw, adapter, day, piece):
    evidence = json.loads(raw)
    if not usage_costs._valid_entries(evidence, day, adapter):
        return
    paid = listed = Decimal(0)
    missing = None
    counts = [0] * 5
    for entry in evidence["entries"]:
        if entry["model"] != piece["model"]:
            continue
        quote = entry.get("quote")
        if not quote or usage_finance.classify(entry, adapter, quote) != (None, None):
            continue
        try:
            price = _listed(conn, adapter, entry)
        except INVALID:
            price = None
        tokens = entry["tokens"]
        paid += usage_costs._cost(quote, tokens)
        if price is not None:
            listed += price
        elif missing is None:
            missing = [0] * 5
        for i, n in enumerate((tokens[0], tokens[2], sum(tokens[3:7]), tokens[1], sum(tokens[:7]))):
            counts[i] += n
            if price is None:
                missing[i] += n
    if paid == piece["confirmed_usd"] and counts == [piece[k] for k in usage_lines.COUNTERS]:
        return listed, missing


def _voucher(conn, row, identity):
    price = json.loads(row["revised"] or row["pricing"])
    tokens = json.loads(row["tokens"])
    priced = price.get("price_model", row["model"])
    if (price.get("previous") or row["model"] != identity[2]
            or priced != row["model"] and priced != usage_costs._public_price_name(row["model"])):
        return
    quote = dict(price["rates"], as_of=price["as_of"], source="https://" + price["source"])
    context = sum(tokens) - tokens[1]
    if "effective_day" in price:
        # Vouchers retain the host only. Require the dated local publication
        # and the actual per-call tier before restoring its canonical path.
        required = tuple(k for k, n in zip(usage_costs.FIELDS, tokens) if n)
        current = usage_costs._quote(conn, row["day"], "codex", priced,
                                     context_tokens=context, required=required)
        if not current or urlsplit(current["source"]).hostname != price["source"]:
            return
        quote.update(source=current["source"], fallback=True, effective_day=price["effective_day"])
    entry = dict(model=row["model"], day=row["day"], tokens=tokens, context_tokens=context,
                 price_rate=row["price_rate"], site_factor=row["site_factor"],
                 price_model=priced,
                 quote=usage_costs._times(quote, row["price_rate"]))
    if not entry_vouchers.valid_basis(entry, identity[0]):
        return
    listed = _listed(conn, "codex", entry)
    paid = usage_costs._cost(entry["quote"], tokens)
    if not listed or listed != Decimal(price["listed_usd"]) or paid != Decimal(row["usd"]):
        return
    return entry, paid, listed


# Keep the normal covering-index scan. Only selected gaps need the compact
# receipt, or the original when a dated fallback requires each request size.
_EVIDENCE = """CASE WHEN c.projection IS NOT NULL AND instr(c.projection,'"fallback"')=0
                     THEN c.projection ELSE (SELECT evidence FROM usage_usd u
                         WHERE u.task_id=l.task_id AND u.part=l.part) END"""
_JOIN = "LEFT JOIN usage_cost_summary c ON c.task_id=l.task_id AND c.part=l.part"


class Review:
    def __init__(self, conn, owner, terms, as_of):
        self.conn, self.owner, self.terms, self.as_of = conn, owner, terms, as_of
        self.detail = False
        self._sources = {}
        self.tariffs = settlement_cover.Tariffs(conn)

    @cached_property
    def history(self):
        if self.terms.get("measure"):
            from server.site_amounts import Measurements
            return Measurements()
    def daily_rate(self, day, family, task=None):
        start = settlement_schedule.midnight(day)
        if not self.history or family not in site_identity.DEFAULTS or not 0 <= start <= self.as_of:
            return
        stamp = self.finished(task) if task else None
        if stamp is None or not start <= stamp < start + settlement_schedule.DAY:
            stamp = start
        return self.history.at(family, stamp, day)

    def finished(self, task):
        row = self.conn.execute("SELECT finished_at FROM main.tasks WHERE id=?", (task,)).fetchone()
        if not row and token_usage.has_deleted_usage(self.conn):
            row = self.conn.execute("SELECT finished_at FROM deleted_usage WHERE id=?", (task,)).fetchone()
        return settlement_cover.nanoseconds(row[0]) if row else None

    @cached_property
    def single_owner(self):
        # A legacy receipt without an owner cannot cross a deployment change.
        return not any(self.conn.execute(f"SELECT 1 FROM internal_events WHERE owner{op}? LIMIT 1",
                                        (self.owner,)).fetchone() for op in ("<", ">"))

    def task_price(self, row, piece, adapter, evidence):
        if evidence is not None:
            return _task_price(self.conn, evidence, adapter, row["day"], piece)
        record = self.conn.execute(f"""SELECT {_EVIDENCE} FROM usage_ledger l {_JOIN}
            WHERE l.task_id=? AND l.part=?""", (row["task_id"], row["part"])).fetchone()
        if record:
            return _task_price(self.conn, record[0], adapter, row["day"], piece)

    def recorded_price(self, row, piece, adapter):
        """Reprice the same units as the channel, without adopting its prices or multiplier.

        The compact projection groups equal channel rates and drops context sizes.
        Only reopen the original task record after receipt recovery failed.
        """
        if not row.get("task_id") or not piece.get("tokens") or adapter not in usage_costs.BUCKETS:
            return
        record = self.conn.execute("SELECT evidence FROM usage_usd WHERE task_id=? AND part=?",
                                   (row["task_id"], row["part"])).fetchone()
        if not record:
            return
        try:
            data = token_usage.parse(record[0])
            if not usage_costs._valid_entries(data, row["day"], adapter):
                return
            counts = [0] * 5
            official = paid = Decimal(0)
            group = piece.get("unposted_code") or piece.get("gap"), piece.get("priced_as")
            name = piece.get("gap_model") or piece["model"]
            for entry in data["entries"]:
                if entry["model"] != name:
                    continue
                day, vector = entry["day"], entry["tokens"]
                quote = entry.get("quote") or usage_costs._validated_quote(entry.get("model_estimate"), day, adapter)
                if usage_finance.classify(entry, adapter, quote) != group:
                    continue
                split = vector[0], vector[2], sum(vector[3:7]), vector[1], sum(vector[:7])
                counts = [a + b for a, b in zip(counts, split)]
                if group[0] is None:
                    paid += usage_costs._cost(quote, vector)
                # An independently verified sibling keeps its frozen list price.
                try:
                    listed = _listed(self.conn, adapter, entry) if group == (None, None) else None
                except INVALID:
                    listed = None
                if listed is not None:
                    official += listed
                    continue
                model = piece.get("priced_as") or usage_costs._public_price_name(entry["model"])
                context = None
                if (entry.get("request_count", 1) == 1 and not entry.get("mean_context")
                        and not entry.get("standard_estimate")):
                    context = entry.get("context_tokens", entry.get("receipt_context"))
                if entry.get("cache_ttl_estimated"):
                    vector = list(vector)
                    start = 3 if adapter == "claude_code" else 5
                    vector[start:start+2] = [split[2], 0]
                official += self.tariffs.vector_price(day, adapter, model, vector, context)
            if counts != [piece.get(k) for k in usage_lines.COUNTERS]:
                return
            if group[0] is None and paid != piece.get("confirmed_usd"):
                return
            return official
        except INVALID:
            return

    def vouchers(self, identity, boundary):
        # A request's start identifies the display window, never the booking
        # rate. Retained opaque joins also exclude late attempts of old calls.
        parts, listed, booked = {}, {}, {}
        bucket = entry_vouchers._digest("bucket", *identity)
        events = {r[0] for r in self.conn.execute(
            "SELECT event FROM internal_events WHERE owner=? AND bucket=?", (self.owner, bucket))}
        cutoff = datetime.fromisoformat(boundary[:-1]) if boundary else None
        for record in self.conn.execute("""SELECT v.*,r.id request_id,r.at,b.request_hash hidden
                FROM openai_usage_vouchers v
                LEFT JOIN main.openai_requests r ON r.metered_hash=v.request_hash AND ?
                LEFT JOIN display_base_internal_requests b ON b.since=? AND b.request_hash=v.request_hash
                WHERE v.bucket_hash=? AND v.usd IS NOT NULL""", (bool(boundary or self.detail), boundary, bucket)):
            try:
                if cutoff:
                    at = record["at"]
                    if (record["hidden"] or not at or not at.endswith("Z") or at[:10] != identity[0]
                            or datetime.fromisoformat(at[:-1]) < cutoff):
                        continue
                item = _voucher(self.conn, record, identity)
                if item:
                    entry, amount, price = item
                    key = entry_usage._add(parts, entry["model"], entry["tokens"], amount, None, None,
                                           factor=entry["site_factor"],
                                           rates=usage_costs.listed_rates(entry, entry["quote"]))
                    listed[key] = listed.get(key, 0) + price
                    if events and entry_vouchers._digest("api", record["call_hash"]) in events:
                        old = booked.setdefault(key, [0, 0, 0])
                        old[0] += price
                        old[1] += sum(entry["tokens"][:7])
                        old[2] += 1
                    elif self.detail and record["request_id"]:
                        parts[key].setdefault("calls", []).append(dict(
                            request_id=record["request_id"], at=record["at"], tokens=sum(entry["tokens"][:7])))
            except INVALID:
                continue
        return parts, listed, booked

    def unposted_calls(self, identity, piece):
        # Identify calls only in the local administrator's filtered ledger.
        # Expired logs or an ambiguous rollup leave the verified group intact.
        calls = []
        rows = self.conn.execute("""SELECT r.id,r.at,v.details FROM openai_usage_reviews v
            JOIN openai_requests r ON r.metered_hash=v.request_hash
            WHERE v.bucket_hash=? AND v.reason=? ORDER BY r.at,r.id,v.call_hash""",
            (entry_vouchers._digest("bucket", *identity), piece.get("unposted_code") or piece["gap"]))
        try:
            for rid, at, raw in rows:
                tokens = entry_vouchers.review_total(json.loads(raw))
                if type(tokens) is not int or tokens <= 0:
                    return
                calls.append(dict(request_id=rid, at=at, tokens=tokens))
        except INVALID:
            return
        if len(calls) == piece["requests"] and sum(c["tokens"] for c in calls) == piece["tokens"]:
            piece["review_calls"] = calls

    def measured_price(self, day, adapter, piece, known=None, listed=None):
        """Only a dated, same-model tariff can price an uncovered measured split.
        A daily total bounds each prompt, it is not itself one long prompt.
        """
        model = piece["model"]
        if (adapter not in usage_costs.BUCKETS or model in (None, "", "unknown", "auto", "relay", "teamrelay")
                or piece.get("usage_origin") in ("estimate", "legacy")
                or (piece.get("unposted_code") or piece.get("gap") or "api") not in MEASURED_REASONS):
            return
        counts = [piece.get(k) for k in usage_lines.COUNTERS]
        if not all(usage_costs._count(n) for n in counts) or not counts[-1] or sum(counts[:4]) != counts[-1]:
            return
        inp, read, write, out, _ = counts
        inputs = inp + read + write
        context = dict(context_tokens=inputs) if piece.get("requests") == 1 else dict(input_bound=inputs)
        required = tuple(k for k, n in zip(("input", "cache_read", "output"), (inp, read, out)) if n)
        for name in dict.fromkeys((model, usage_costs._public_price_name(model))):
            quote = usage_costs._quote(self.conn, day, adapter, name, **context, required=required)
            if quote and quote.get("effective_day", quote["as_of"]) == day:
                break
        else:
            return
        # A combined write count is sufficient only when both lifetimes cost the same.
        rates = [quote.get("input"), quote.get("cache_read"), None, quote.get("output")]
        if write:
            durations = usage_costs.FIELDS[3:5] if adapter == "claude_code" else usage_costs.FIELDS[5:7]
            a, b = (quote.get(k) for k in durations)
            if not a or not b or Decimal(a) != Decimal(b):
                return
            rates[2] = a

        def charge(values):
            return sum(Decimal(rate) * n for n, rate in zip(values, rates) if n) / 1_000_000

        # Reconcile the known subset before applying a price to its siblings.
        if known and (not all(0 <= a <= b for a, b in zip(known, counts)) or charge(known) != listed):
            return
        return charge(counts)

    def needs_detail(self, balance, charge):
        if not balance or balance[1] is None or Decimal(balance[0]) != charge:
            return True
        # Offline, the cached confirmed subset is already the best answer.
        # A successful sync can also prove rates for the unclosed suffix.
        return bool(self.history) if balance[3] else balance[2] is None

    def session(self, row, adapter, total):
        return settlement_cover.session(self.conn, row, adapter, total)

    def calls(self, identity, key, adapter, piece, counts):
        """Keep known per-attempt write durations and context tiers in an aggregated API line."""
        if not counts[-1] or sum(n or 0 for n in counts[:4]) != counts[-1]:
            return
        observed = [0] * 5
        charges = []
        for (facts,) in self.conn.execute("""SELECT facts FROM internal_answer_units
                WHERE owner=? AND bucket=? AND line=? ORDER BY stamp,call""",
                (self.owner, entry_vouchers._digest("bucket", *identity), entry_vouchers._digest("line", key))):
            if not facts:
                return
            day, context, v = json.loads(facts)
            size = [v[0], v[2], sum(v[3:7]), v[1], sum(v[:7])]
            observed = [a+b for a, b in zip(observed, size)]
            price = self.tariffs.vector_price(day, adapter, piece["model"], v, context)
            charges.append(price)
        if observed == counts and len(charges) == piece["requests"]:
            return sum(charges)

    def source(self, row, piece, identity):
        """Which local record measured these counters."""
        if piece.get("pricing_origin") == "session":
            return "session"
        if identity:
            return "session" if piece.get("usage_origin") == "estimate" else "record"
        if row["task_id"] not in self._sources:
            self._sources.clear()   # rows of one task are adjacent
            self._sources[row["task_id"]] = {part: source for part, source in self.conn.execute(
                """SELECT part,CASE WHEN json_valid(evidence) THEN json_extract(evidence,'$.source') END
                   FROM usage_usd WHERE task_id=?""", (row["task_id"],))}
        source = self._sources[row["task_id"]].get(row["part"])
        return "session" if source in settlement_cover.SESSION_SOURCES else "record"

    def foreign(self, row, piece, identity, line):
        """Receipts booked before this installation got its present owner id."""
        if self.single_owner:
            return []
        if identity:
            where, args = "bucket=?", [entry_vouchers._digest("bucket", *identity)]
            if line:
                where, args = where + " AND line=?", [*args, line]
        else:
            where, args = "task=? AND part=? AND model=?", [row["task_id"], row["part"], piece["model"]]
        fields = "covered,official,effective,stamp,family,day,proof"
        return [tuple(r) for r in self.conn.execute(
            f"SELECT {fields} FROM main.internal_priced WHERE owner!=? AND {where}", (self.owner, *args))]

    def cover(self, row, piece, adapter, identity, key, events, spill):
        """Charge every token that has no receipt, exactly once.

        Journal and verified amounts stay as they are. Only the counters they
        do not contain are priced from the strongest remaining record.
        """
        codes = piece.pop("settlement_reasons")
        if "owner_history" in codes:
            row["unassigned"] = True
        for name in ("review_tokens", "review_requests"):
            piece.pop(name, None)
        known = piece.pop("_known", None)
        runner = settlement_cover.executor(adapter, piece["model"], api=bool(identity))
        family, model = usage_costs.BUCKETS[runner], piece["model"]
        slices = row.setdefault("_slices", {})
        unsettled = "rate_history" in codes
        billed = [0] * 4
        if known is not None:
            billed = list(known[:4])
        else:
            # amounts() withholds journal money that exceeds the posted charge.
            booked = [] if "official_usd" in piece else events
            line = None if key in (None, "legacy") else entry_vouchers._digest("line", key)
            others = self.foreign(row, piece, identity, line)
            parts = {}
            for _, official, settled in internal_settlement._reported(
                    [e[:6] for e in (*booked, *others)], self, parts):
                piece["official_usd"] = piece.get("official_usd", 0) + Decimal(official)
                if settled is None:
                    unsettled = True
                else:
                    piece["settlement_usd"] = piece.get("settlement_usd", 0) + Decimal(settled)
            for (name, revision), prices in parts.items():
                settlement_schedule.add(slices, name, revision, *prices)
            for event in (*events, *others):
                try:
                    tokens = json.loads(event[6])["tokens"]
                    vector = (tokens[0], tokens[2], sum(tokens[3:7]), tokens[1])
                except INVALID:
                    continue
                billed = [a + b for a, b in zip(billed, vector)]
            for i, n in enumerate(spill.pop(model, ())):
                billed[i] += n
        counters = [piece.get(k) for k in usage_lines.COUNTERS]
        session = None
        if (not identity and not any(billed) and row.get("task_id") and len(row["finance_lines"]) == 1
                and counters[-1] and sum(n or 0 for n in counters[:4]) != counters[-1]):
            try:
                session = self.session(row, runner, counters[-1])
            except INVALID:
                pass
        if session:
            counts = [0] * 4
            for entry in session:
                v = entry["tokens"]
                counts = [a + b for a, b in zip(counts, (v[0], v[2], sum(v[3:7]), v[1]))]
            split = False
        else:
            counts, split = self.tariffs.complete(row["day"], runner, model, counters)
        rest = settlement_cover.remaining(counts, billed)
        if known is None and sum(billed) > sum(counts):
            # A receipt can also hold tokens the ledger still lists as open.
            extra = settlement_cover.remaining(billed, counts)
            spill[model] = [a + b for a, b in zip(spill.get(model, [0] * 4), extra)]
        price = self.tariffs.price(row["day"], runner, model, rest) if sum(rest) else Decimal(0)
        evidence = "receipt"
        if sum(rest):
            evidence = "ratio" if split else self.source(row, piece, identity)
            if session:
                evidence = "session"
                price = sum(self.tariffs.vector_price(
                    e["day"], runner, e.get("model") if model in settlement_cover.UNNAMED else model,
                    e["tokens"], e.get("context_tokens")) for e in session)
            elif identity and not any(billed) and piece.get("requests"):
                recorded = self.calls(identity, key, runner, piece, counters)
                if recorded is not None:
                    price = recorded
        elif not sum(counts) and piece.get("confirmed_usd") and not piece.get("official_usd"):
            price = piece.get("listed_usd", piece["confirmed_usd"])   # a record with an amount only
            evidence = piece.get("posting_basis", "receipt")
        piece["official_usd"] = piece.get("official_usd", 0) + price
        rule = self.daily_rate(row["day"], family, None if identity else row["task_id"])
        if rule:
            piece["settlement_usd"] = piece.get("settlement_usd", 0) + rule.charge(price)
            if price:
                settlement_schedule.add(slices, family, rule.revision, price, rule.charge(price))
        elif price:
            unsettled = True
        else:
            piece.setdefault("settlement_usd", 0)
        if not slices:
            row.pop("_slices")
        piece["settlement_basis"] = evidence if sum(counts) or piece["official_usd"] else None
        if unsettled:
            reasons(piece, "rate_history")

    def project(self, row, gaps, adapter, identity, evidence):
        window = getattr(self.conn, "since", None)
        boundary = window if identity and window and identity[0] == window[:10] else None
        vouchers = None
        spill = {}
        # Posted lines own the receipts of their model before an open sibling.
        for piece, balance, key, events in sorted(gaps, key=lambda gap: gap[1] is None):
            if piece.get("pending_reason") or piece.get("priced_as") or piece.get("gap"):
                # A legacy estimate may contain zeros substituted for missing counters.
                estimated = key == "gap" and row.get("estimated_usd") is not None
                price = None
                if not estimated and self.single_owner and not events and piece["model"] not in spill:
                    if not identity:
                        price = self.recorded_price(row, piece, adapter)
                    if price is None:
                        price = self.measured_price(row["day"], adapter, piece)
                if price:
                    piece["settlement_basis"] = self.source(row, piece, identity)
                    self.apply_price(row, piece, adapter, price, None, single=not identity)
                elif piece.get("priced_as"):
                    reasons(piece, "borrowed_price")
                else:
                    reasons(piece, "api_unposted" if identity else "task_unposted")
                if (identity and self.detail and piece.get("settlement_reasons") and piece.get("gap")
                        and piece.get("requests") and piece.get("tokens")):
                    self.unposted_calls(identity, piece)
            else:
                covered, official, _, pending = balance
                if pending:
                    reasons(piece, "rate_history")
                if covered > piece["confirmed_usd"]:
                    reasons(piece, "coverage_conflict")
                elif covered < piece["confirmed_usd"]:
                    if not self.single_owner:
                        reasons(piece, "owner_history")
                    else:
                        if identity and adapter == "codex" and vouchers is None:
                            vouchers = self.vouchers(identity, boundary)
                        self.restore(row, piece, official, adapter, evidence, key, vouchers, boundary)
                elif not covered and piece.get("tokens"):
                    reasons(piece, "api_voucher" if identity else "task_receipt")
            if set(piece.get("settlement_reasons", ())) - {"rate_history"}:
                self.cover(row, piece, adapter, identity, key, events, spill)
            piece.pop("_known", None)
            piece.setdefault("settlement_basis", "receipt")
            if piece.get("settlement_reasons"):
                # Awaiting the remote result.
                reasons(row, *piece["settlement_reasons"])
            else:
                piece.pop("settlement_pending")

    def restore(self, row, piece, official, adapter, evidence, key, vouchers, boundary):
        price, missing, known = None, None, None
        matches = []
        if key is None:
            try:
                result = self.task_price(row, piece, adapter, evidence)
                if result:
                    price, missing = result
                    if missing is not None:
                        known = [piece[k] - n for k, n in zip(usage_lines.COUNTERS, missing)]
                        missing = missing[-1]
            except INVALID:
                pass
        elif vouchers:
            parts, listed, booked = vouchers
            keys = parts if key == "legacy" and len(row["finance_lines"]) == 1 else (key,)
            matches = [parts[k] for k in keys if k in parts]
            count = sum(p["requests"] for p in matches)
            paid = sum(p["usd"] for p in matches)
            counts = [sum(p["counts"][i] for p in matches) for i in range(len(usage_lines.COUNTERS))]
            expected = [piece[k] for k in usage_lines.COUNTERS]
            frozen = [booked[k] for k in keys if k in booked]
            accounted = sum(f[0] for f in frozen) == (official or 0)
            if accounted and official and not piece.get("settlement_reasons"):
                piece["review_tokens"] = piece["tokens"] - sum(f[1] for f in frozen)
                piece["review_requests"] = piece["requests"] - sum(f[2] for f in frozen)
            if count == piece["requests"] and paid == piece["confirmed_usd"] and counts == expected:
                price = sum(listed[k] for k in keys)
            elif (accounted and 0 < count < piece["requests"]
                  and paid < piece["confirmed_usd"] and all(a <= b for a, b in zip(counts, expected))):
                # Only count a subset when it contains every frozen increment.
                price = sum(listed[k] for k in keys)
                known = counts
                missing = piece["tokens"] - counts[-1]
        if missing is not None or not price:
            # A surviving journal balance cannot be repriced without proving
            # the overlap. For a rollup with no vouchers the full split suffices.
            complete_split = key != "legacy" or len(row["finance_lines"]) == 1
            comparable = price >= (official or 0) if known is not None else not (official or matches)
            if complete_split and comparable:
                measured = self.recorded_price(row, piece, adapter) if key is None else None
                if measured is None:
                    measured = self.measured_price(row["day"], adapter, piece, known, price)
                if measured:
                    price, missing = measured, None
                    piece["settlement_basis"] = self.source(row, piece, key is not None)
            if missing is not None and key is not None:
                piece["review_requests"] = piece["requests"] - count
        verified = price and price > (official or 0)
        if missing is not None or not verified:
            reason = "display_boundary" if boundary else "api_voucher"
            reasons(piece, reason if key is not None else "task_receipt")
            if not verified or (key is None and official):
                return
        if missing is not None:
            piece["_known"] = known
        self.apply_price(row, piece, adapter, price, official, missing, matches, single=key is None)

    def apply_price(self, row, piece, adapter, price, official, missing=None, matches=(), *, single=False):
        piece["official_usd"] = price
        family = usage_costs.BUCKETS.get(adapter)
        rule = self.daily_rate(row["day"], family, row["task_id"] if single else None)
        if not rule:
            if self.detail and matches and missing is None and not piece.get("settlement_reasons"):
                calls = [call for part in matches for call in part.get("calls", ())]
                if (calls and len(calls) == piece.get("review_requests", piece["requests"])
                        and sum(c["tokens"] for c in calls) == piece.get("review_tokens", piece["tokens"])):
                    piece["review_calls"] = sorted(calls, key=lambda c: (c["at"], c["request_id"]))
            reasons(piece, "rate_history")
            return
        # The complete replacement includes the journal. Only its uncovered
        # difference may receive the daily rate, even when the frozen cost is 0.
        delta = price - (official or 0)
        piece["settlement_usd"] = piece.get("settlement_usd", 0) + rule.charge(delta)
        settlement_schedule.add(row.setdefault("_slices", {}), family, rule.revision, delta, rule.charge(delta))
        if missing is not None:
            piece["review_tokens"] = missing
        elif not piece.get("settlement_reasons"):
            piece.pop("review_tokens", None)
            piece.pop("review_requests", None)

    def simple(self, tasks):
        """Batch only the filtered single-line orders missing a complete balance."""
        rows = self.conn.execute(f"""SELECT l.task_id,l.day,l.adapter,l.lines,{_EVIDENCE} evidence,
            (SELECT json_group_array(json_array(model,covered,official,effective,stamp,family,day,proof))
             FROM internal_priced WHERE owner=? AND task=l.task_id AND part=0) events
            FROM json_each(?) j CROSS JOIN main.usage_ledger l {_JOIN}
            WHERE l.task_id=j.value AND l.part=0""", (self.owner, json.dumps(tasks)))
        for record in rows:
            line, = json.loads(record["lines"])
            for p in line["portions"]:
                for key in ("usd", "official"):
                    if key in p:
                        p[key] = Decimal(p[key])
            row = dict(usage_lines.finance(line["portions"], None), day=record["day"],
                       task_id=record["task_id"], part=0)
            internal_settlement.attach_records(row, json.loads(record["events"]), record["adapter"], self,
                                               evidence=record["evidence"])
            yield row
