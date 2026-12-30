"""Price every consumed token of a mirror, even without a request receipt.

The strongest record wins: a request receipt, the task or request counters, the
executor session, then the measured split of the same model. Reading never
changes the immutable journal, so a later receipt replaces the fallback alone.
"""
import json
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache

from server import i18n, usage_costs, usage_estimates

BASES = ("receipt", "record", "session", "ratio")   # strongest first
LABELS = dict(receipt=("请求凭证", "Request receipt"), record=("任务记录", "Task record"),
              session=("会话记录", "Session record"), ratio=("按同模型比例", "Same-model ratio"))
PRICING_BASES = dict(receipt="request", record="task", session="session", ratio="ratio")
SESSION_SOURCES = ("session", "thread_delta", "messages", "result")
UNNAMED = (None, "", "unknown", "auto", "relay", "teamrelay")
# The usual tier when a record does not say how long the cache is kept.
WRITES = dict(claude_code=("cache_write_5m", "cache_write_1h"),
              codex=("cache_write_30m", "cache_write_12h"), gemini=())
SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_mix(model TEXT PRIMARY KEY, counts TEXT, at INTEGER NOT NULL) WITHOUT ROWID;
"""


def weakest(*codes):
    return max(codes, key=BASES.index)


def label(basis, english=False):
    """One basis per piece. A total can combine several, strongest first."""
    codes = (basis,) if isinstance(basis, str) else basis or ()
    lang = english if isinstance(english, str) else "en" if english else "zh"
    return " · ".join(LABELS[c][1] if lang == "en" else i18n.tr(lang, LABELS[c][0]) for c in BASES if c in codes)


def merge(target, basis, tokens=0):
    if isinstance(basis, str):
        basis = {basis: tokens or 0}
    for code, n in (basis or {}).items():
        target[code] = target.get(code, 0) + n


def share(total, weights):
    """Integer split that always adds up to the total."""
    size = sum(weights)
    if not size:
        weights, size = [1] + [0] * (len(weights) - 1), 1
    result = [total * w // size for w in weights]
    order = sorted(range(len(weights)), key=lambda i: total * weights[i] % size, reverse=True)
    for i in order[:total - sum(result)]:
        result[i] += 1
    return result


def executor(adapter, model, *, api=False):
    if adapter in usage_costs.BUCKETS:
        return adapter
    name = model or ""
    if name.startswith("claude"):
        return "claude_code"
    if name.startswith("gemini"):
        return "gemini"
    return "codex" if api or name.startswith(("gpt", "codex", "o1", "o3", "o4")) else "claude_code"


def remaining(counts, billed):
    """Leave out tokens that a receipt has already charged."""
    rest = [max(0, a - b) for a, b in zip(counts, billed)]
    limit = max(0, sum(counts) - sum(billed))
    return share(limit, rest) if sum(rest) > limit else rest


def nanoseconds(stamp):
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = int(moment.replace(microsecond=0).timestamp())
        return seconds * 10**9 + moment.microsecond * 1000
    except (AttributeError, TypeError, ValueError, OverflowError):
        return


def measured(conn, model=None, day=None, *, after=False):
    """[input, cache read, cache write, output] over records with a full split."""
    ledger, daily, args, more = "", "", [], []
    if model is not None:
        ledger += " AND json_extract(bucket,'$.model')=?"
        daily += " AND model=?"
        args.append(model)
    if day is not None:
        compare = "=" if after else "<="
        ledger += f" AND day{compare}?"
        daily += f" AND day{compare}?"
        args.append(day)
    fields = ",".join(f"json_extract(numbers,'$[{i}]') n{i}" for i in range(5))
    total = [0] * 4
    for sql in (f"""SELECT SUM(n0),SUM(n1),SUM(n2),SUM(n3) FROM (SELECT {fields} FROM main.usage_ledger
                    WHERE bucket IS NOT NULL{ledger}) WHERE n4>0 AND n0+n1+n2+n3=n4""",
                f"""SELECT SUM(input_tokens),SUM(cache_read),SUM(cache_write),SUM(output_tokens)
                    FROM main.openai_usage_daily d WHERE NOT EXISTS (SELECT 1 FROM main.openai_usage_finance f
                        WHERE f.day=d.day AND f.key_id=d.key_id AND f.model=d.model AND f.channel=d.channel
                        AND (instr(parts,'"total_only"') OR instr(parts,'"partial:'))){daily.replace(' AND ', ' AND d.')}"""):
        for i, n in enumerate(conn.execute(sql, args).fetchone()):
            total[i] += n or 0
    return total if sum(total) else None




class Tariffs:
    """Bound caches to one snapshot. Local reads only."""
    def __init__(self, conn):
        self.conn = conn
        self.wanted = set()
        self.rates = lru_cache(maxsize=512)(self._rates)
        self.mix = lru_cache(maxsize=256)(self._mix)

    def model(self, day, adapter, model):
        if model in UNNAMED:
            return usage_estimates.default_model(adapter, day) or usage_costs._GEMINI_REFERENCE[0]
        return model

    def _quote(self, day, adapter, model, context=None):
        model = self.model(day, adapter, model)
        found = usage_estimates._tariff(self.conn, day, adapter, model, context)
        # Keep the published 0.5.127 schedule for history without local rate snapshots.
        if found:
            return found[1]
        return dict(zip(("input", "output", "cache_read"), usage_costs._GEMINI_REFERENCE[1:]))

    def _rates(self, day, adapter, model):
        """USD per million tokens at the standard tier, as in the counters' order."""
        quote = self._quote(day, adapter, model)
        base = quote.get("input") or quote.get("output") or "0"
        write = next((quote[k] for k in WRITES[adapter] if quote.get(k)), base)
        return tuple(Decimal(n) for n in (base, quote.get("cache_read") or base, write, quote.get("output") or base))

    def price(self, day, adapter, model, counts):
        return sum(rate * n for rate, n in zip(self.rates(day, adapter, model), counts) if n) / Decimal(1_000_000)

    def vector_price(self, day, adapter, model, vector, context=None):
        """Use the recorded write lifetimes and the standard tier for unknown context."""
        quote = self._quote(day, adapter, model, context)
        if all(quote.get(k) for k, n in zip(usage_costs.FIELDS, vector) if n):
            return usage_costs._cost(quote, vector)
        return self.price(day, adapter, model, (vector[0], vector[2], sum(vector[3:7]), vector[1]))


    def _mix(self, day, model):
        found = measured(self.conn, model, day)
        if not found:
            # The first later day keeps an old split fixed as new days arrive.
            later = self.conn.execute("""SELECT MIN(day) FROM (
                SELECT MIN(day) day FROM main.usage_ledger WHERE day>? AND json_extract(bucket,'$.model')=?
                    AND json_extract(numbers,'$[0]')+json_extract(numbers,'$[1]')+json_extract(numbers,'$[2]')
                        +json_extract(numbers,'$[3]')=json_extract(numbers,'$[4]') AND json_extract(numbers,'$[4]')>0
                UNION ALL SELECT MIN(day) FROM main.openai_usage_daily WHERE day>? AND model=?)""",
                (day, model, day, model)).fetchone()[0]
            found = later and measured(self.conn, model, later, after=True)
        if found:
            return found
        saved = self.conn.execute("SELECT counts FROM main.usage_mix WHERE model=?", (model,)).fetchone()
        if saved is None:
            self.wanted.add(model)
        return saved and saved[0] and json.loads(saved[0]) or measured(self.conn, None, day) or [1, 0, 0, 0]

    def complete(self, day, adapter, model, counts):
        """(four disjoint counters, whether a ratio was needed)."""
        *known, total = counts
        known = [n if usage_costs._count(n) else None for n in known]
        have = sum(n or 0 for n in known)
        if not usage_costs._count(total):
            total = have
        if have == total:
            return [n or 0 for n in known], False
        if have > total:
            return share(total, [n or 0 for n in known]), False
        unknown = [n is None for n in known]
        if not any(unknown):
            unknown = [True] * 4
        weights = [w if u else 0 for w, u in zip(self.mix(day, self.model(day, adapter, model)), unknown)]
        if not sum(weights):
            weights = [int(u) for u in unknown]
            weights = [w if i == weights.index(1) else 0 for i, w in enumerate(weights)]
        return [(n or 0) + extra for n, extra in zip(known, share(total - have, weights))], True


