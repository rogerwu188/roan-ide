"""Read-only Token figures for the UI. Never feed these totals back into billing.

A reader sees either the active order or its final task_tokens rows in one
SQLite snapshot. Both use the same disjoint counters and official portions.
"""
import json
from collections import defaultdict
from decimal import Decimal, localcontext
from functools import lru_cache

from server import entry_usage, member_usage, token_usage, usage_costs, usage_finance, usage_lines, usage_posting

FIELDS = usage_finance.COUNTERS  # input (uncached), read, write, output, total


class Totals:
    def __init__(self):
        self.counts = [0] * 5
        self.official = Decimal(0)
        self.own_source_tokens = None
        self.costs = [Decimal(0)] * 4
        self.incomplete = self.unreported = False
        self.tasks = self.running = self.pending = 0
        self.vendors = defaultdict(int)
        self.models = {}

    def add(self, adapter, model, counts, amount, costs, running, *, group=True, own_source=False):
        for i, value in enumerate(counts):
            self.counts[i] += value or 0
        self.official += amount
        if self.costs is not None:
            self.costs = [a + b for a, b in zip(self.costs, costs)] if costs is not None else None
        if counts[-1] is None:
            self.unreported = True
        if counts[-1] != sum(n or 0 for n in counts[:4]):
            self.incomplete = True
        if counts[-1] is not None:
            if own_source:
                self.own_source_tokens = (self.own_source_tokens or 0) + counts[-1]
            self.vendors[usage_costs.BUCKETS.get(adapter, "unknown")] += counts[-1]
        if group:
            key = model, running
            if key not in self.models:
                self.models[key] = Totals()
            self.models[key].add(adapter, model, counts, amount, costs, running, group=False)

    def view(self, **labels):
        data = dict(zip(FIELDS, self.counts))
        if (self.pending or self.unreported) and not data["tokens"]:
            data["tokens"] = None
        if self.incomplete:
            data["incomplete"] = True
        if self.costs is not None and self.official:
            data["costs"] = {key: format(value, "f") for key, value in zip(FIELDS, self.costs)}
        return dict(data, official=format(self.official, "f"), **labels)

    def summary(self, **labels):
        models = [m.view(model=name, running=active) for (name, active), m in self.models.items()]
        models.sort(key=lambda m: (not m["running"], -(m["tokens"] or 0), m["model"]))
        if self.own_source_tokens is not None:
            labels.update(own_source=True, own_source_tokens=self.own_source_tokens)
        return self.view(tasks=self.tasks, running=self.running, pending=self.pending,
                         vendors=dict(self.vendors), models=models, **labels)


def _costs(counts, amount, parts):
    """Only show directional dollars when frozen list rates reproduce the
    amount. E.g. mixed context tiers cannot be split from the totals alone."""
    if not amount or len(parts) != 1 or len(parts[0].get("quotes", ())) != 1:
        return
    rates = parts[0]["quotes"][0]
    costs = []
    for field, n in zip(FIELDS[:4], counts):
        if not n or field == "cache_write":
            costs.append(Decimal(0))
        elif rates.get(field) is None:
            return
        else:
            costs.append(Decimal(rates[field]) * n / 1_000_000)
    if counts[2]:
        remaining = amount - sum(costs)
        if not any(Decimal(rate) * counts[2] / 1_000_000 == remaining
                   for key, rate in rates.items() if key.startswith("cache_write_") and rate is not None):
            return
        costs[2] = remaining
    if sum(costs) == amount:
        return tuple(costs)


def _line(model, counts, parts, *, answers=False):
    amount = member_usage.listed(parts, answers=answers)
    return model, counts, amount, _costs(counts, amount, parts)


@lru_cache(maxsize=4096)
def _lines(raw):
    # Key by the immutable line text, not task id. Repricing invalidates the
    # value immediately, even if the maintenance connection did the work.
    rows = []
    for line in json.loads(raw, parse_float=Decimal):
        parts = line["portions"]
        counts = tuple(line.get(k) for k in FIELDS)
        if counts[-1] is None and not any(counts):
            continue
        if (len(parts) > 1 and all(p.get("counts") for p in parts)
                and all(sum(p["counts"][i] or 0 for p in parts) == (n or 0) for i, n in enumerate(counts))):
            rows.extend(_line(p["model"], tuple(p["counts"]), [p]) for p in parts
                        if any(p["counts"]) or p.get("usd"))
        else:
            rows.append(_line(line.get("model") or "unknown", counts, parts))
    return tuple(rows)


