"""Post an amount for every consumed token, even without a complete receipt.

The basis order is the mirrors' one (settlement_cover): the request receipt,
the task record, the executor session, then the same-model split. Results only
replace the versioned ledger projection. Receipts, the internal journal and
balances are never written here, so a later receipt corrects the difference.
"""
import json
import sqlite3
from decimal import Decimal
from functools import lru_cache

from server import entry_vouchers, settlement_cover, usage_costs, usage_estimates, usage_finance

UNNAMED = settlement_cover.UNNAMED
SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_ratio(
    model TEXT, month TEXT, counts TEXT NOT NULL, PRIMARY KEY(model,month)) WITHOUT ROWID;
"""
_ERRORS = (ValueError, KeyError, TypeError, ArithmeticError, AttributeError, IndexError, RecursionError)


class Tariffs(settlement_cover.Tariffs):
    """The first split used for a model and month stays, so repeating a rebuild never moves an amount."""
    def __init__(self, *args):
        super().__init__(*args)
        self.proof = lru_cache(maxsize=512)(self._used)

    def used(self, day, runner, model):
        """The public rates behind an amount, as evidence for the details and the CSV."""
        return self.proof(day, runner, model)

    def _used(self, day, runner, model):
        quote = self._quote(day, runner, model)
        return [{k: quote[k] for k in ("as_of", *usage_costs.FIELDS) if quote.get(k) is not None}]

    def _mix(self, day, model):
        month = day[:7]
        try:
            saved = self.conn.execute("SELECT counts FROM usage_ratio WHERE model=? AND month=?",
                                      (model, month)).fetchone()
        except sqlite3.OperationalError:
            return super()._mix(day, model)   # not installed yet
        if saved:
            return json.loads(saved[0])
        try:
            found = super()._mix(month + "-31", model)
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error):
                raise
            return [1, 0, 0, 0]   # a partial schema has nothing to measure, so keep nothing
        try:
            self.conn.execute("INSERT OR IGNORE INTO usage_ratio VALUES(?,?,?)", (model, month, json.dumps(found)))
        except sqlite3.OperationalError:
            pass   # a read-only caller
        return found


def _single(names):
    names = {n for n in names if isinstance(n, str) and 0 < len(n) <= 128 and n not in UNNAMED}
    return names.pop() if len(names) == 1 else None


class Poster:
    """Local reads only. Bind its caches to one batch."""
    def __init__(self, conn):
        self.conn = conn
        self.tariffs = Tariffs(conn)
        self._columns = None

    def _task(self, task, *fields):
        if self._columns is None:
            self._columns = {r[1] for r in self.conn.execute("PRAGMA table_info(tasks)")}
        if not {"id", *fields} <= self._columns:
            return
        return self.conn.execute(f"SELECT {','.join(fields)} FROM tasks WHERE id=?", (task,)).fetchone()

    def model(self, row, runner):
        """The session's own model, then the ordered one, then the default of that day."""
        from server import run_models, token_usage
        if row.get("reported") and row["reported"] not in UNNAMED:
            return row["reported"]
        task = row["task_id"]
        # A task that changed executors says nothing about its earlier part.
        record = self._task(task, "adapter", "result", "run_models")
        if record and record[0] == runner:
            names = set()
            for item in run_models.load({"run_models": record[2]}) or []:
                if isinstance(item, dict) and item.get("adapter") in (None, runner):
                    for field in ("models", "usage"):
                        if isinstance(item.get(field), list):
                            names.update(m for m in item[field] if isinstance(m, str))
                    facts = item.get("reported")
                    names.update(f.get("model") for f in facts if isinstance(f, dict)) if isinstance(facts, list) else None
                    for field, key in (("exec_report", "reported"), ("rollout", "models")):
                        found = item.get(field)
                        found = found.get(key) if isinstance(found, dict) else None
                        names.update(found if isinstance(found, list) else
                                     [found.get("model")] if isinstance(found, dict) else ())
            if name := _single(names):
                return name
            result = token_usage.parse(record[1])
            inner = result.get("result")
            if name := _single({result.get("model"), inner.get("model") if isinstance(inner, dict) else None}):
                return name
        # What the order named, then the default its machine was set to at that time.
        for field in ("task_model", "claude_default_model"):
            ordered = self._task(task, "adapter", field)
            if ordered and ordered[0] == runner and (name := _single({ordered[1]})):
                if settlement_cover.executor(None, name) == runner:
                    return usage_costs._public_price_name(name)
        return usage_estimates.default_model(runner, row["day"]) or usage_costs._GEMINI_REFERENCE[0]

    def _recorded(self, row, evidence, piece, runner, model):
        """(paid, official) of the recorded entries behind this gap, with their own sizes and lifetimes."""
        if not usage_costs._valid_entries(evidence, row["day"], row["adapter"]):
            return
        counts = [0] * 5
        paid = official = Decimal(0)
        for entry in evidence["entries"]:
            quote = entry.get("quote") or usage_costs._validated_quote(
                entry.get("model_estimate"), entry["day"], row["adapter"])
            if entry["model"] != piece["model"] or usage_finance.classify(entry, row["adapter"], quote)[0] != piece["reason"]:
                continue
            vector, context = list(entry["tokens"]), None
            split = vector[0], vector[2], sum(vector[3:7]), vector[1], sum(vector[:7])
            counts = [a + b for a, b in zip(counts, split)]
            if (entry.get("request_count", 1) == 1 and not entry.get("mean_context")
                    and not entry.get("standard_estimate")):
                context = entry.get("context_tokens", entry.get("receipt_context"))
            if entry.get("cache_ttl_estimated"):
                start = 3 if runner == "claude_code" else 5
                vector[start:start + 2] = [split[2], 0]
            if entry.get("missing_cache") or entry.get("input_estimate") or entry.get("estimated"):
                return   # its zeros are placeholders, use the measured split instead
            price = self.tariffs.vector_price(entry["day"], runner, model, vector, context)
            official += price
            paid += price * Decimal(str(entry.get("price_rate") or 1))
        if counts == list(piece["counts"]):
            return paid, official

    def _amount(self, row, evidence):
        """A record that holds money but no counters is still a charge."""
        values = (row.get("amount"), row.get("estimated_amount"), row.get("supplement"))
        for raw in values:
            if amount := usage_estimates.positive(raw):
                return amount

    def _price(self, row, evidence, piece, runner, model, single):
        source = "session" if evidence.get("source") in settlement_cover.SESSION_SOURCES else "record"
        counts = list(piece["counts"])
        try:
            if found := self._recorded(row, evidence, piece, runner, model):
                return *found, source
        except _ERRORS:
            pass
        known = sum(n or 0 for n in counts[:4])
        rate = Decimal(1)
        rates = {str(e.get("price_rate") or 1) for e in evidence.get("entries") or () if isinstance(e, dict)}
        if len(rates) == 1:
            try:
                rate = Decimal(rates.pop())
            except ArithmeticError:
                pass
        if single and counts[-1] and known != counts[-1]:
            try:
                entries = settlement_cover.session(self.conn, row, runner, counts[-1])
            except (*_ERRORS, sqlite3.OperationalError):
                entries = None
            if entries:
                price = sum(self.tariffs.vector_price(
                    e["day"], runner, model if e.get("model") in UNNAMED else e["model"],
                    e["tokens"], e.get("context_tokens")) for e in entries)
                return price * rate, price, "session"
        split, ratio = self.tariffs.complete(row["day"], runner, model, counts)
        price = self.tariffs.price(row["day"], runner, model, split)
        return price * rate, price, "ratio" if ratio else source

    def post(self, row, evidence, pieces):
        """Replace every gap with an amount and its basis. Counters are never changed."""
        result = []
        posted = any("usd" in p and not p.get("no_charge") for p in pieces)
        for piece in pieces:
            if not piece.get("reason"):
                result.append(piece)
                continue
            counts = list(piece["counts"])
            piece = dict(piece, gap=piece["reason"], gap_model=piece["model"])
            if not any(counts):
                if posted or len(pieces) > 1:
                    continue   # the recorded calls already hold every known token
                amount = self._amount(row, evidence)
                del piece["reason"]
                if amount:
                    piece.update(usd=amount, basis="record")
                else:
                    # No counter, no money, and nothing to price. A later receipt reopens it.
                    piece.update(usd=Decimal(0), no_charge=True)
                result.append(piece)
                continue
            runner = settlement_cover.executor(row["adapter"], piece["model"])
            model = piece["model"] if piece["model"] not in UNNAMED else self.model(row, runner)
            paid, official, basis = self._price(row, evidence, piece, runner, model, len(pieces) == 1)
            del piece["reason"]
            piece.update(model=model, usd=paid, basis=basis, quotes=self.tariffs.used(row["day"], runner, model))
            if official != paid:
                piece["official"] = official
            result.append(piece)
        return result