def session(conn, row, adapter, total):
    """Only the matching lease or the last part's result can explain a task total."""
    from server import token_usage, usage_backfill
    task, part = row["task_id"], row["part"]
    if conn.execute("SELECT 1 FROM gateway_parts WHERE task_id=? AND part=?", (task, part)).fetchone():
        return
    leases = usage_backfill.leases(conn, {"id": task})
    if part < len(leases):
        lease, worker, executed = leases[part]
        raw = conn.execute("""SELECT report FROM usage_lease_reports
            WHERE task_id=? AND executor_lease=? AND worker_id=?""", (task, lease, worker)).fetchone()
        data = token_usage.parse(raw[0]) if raw else {}
        if (executed == adapter and usage_backfill._valid(data) and data["status"] == "ok"
                and data["adapter"] == adapter and data.get("days") and data.get("models")
                and data["task_id"] == task and data["executor_lease"] == lease):
            entries = usage_backfill._entries(data["days"], adapter == "codex", data["models"])
            if sum(sum(e["tokens"][:7]) for e in entries) == total:
                return entries
    record = conn.execute("""SELECT t.result FROM tasks t JOIN task_tokens k ON t.id=k.task_id
        WHERE t.id=? AND k.part=? AND k.orders=1 AND t.adapter=?""", (task, part, adapter)).fetchone()
    if record:
        result = token_usage.parse(record[0])
        if not result.get("usage") and isinstance(result.get("result"), dict):
            result = result["result"]
        values = token_usage.counts(result, adapter)
        if values and values[-1] == total and None not in values[:2]:
            inp, out, read, write, _ = values
            if adapter != "claude_code":
                inp -= (read or 0) + (write or 0)
            if inp >= 0:
                v = [inp, out, read or 0, 0, 0, 0, 0]
                v[3 if adapter == "claude_code" else 5] = write or 0
                return [dict(day=row["day"], model=result.get("model"), tokens=v)]