def _settled(row):
    if row["version"] == usage_lines.VERSION and row["lines"]:
        lines = _lines(row["lines"])
        if lines and sum(c[-1] or 0 for _, c, *_ in lines) == (row["tokens"] or 0):
            return lines
    # Legacy or rebuilding receipt. Never invent a rate or lose a measured total.
    return (("unknown", usage_finance.counters(row), Decimal(0), None),)


def _preview(conn, tid, day, raw, today):
    if raw:
        parts = json.loads(raw)
    else:
        # Tracking may be off or this order may predate the deployment.
        stamp = conn.execute("SELECT ts FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        if not stamp:
            return today, []
        task = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
        task["finished_at"] = stamp[0]
        day = stamp[0][:10]
        parts = token_usage.preview(conn, task)
    rows = [(part, _lines(part["lines"])) for part in parts]
    # An open lease with no counters belongs to today's "collecting" state.
    return (day if any(lines for _, lines in rows) else today), rows


def active_parts(conn, where, args, today, member=None, task=None):
    """Internal preview parts with their channel metadata, never a public response."""
    if where == "0":
        # With no authorized projects SQLite folds WHERE to a constant
        # before proving that the partial index is usable.
        return
    scope = ""
    params = list(args)
    if member is not None:
        scope += " AND submitter_member_id=?"
        params.append(member)
    if task is not None:
        scope += " AND id=?"
        params.append(task)
    # The partial index also retains an already-started order during a retry.
    # A terminal update may precede ledger publication. Keep its last preview
    # through that gap, but never alongside a published task_tokens row.
    index = "" if task else "INDEXED BY usage_active_member"
    unpublished = "NOT EXISTS (SELECT 1 FROM task_tokens k WHERE k.task_id=tasks.id)"
    saved = " AND p.member_id=?" if member is not None else ""
    both = f"""SELECT id,submitter_member_id,COALESCE(project,'default'),p.day,p.parts,
                       u.source IS NOT NULL AND u.day IS NULL AND
                       ((SELECT enabled FROM member_quota_settings WHERE id=1) OR
                        EXISTS (SELECT 1 FROM trial_grants g WHERE g.member_id=u.member_id)) AS waiting
            FROM tasks {index} LEFT JOIN member_usage_preview p ON p.task_id=tasks.id
            LEFT JOIN member_usage u ON u.source=tasks.id
            WHERE {member_usage.ACTIVE} AND ({where}) {scope} AND {unpublished}
            UNION ALL
            SELECT id,submitter_member_id,COALESCE(project,'default'),p.day,p.parts,0
            FROM member_usage_preview p CROSS JOIN tasks ON tasks.id=p.task_id
            WHERE finished_at IS NOT NULL AND internal_job IS NULL AND ({where}) {scope} {saved} AND {unpublished}"""
    for tid, mid, project, day, raw, waiting in conn.execute(both, [*params, *params, *([member] if saved else [])]):
        if waiting and not raw:
            yield tid, today, mid, project, []
        else:
            date, parts = _preview(conn, tid, day, raw, today)
            yield tid, date, mid, project, parts


def _active(conn, where, args, today, member=None, task=None):
    for _, day, mid, project, parts in active_parts(conn, where, args, today, member, task):
        yield day, mid, project, [
            (p["adapter"], *line, p.get("own_source", False)) for p, lines in parts for line in lines]


def _add_active(bucket, lines):
    bucket.tasks += 1
    bucket.running += 1
    if not any(counts[-1] is not None for _, _, counts, *_ in lines):
        bucket.pending += 1
    for *line, own_source in lines:
        bucket.add(*line, True, own_source=own_source)


_SETTLED = """SELECT k.*,l.lines,l.version FROM task_tokens k
    LEFT JOIN usage_ledger l USING(task_id,part)"""


def task(conn, tid, today):
    """Called only after task authorization. Never expose raw events or channel data."""
    total = Totals()
    for row in conn.execute(_SETTLED + " WHERE k.task_id=?", (tid,)):
        total.tasks += row["orders"] or 0
        for line in _settled(row):
            total.add(row["adapter"], *line, False)
    if not total.tasks:
        for _, _, _, lines in _active(conn, "1", (), today, task=tid):
            _add_active(total, lines)
    if total.running or total.vendors:
        return total.summary()


def _answers(conn, where, args, since, today, member, include_api):
    scope = " AND a.member=?" if member else ""
    join = "LEFT JOIN" if include_api else "JOIN"
    tariffs = usage_posting.Tariffs(conn)
    source = ("assist_principals a CROSS JOIN openai_usage_daily d USING(key_id)" if member else
              f"openai_usage_daily d {join} assist_principals a USING(key_id)")
    for r in conn.execute(f"""SELECT d.*,f.parts FROM {source}
            LEFT JOIN openai_usage_finance f USING(day,key_id,model,channel)
            WHERE ({where}) AND d.day BETWEEN ? AND ? {scope}""",
            (*args, since, today, *([member] if member else []))):
        parts = usage_posting.post_answers(conn, r, entry_usage.daily_parts(r), tariffs)
        for p in parts.values():
            yield r["day"], r["adapter"], *_line(r["model"], p["counts"], [p], answers=True)


def snapshot(conn, today, days, where="1", args=(), *, member=None, include_api=False, official_detail=True,
             overview=False):
    """One member or a project-scoped overview. Member overviews only add the caller's live tasks.

    The overview keeps its existing settled series and rankings. Return live
    deltas for those, plus the complete breakdown for today's tooltip.
    """
    since = token_usage.start(today, days) if days else ""
    daily = defaultdict(Totals)
    total = Totals()
    running = []
    with localcontext() as ctx:
        ctx.prec = 80
        # Drive the lookup by ledger member/day. Null owners are possible
        # while a migration is filling in the member identity.
        if member:
            source = """SELECT k.*,l.lines,l.version,
                EXISTS(SELECT 1 FROM own_source_parts o WHERE o.task_id=k.task_id AND o.part=k.part) own_source
                FROM usage_ledger l
                CROSS JOIN task_tokens k USING(task_id,part)
                WHERE l.day BETWEEN ? AND ? AND l.member_id"""
            query = f"""SELECT * FROM ({source}=?
                UNION ALL {source} IS NULL AND {token_usage._member_sql(conn, 'k')}=?)
                WHERE {where}"""
            params = [since, today, member, since, today, member, *args]
        else:
            query = f"SELECT * FROM ({_SETTLED} WHERE k.day=?) WHERE {where}"
            params = [today, *args]
        for row in conn.execute(query, params):
            bucket = daily[row["day"]]
            bucket.tasks += row["orders"] or 0
            total.tasks += row["orders"] or 0
            for line in _settled(row):
                own_source = member and row["own_source"]
                bucket.add(row["adapter"], *line, False, own_source=own_source)
                if member:
                    total.add(row["adapter"], *line, False, own_source=own_source)
        for day, *line in _answers(conn, where, args, since if member else today, today, member, include_api):
            daily[day].add(*line, False)
            if member:
                total.add(*line, False)
        for day, mid, project, lines in _active(conn, where, args, today, member):
            if not since <= day <= today:
                continue
            _add_active(daily[day], lines)
            _add_active(total, lines)
            if not member or overview:
                reported = [c[-1] for _, _, c, *_ in lines if c[-1] is not None]
                running.append(dict(day=day, member_id=mid, project=project,
                                    tokens=sum(reported) if reported else None))
    result = dict(today=daily[today].summary(day=today))
    if member and not overview:
        result.update(total=total.summary(), daily=[b.summary(day=d) for d, b in sorted(daily.items(), reverse=True)
                                                   if b.tasks or b.models])
    else:
        result["running"] = running
        if not official_detail:
            # The compact overview has always been counts only. The console
            # explicitly requests the public list-price tooltip separately.
            record = result["today"]
            result["today"] = {k: record[k] for k in (*FIELDS, "day", "running", "pending", "tasks")}
    return result