def official(piece, entries, adapter):
    """The public list price of a receipt-posted line, without the channel's factor."""
    if "official" in piece or "basis" in piece:
        return piece.get("official", piece["usd"])
    total, seen = Decimal(0), Decimal(0)
    for entry in entries or ():
        if entry["model"] != piece["model"]:
            continue
        quote = entry.get("quote") or usage_costs._validated_quote(entry.get("model_estimate"), entry["day"], adapter)
        if not quote or usage_finance.classify(entry, adapter, quote) != (None, piece.get("priced_as")):
            continue
        cost = usage_costs._cost(quote, entry["tokens"])
        seen += cost
        factor = Decimal(str(entry.get("price_rate") or 1)) if entry.get("quote") else Decimal(1)
        total += cost / factor if factor else cost
    return total if seen == piece["usd"] else piece["usd"]


def _saved(conn, row, origin):
    """What calls that kept an amount but no counters were charged. Read from their review records."""
    bucket = entry_vouchers._digest("bucket", row["day"], row["key_id"], row["model"], row["channel"])
    total = Decimal(0)
    try:
        rows = conn.execute("SELECT details FROM openai_usage_reviews WHERE bucket_hash=? AND origin=?",
                            (bucket, origin)).fetchall()
    except sqlite3.OperationalError:
        return total
    for (raw,) in rows:
        details = json.loads(raw)
        if details.keys() == {"saved_usd"}:
            total += usage_estimates.positive(details["saved_usd"]) or 0
    return total


def post_answers(conn, row, parts, tariffs=None):
    """The same rule for one public model key, day and model. Read-time only: writers keep the strict parts."""
    tariffs = tariffs or Tariffs(conn)
    runner = settlement_cover.executor(row["adapter"], row["model"], api=True)
    model = tariffs.model(row["day"], runner, row["model"])
    result = {}
    for key, part in parts.items():
        if part.get("reason"):
            part = dict(part, gap=part["reason"])
            del part["reason"]
            counts = [part["counts"][i] for i in range(5)]
            if any(counts):
                split, ratio = tariffs.complete(row["day"], runner, model, counts)
                part.update(usd=tariffs.price(row["day"], runner, model, split),
                            basis="ratio" if ratio else "session" if part.get("usage_origin") == "estimate" else "record",
                            quotes=tariffs.used(row["day"], runner, model))
            elif key == "gap" and (amount := usage_estimates.positive(row["estimated_usd"])):
                part.update(usd=amount, basis="record")   # the tokens are on the priced line of an old mixed total
            else:
                amount = _saved(conn, row, key.partition(":")[2]) if key.startswith("amount_only:") else 0
                part.update(dict(usd=amount, basis="record") if amount else dict(usd=Decimal(0), no_charge=True))
        result[key] = part
    return result
