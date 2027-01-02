"""UTC reconciliation over frozen settlements. No event replay or live machine lookups."""
from calendar import monthrange
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext
from functools import lru_cache
from heapq import merge
from itertools import chain, groupby, islice
from collections import Counter
from pathlib import Path
from threading import Lock
import sqlite3
import json

from server import (channel_display, i18n, internal_settlement, media_prices, settlement_cover, settlement_review,
                    settlement_schedule)
from server.account_checks import CALLER as ACCOUNT_TEST
from server.entry_usage import REST, channel, daily_parts
from server import site_reset, local_projects, token_usage, usage_costs, usage_lines, usage_finance, usage_posting, usage_rebuild

BASE_DIMENSIONS = ("day", "month", "project", "member", "model", "channel")
DIMENSIONS = (*BASE_DIMENSIONS, "caller")
INTERNAL = "internal"
EXTERNAL = "@api"  # Model-key calls have no task project or member.
DRILL = {"member": ("day", "model"), "project": ("member", "model"), "model": ("channel",)}
COUNTERS = usage_finance.COUNTERS
MONEY = ("usd", "discounted", "estimated_usd", "estimated_discounted")
MEASURES = (*internal_settlement.MEASURES, *COUNTERS, "confirmed_usd", "confirmed_discounted", "pending_tokens", "orders", "requests",
            "posted_orders", "unposted_orders", "no_charge_orders", "partial_orders", "unposted_batches",
            *MONEY, "unpriced", "missing_tokens", "missing_orders", "media_success", "media_orders")
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Scope:
    projects: list | None
    member: str | None  # None = all members in the authorized projects
    admin: bool = False

    @property
    def dimensions(self):
        return DIMENSIONS if self.admin else BASE_DIMENSIONS

    def sql(self, project, member):
        clauses, args = [], []
        if self.projects is not None:
            clauses.append(f"COALESCE({project},'default') IN ({','.join('?' * len(self.projects))})")
            args.extend(self.projects)
        if self.member is not None:
            clauses.append(f"{member}=?")
            args.append(self.member)
        return " AND ".join(clauses) or "1", args


@dataclass(frozen=True)
class Query:
    today: str
    start: str
    end: str
    scope: Scope
    discounts: dict
    filters: dict
    visibility: tuple | None = None
    finance: bool = False
    channels: channel_display.Channels | None = None
    settlement: tuple | None = None
    settlement_as_of: int | None = None
    review: settlement_review.Review | None = None
    mirror: bool = False
    par: bool = False   # the primary itself: official list price, without a discount

    @property
    def internal_owner(self):
        return self.settlement[0] if self.scope.admin and self.settlement else None

    def display(self, conn, *, csv=False):
        review = settlement_review.for_display(conn, self)
        # The primary needs no synced rates: it always settles at the list price.
        par = review is None and bool(self.internal_owner or self.finance and self.settlement)
        return replace(self, review=review, par=par, channels=channel_display.Channels(
            conn, finance=self.finance and self.scope.admin and not csv))

    def matches(self, row):
        return all((row["day"][:7] if k == "month" else row[k]) == v for k, v in self.filters.items())

    def task_channel(self, key, day, platform, cid):
        return self.channels.task(key, day, platform, cid) if self.channels else key

    def answer_channel(self, key, day, caller, model, requests):
        return self.channels.answer(key, day, caller, model, requests) if self.channels else key


def period(today, month=None, start=None, end=None):
    if start is not None or end is not None:
        if month is not None or not start or not end or start > end:
            raise ValueError("invalid range")
        if any(date.fromisoformat(d).isoformat() != d for d in (start, end)):
            raise ValueError("invalid date")
        return start, end
    month = today[:7] if month is None else month
    first = date.fromisoformat(month + "-01")
    if month > today[:7] or first.isoformat() != month + "-01":
        raise ValueError("invalid month")
    last = monthrange(first.year, first.month)[1]
    return first.isoformat(), f"{month}-{last:02d}"


def _connect(path, *, reusable=False, since=None):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA cache_size=-12288" if reusable else "PRAGMA cache_size=-6144")
        conn.execute("PRAGMA temp_store=MEMORY")
        return site_reset.Reader(conn, since) if since else conn
    except BaseException:
        conn.close()
        raise


class PageReader:
    """Keep one SQLite page cache per application DB, never a transaction or response."""
    def __init__(self):
        self.lock = Lock()
        self.conn = None

    @contextmanager
    def borrow(self, path, since=None):
        if not self.lock.acquire(blocking=False):
            # Independent concurrent requests must not queue behind a slow page.
            with closing(_connect(path, since=since)) as conn:
                yield conn
            return
        try:
            if getattr(self.conn, "since", None) != since:
                self._discard()
            if self.conn is None:
                self.conn = _connect(path, reusable=True, since=since)
            yield self.conn
        except BaseException:
            self._discard()
            raise
        finally:
            self.lock.release()

    def _discard(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def close(self):
        with self.lock:
            self._discard()


@contextmanager
def snapshot(db, *, page=False, display=False):
    since = getattr(getattr(db, "conn", None), "display_since", None) if display else None
    if not db.path or db.path == ":memory:":
        # In-memory test databases cannot open a second reader.
        if since:
            with site_reset.display(db) as reader:
                yield reader
        else:
            yield db.conn
        return
    reader = getattr(getattr(db, "conn", None), "usage_reader", None) if page or since else None
    with reader.borrow(db.path, since) if reader else closing(_connect(db.path, since=since)) as conn:
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.rollback()


def _caller_sql(key):
    # Only public program REST keys qualify. Personal keys and CLI logins stay internal.
    return f"COALESCE((SELECT id FROM client_keys WHERE id={key} AND {REST}),'{INTERNAL}')"


def callers(conn):
    rows = conn.execute(f"""SELECT id,name,disabled_at disabled,'model' kind FROM openai_entry_keys
                            UNION ALL SELECT id,name,revoked_at,'task' FROM client_keys WHERE {REST}
                            ORDER BY name,id""")
    names = {r["id"]: dict(name=r["name"], disabled=bool(r["disabled"]), kind=r["kind"]) for r in rows}
    if conn.execute("SELECT 1 FROM openai_usage_daily WHERE key_id=? LIMIT 1", (ACCOUNT_TEST,)).fetchone():
        names[ACCOUNT_TEST] = dict(name="账号测试", disabled=False, kind="model")
    return names


def _caller_key(conn):
    live = "(SELECT client_key_id FROM tasks WHERE id=l.task_id)"
    if token_usage.has_deleted_usage(conn):
        return f"COALESCE({live},(SELECT client_key_id FROM deleted_usage WHERE id=l.task_id))"
    return live


def _scope(conn, query):
    member = token_usage._member_sql(conn, "l")
    where, args = query.scope.sql("l.project", member)
    caller = _caller_sql(_caller_key(conn)) if query.scope.admin else "NULL"
    return member, caller, where, args


def _ledger(conn, query, start, end, rest_only, mode=None):
    member, caller, where, args = _scope(conn, query)
    prefix = join = ""
    if query.scope.admin:
        # Drive the sparse REST mapping from client_keys via tasks_client_key.
        # Looking up each task by id faults in thousands of wide task pages.
        deleted = (f"""UNION ALL SELECT t.id,k.id FROM (SELECT id FROM client_keys WHERE {REST}) k
            CROSS JOIN deleted_usage t ON t.client_key_id=k.id""" if token_usage.has_deleted_usage(conn) else "")
        prefix = f"""WITH rest_tasks AS MATERIALIZED (
            SELECT t.id tid,k.id customer FROM (SELECT id FROM client_keys WHERE {REST}) k
            CROSS JOIN tasks t ON t.client_key_id=k.id {deleted})"""
        caller = f"COALESCE(customer,'{INTERNAL}')"
        join = ("JOIN" if rest_only else "LEFT JOIN") + " rest_tasks ON tid=l.task_id"
    gateway = "NULL AS platform,NULL AS cid"
    if query.channels and (mode != "pending" or "channel" in query.filters):
        join += " LEFT JOIN gateway_parts g ON g.task_id=l.task_id AND g.part=l.part"
        gateway = f"g.platform,{query.channels.gateway_id} AS cid"
    # If any attempt is missing, hide the whole order. Multi-line orders
    # need query-time ownership selection after model and channel filtering.
    scan = "INDEXED BY usage_ledger_summary" if mode in ("summary", "pending") else ""
    # At the start of a rebuild the monthly index still contains every
    # obsolete bucket. A bounded seek chooses the sparse path without COUNT.
    if scan and not conn.execute("""SELECT 1 FROM usage_ledger INDEXED BY usage_ledger_version
            WHERE version=? LIMIT 1 OFFSET 64""", (usage_lines.VERSION,)).fetchone():
        scan = "INDEXED BY usage_ledger_version"
        where += " AND l.version=?"
        args.append(usage_lines.VERSION)
    # Siblings share the same task and visibility. Check stale versions by
    # task ID directly on the version index without expanding the page view.
    dates, window = site_reset.ledger_period(conn, start, end)
    numbers = "l.numbers"
    if mode == "summary" and query.internal_owner and not query.par:
        join += " LEFT JOIN internal_task_balance ib ON ib.task=l.task_id AND ib.part=l.part AND ib.owner=?"
        args.insert(0, query.internal_owner)
        task = "json_quote(l.task_id)||','||" if query.review else ""
        numbers = f"""substr(l.numbers,1,length(l.numbers)-1)||','||{task}COALESCE(ib.amounts,'null')||']'"""
    source = f"""FROM usage_ledger l {scan} {join} WHERE {where} AND {dates}
        AND l.task_id NOT IN (SELECT task_id FROM main.usage_ledger WHERE version<? OR version>?)"""
    params = (*args, *window, usage_lines.VERSION, usage_lines.VERSION)
    complex_ids = f"""(SELECT DISTINCT task_id AS multiple FROM usage_ledger INDEXED BY usage_ledger_complex
                       WHERE (bucket IS NULL OR part!=0) AND version={usage_lines.VERSION})"""
    if mode == "pending":
        # Read the covering index only. No pricing, finance or quote expansion
        # for thousands of orders preceding the requested page.
        return conn.execute(f"""{prefix} SELECT l.day,l.task_id,l.project,{member} AS member,
            {caller} AS caller,l.bucket,{gateway} {source} AND l.task_id NOT IN {complex_ids}
            AND instr(l.bucket,'"codes":') ORDER BY l.day DESC,l.task_id,l.part""", params)
    if isinstance(mode, tuple):
        # An IN list plus ORDER BY can still walk every date index entry
        # in the month. Drive the join from this page's at most 101 keys.
        keys = "(SELECT value AS wanted FROM json_each(?))"
        source = source.replace("FROM usage_ledger l", f"FROM {keys} CROSS JOIN usage_ledger l", 1)
        source += " AND l.task_id=wanted"
        params = (json.dumps(mode), *params)
    if mode == "summary":
        return conn.execute(f"""{prefix} SELECT l.day,l.project,{member} AS member,{caller} AS caller,
            l.adapter,l.claude_share,l.bucket,{gateway},MIN(l.task_id) sample,group_concat({numbers}) balances
            {source} AND l.task_id NOT IN {complex_ids}
            GROUP BY 1,2,3,4,5,6,7,8,9 ORDER BY 1 DESC""", params)
    if mode == "complex":
        source = source.replace("FROM usage_ledger l", f"FROM {complex_ids} CROSS JOIN usage_ledger l", 1)
        source += " AND l.task_id=multiple"
    return conn.execute(f"""{prefix} SELECT l.task_id,l.part,l.day,l.project,l.adapter,l.account,
        l.claude_share,l.lines,{member} AS member, {caller} AS caller,{gateway},
        EXISTS(SELECT 1 FROM own_source_parts o WHERE o.task_id=l.task_id AND o.part=l.part) own_source
        {source} ORDER BY l.day DESC,l.task_id,l.part""", params)


def _preparing(conn, query):
    member, caller, where, args = _scope(conn, query)
    for key, field in (("member", f"COALESCE(NULLIF({member},''),'unknown')"),
                       ("project", "COALESCE(l.project,'default')"), ("caller", caller)):
        if key in query.filters:
            where += f" AND {field}=?"
            args.append(query.filters[key])
    return conn.execute(f"""SELECT COUNT(DISTINCT task_id) FROM usage_ledger l INDEXED BY usage_ledger_version
        WHERE (l.version<? OR l.version>?) AND l.day BETWEEN ? AND ? AND {where}""",
        (usage_lines.VERSION, usage_lines.VERSION, query.start, query.end, *args)).fetchone()[0]


def _media(conn, query, start, end):
    where, args = query.scope.sql("t.project", "t.submitter_member_id")
    caller = _caller_sql("t.client_key_id") if query.scope.admin else "NULL"
    provider = "j.provider_id,j.provider_name" if query.channels and query.channels.registry else "NULL provider_id,NULL provider_name"
    sources = ["tasks", "deleted_usage"] if token_usage.has_deleted_usage(conn) else ["tasks"]
    # Keep one indexed lookup per media job, even with a large history of normal tasks.
    sql = " UNION ALL ".join(f"""SELECT substr(t.finished_at,1,10) day,t.id task_id,t.project,
        t.submitter_member_id member,t.status,j.model,j.media_type,j.request,j.count,j.seconds,{provider},{caller} AS caller
        FROM media_jobs j CROSS JOIN {source} t ON t.id=j.task_id WHERE t.kind='media' AND {where}
        AND t.finished_at>=? AND t.finished_at<?""" for source in sources)
    return conn.execute(sql + " ORDER BY day DESC,task_id", (*args, start, end + "Z") * len(sources))


def _money(raw):
    # Use exactly the ledger's validation, including non-finite and damaged balances.
    step = usage_costs._Aggregate()
    step.step(raw, False, None, None)
    return step.amount


def _runs(conn, query, start, end, rest_only=False, mode=None):
    for _, group in groupby(_ledger(conn, query, start, end, rest_only, mode), lambda r: r["task_id"]):
        items = []
        for row in group:
            for line in json.loads(row["lines"]):
                pieces = line.pop("portions")
                for part in pieces:
                    for key in ("usd", "official"):
                        if key in part:
                            part[key] = Decimal(part[key])
                for key in ("usd", "estimated_usd"):
                    amount = line[key]
                    if amount is not None:
                        amount = line[key] = Decimal(amount)
                    line[key.replace("usd", "discounted")] = None
                line.update(usage_lines.finance(pieces, None), task_id=row["task_id"], caller=row["caller"],
                            day=row["day"], part=row["part"], project=row["project"] or "default",
                            member=row["member"] or UNKNOWN, channel=query.task_channel(
                                channel(row["adapter"], row["account"]), row["day"], row["platform"], row["cid"]))
                if query.par:
                    usage_lines.at_par(line)
                elif query.internal_owner and query.matches(line):
                    internal_settlement.attach(conn, query.internal_owner, line, task=row["task_id"], part=row["part"],
                                               review=query.review, adapter=row["adapter"])
                items.append(line)
        yield items


def _generations(conn, query, start, end):
    for row in _media(conn, query, start, end):
        succeeded = row["status"] == "succeeded"
        # The media provider's credits are not an official USD quote. Use the
        # published list price, and nothing for a failure without any output.
        part = dict(model=row["model"], counts=[None] * 5)
        price = None
        if succeeded or row["count"]:
            price = media_prices.quote(row["media_type"], row["model"], row["request"], row["count"], row["seconds"])
            part.update(usd=price["usd"], basis="record")
        else:
            part.update(usd=Decimal(0), no_charge=True)
        line = dict(task_id=row["task_id"], caller=row["caller"], day=row["day"], part=0, project=row["project"] or "default",
                    member=row["member"] or UNKNOWN, model=row["model"], channel=query.task_channel(
                        row["media_type"], row["day"], row["provider_name"], row["provider_id"]),
                    media_success=int(succeeded), media_orders=1, quotes=[], reason=None, **{k: None for k in COUNTERS})
        line.update(usage_lines.finance([part], Decimal(1)))
        if price:
            line["finance_lines"][0]["media_price"] = price
        if query.internal_owner or query.par:
            usage_lines.at_par(line)
        yield [line]


def _answer_scope(query):
    where, args = query.scope.sql("a.project", "a.member")
    return (f"({where}) AND a.member IS NOT NULL" if not query.scope.admin else "1",
            args if not query.scope.admin else [])


def _answers(conn, query, start, end):
    where, args = _answer_scope(query)
    tariffs = usage_posting.Tariffs(conn)
    for row in conn.execute(f"""SELECT * FROM openai_usage_daily LEFT JOIN openai_usage_finance
                               USING(day,key_id,model,channel) LEFT JOIN assist_principals a USING(key_id)
                               WHERE day BETWEEN ? AND ? AND {where}
                               ORDER BY day DESC,key_id DESC,model DESC,channel DESC""", (start, end, *args)):
        counts = [row[k] for k in ("input_tokens", "cache_read", "cache_write", "output_tokens")]
        amount, estimate = _money(row["usd"]), None
        buckets = usage_posting.post_answers(conn, row, daily_parts(row), tariffs)
        parts = buckets.values()
        total = sum(counts)
        if buckets and all(k.startswith("amount_only:") for k in buckets):
            counts, total = [None] * 4, None
        elif "total_only" in buckets:
            total += buckets["total_only"]["counts"][-1]
            if all(k == "total_only" or k.startswith("amount_only:") for k in buckets):
                counts = [None] * 4
        if any(k.startswith("partial:") for k in buckets):
            total = sum(p["counts"][-1] or 0 for p in parts)
            counts = [value if any(p["counts"][i] is not None for p in parts) else None
                      for i, value in enumerate(counts)]
        quotes = [q for part in parts for q in part.get("quotes", [])]
        result = dict(**usage_lines.finance(parts, None), task_id=None, day=row["day"], caller=INTERNAL if row["member"] else row["key_id"],
                    project=row["project"] or EXTERNAL, member=row["member"] or EXTERNAL,
                    model=row["model"], requests=row["requests"], quotes=quotes, reason=None,
                    channel=query.answer_channel(row["channel"], row["day"], row["key_id"], row["model"], row["requests"]),
                    estimate_basis="对外 API 缺少准确用量或原始报价" if estimate else None,
                    estimate_basis_en="API usage or original rates unavailable" if estimate else None,
                    **dict(zip(COUNTERS, [*counts, total])), usd=amount, estimated_usd=estimate,
                    discounted=None,
                    estimated_discounted=None)
        if query.par:
            _list_price(result, parts)
            usage_lines.at_par(result)
        elif query.internal_owner and query.matches(result):
            internal_settlement.attach(conn, query.internal_owner, result, keys=list(buckets), review=query.review,
                                       adapter=row["adapter"],
                                       identity=tuple(row[k] for k in ("day","key_id","model","channel")))
        yield [result]


def _list_price(row, parts):
    """A resold API line was charged with its key's factor. Remove it for the official column."""
    for line, part in zip(row["finance_lines"], parts):
        factor = part.get("site_factor")
        if "basis" not in part and factor and Decimal(factor) and line.get("confirmed_usd"):
            line["listed_usd"] = line["confirmed_usd"] / Decimal(factor)


def orders(conn, query, start, end, options=None, *, key_mode=None, mode=None):
    streams = []
    if key_mode != "model":
        streams.append(_runs(conn, query, start, end, rest_only=key_mode == "task", mode=mode))
        if not isinstance(mode, tuple):
            streams.append(_generations(conn, query, start, end))
    if key_mode != "task" and not isinstance(mode, tuple):
        streams.append(_answers(conn, query, start, end))
    for items in merge(*streams, key=lambda rows: -int(rows[0]["day"].replace("-", ""))):
        selected = []
        for row in items:
            row["month"] = row["day"][:7]
            if query.scope.admin:
                row.setdefault("requests", 0)
            else:
                row.pop("caller")
            if options is not None and query.start <= row["day"] <= query.end:
                for key in options:
                    options[key].setdefault(row[key], row["task_id"])
            if query.matches(row):
                row["orders"] = row["unpriced"] = row["posted_orders"] = row["unposted_orders"] = 0
                row["partial_orders"] = row["unposted_batches"] = 0
                selected.append(row)
        if selected:
            usage_lines.assign(items, selected)
            yield selected


_OLD_MODEL_MISSING = "未记录型号"   # i18n-skip: stored estimate basis


def _reason(row):
    # Attribute each estimated dollar once. Keep the complete explanation in details.
    zh, en = row.get("estimate_basis"), row.get("estimate_basis_en")
    if not zh:
        return "对外 API 用量估算", "Estimated API usage"
    if "未记录模型" in zh or _OLD_MODEL_MISSING in zh:
        return "未记录模型，按历史或默认模型估算", "Missing model, used a historical or default model"
    if "平均每次输入" in zh:
        return "按平均每次输入选档", "Tier based on mean input per request"
    return zh, en


def top_reasons(reasons):
    total = sum(reasons.values())
    return [dict(reason=zh, reason_en=en, usd=format(n, "f"), share=float(n / total))
            for (zh, en), n in reasons.most_common(3)] if total else []


def _combined(row, key):
    exact, estimate = row.get(key), row.get("estimated_" + key)
    if exact is not None or estimate is not None:
        return (exact or 0) + (estimate or 0)


def add(total, row):
    total.setdefault("pending_orders", 0)
    if row.get("pending_reason"):
        # Parts of an order are adjacent in every grouping, even after filtering.
        if row["task_id"] is None or total.get("_last_pending") != row["task_id"]:
            total["pending_orders"] = total.get("pending_orders", 0) + row.get("pending_orders", 1)
            total["_last_pending"] = row["task_id"]
        for key in ("pending_reason", "pending_reason_en"):
            if row[key] not in total.get(key, ""):
                total[key] = " · ".join(filter(None, (total.get(key), row[key])))
    if row.get("settlement_reasons"):
        settlement_review.reasons(total, *row["settlement_reasons"])
        settlement_review.collect(total, row)
    if row.get("borrowed_prices"):
        total.setdefault("borrowed_prices", {}).update(row["borrowed_prices"])
    if row.get("settlement_basis"):
        settlement_cover.merge(total.setdefault("settlement_basis", {}), row["settlement_basis"])
    for key in MEASURES:
        value = row.get(key)
        if value is not None:
            total[key] = total.get(key, 0) + value
    if row.get("estimated_usd"):
        reason = _reason(row)
        for key in ("usd", "discounted"):
            if value := row.get("estimated_" + key):
                field = "_reasons_" + key
                if field not in total:
                    total[field] = Counter()
                total[field][reason] += value


def monthly_keys(db, today, mode):
    """Admin key lists use the same UTC rows and exact/estimated split as reconciliation."""
    query = Query(today, today[:8] + "01", today, Scope(None, None, admin=True), {"rates": {}}, {})
    with snapshot(db, display=True) as conn, localcontext() as ctx:
        ctx.prec = 72
        totals = {}
        for items in orders(conn, query, query.start, today, key_mode=mode):
            for row in items:
                if row["caller"] != INTERNAL:
                    account = totals.setdefault(row["caller"], {})
                    add(account, row)
                    if row["day"] == today:
                        add(account.setdefault("today", {}), row)
        return public(totals)


def labels(conn):
    @lru_cache(maxsize=512)
    def lookup(key):
        return token_usage._member_label(conn, "" if key == UNKNOWN else key, None)

    def member(key, sample):
        if key == EXTERNAL:
            return dict(name=None, email=None, state="api")
        name, email, state = lookup(key)
        if state == "removed" and not email:
            name, email, state = token_usage._member_label(conn, key, sample)
        return dict(name=name, email=email, state=state)
    return member


def _cumulative(conn, query):
    # Imported rows can lack the cache maintained by the application connection.
    member = "COALESCE(r.submitter_member_id,(SELECT t.submitter_member_id FROM tasks t WHERE t.id=r.id))"
    where, args = query.scope.sql("project", member)
    filters = query.filters
    if "caller" in filters:
        where += " AND " + _caller_sql("r.client_key_id") + "=?"
        args.append(filters["caller"])
    if "project" in filters:
        where += " AND COALESCE(project,'default')=?"
        args.append(filters["project"])
    if "member" in filters:
        where += f" AND COALESCE(NULLIF({member},''),'unknown')=?"
        args.append(filters["member"])
    source = "usage_runs" if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='usage_runs'").fetchone() else "(SELECT * FROM tasks WHERE kind='run')"
    return [dict(r) for r in conn.execute(f"""SELECT COALESCE(project,'default') project,adapter,
        COUNT(*) orders, SUM(finished_at IS NULL) active FROM {source} r WHERE {where}
        GROUP BY 1,2 ORDER BY 1,2""", args)]


_UNPOSTED = ("unposted_orders", "partial_orders", "pending_tokens", "pending_reason", "pending_reason_en")
# The channel factor behind an amount, and why a receipt was not enough.
_PRIVATE = ("_last_pending", "_slices", "listed_usd", "gap", "gap_model")


def public(value):
    # Keep full decimal precision across the JSON boundary and the CSV writer.
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        result = {k: public(v) for k, v in value.items() if k not in _PRIVATE and not isinstance(v, Counter)}
        for key in ("usd", "discounted"):
            if isinstance(value.get(key), Decimal) or isinstance(value.get("estimated_" + key), Decimal):
                result["total_" + key] = public(_combined(value, key))
                reasons = value.get("_reasons_" + key)
                if reasons:
                    result["estimate_reasons" if key == "usd" else "discounted_reasons"] = top_reasons(reasons)
        return result
    if isinstance(value, list):
        return [public(v) for v in value]
    return value


def _summary(conn, query, start, end, options):
    """Reduce equal single-line orders before fan-out to all dimensions.
    Keep arbitrary precision integers and decimals out of SQLite REAL/SUM."""
    for record in _ledger(conn, query, start, end, False, "summary"):
        row = json.loads(record["bucket"])
        row["channel"] = query.task_channel(row["channel"], record["day"], record["platform"], record["cid"])
        row.update(day=record["day"], month=record["day"][:7], project=record["project"] or "default",
                   member=record["member"] or UNKNOWN, task_id=None)
        if query.scope.admin:
            row.update(caller=record["caller"], requests=0)
        if options is not None and query.start <= row["day"] <= query.end:
            for key in options:
                options[key].setdefault(row[key], record["sample"])
        if not query.matches(row):
            continue
        balances = json.loads("[" + record["balances"] + "]")
        bases = row.pop("posting_basis", None)
        if query.internal_owner and not query.par:
            confirmed = usage_lines.BALANCES.index("confirmed_usd")
            free = usage_lines.BALANCES.index("no_charge_orders")
            gaps = []
            recoverable = row.get("borrowed_prices") or bases and bases != ["receipt"]
            family = usage_costs.BUCKETS.get(record["adapter"])
            rules = query.review.history.rules.get(family, ()) if query.review and query.review.history else ()
            for amounts in balances:
                charge, balance = amounts[confirmed], amounts[-1]
                charge = Decimal(charge) if charge is not None else None
                if amounts[free]:
                    extra = dict(official_usd=Decimal(0), settlement_usd=Decimal(0))
                elif query.review and (recoverable or row.get("pending_reason") or not charge or
                        len(rules) != 1 or query.review.needs_detail(balance, charge)):
                    gaps.append(amounts[-2])
                    continue
                else:
                    extra = internal_settlement.amounts(balance, charge, bool(row.get("pending_reason")))
                    if rules and "settlement_usd" in extra:
                        rule = rules[0]
                        extra["settlement_usd"] = rule.charge(extra["official_usd"])
                        settlement_schedule.add(row.setdefault("_slices", {}), family, rule.revision,
                                                extra["official_usd"], extra["settlement_usd"])
                    if query.review and balance and balance[3]:
                        settlement_review.reasons(row, "rate_history")
                    if query.review:
                        tokens = amounts[usage_lines.BALANCES.index("tokens")]
                        settlement_cover.merge(row.setdefault("settlement_basis", {}), "receipt", tokens)
                        if extra.get("settlement_pending"):
                            settlement_review.add_review(row, "rate_history", 1, tokens)
                for key, value in extra.items():
                    row[key] = row.get(key, 0) + value
            if gaps:
                for extra in query.review.simple(gaps):
                    for key in internal_settlement.MEASURES:
                        if key in extra:
                            row[key] = row.get(key, 0) + extra[key]
                    settlement_review.reasons(row, *extra.get("settlement_reasons", ()))
                    settlement_review.collect(row, extra)
                    settlement_cover.merge(row.setdefault("settlement_basis", {}), extra.get("settlement_basis"))
                    collect_slices(row.setdefault("_slices", {}), extra)
        for key, column in zip(usage_lines.BALANCES, zip(*balances)):
            values = [n for n in column if n is not None]
            if not values:
                continue
            if key.endswith("usd"):
                row[key] = sum(map(Decimal, values))
            else:
                row[key] = sum(values)
        if query.par and row.get("confirmed_usd") is not None:
            row.update(official_usd=row["listed_usd"], settlement_usd=row["listed_usd"])
            if bases:
                settlement_cover.merge(row.setdefault("settlement_basis", {}),
                                       {code: row.get("tokens", 0) if i == len(bases)-1 else 0
                                        for i, code in enumerate(bases)})
        yield row


def _subtotals(conn, query, start, end, options=None):
    simple = _summary(conn, query, start, end, options)
    complex_rows = (r for items in orders(conn, query, start, end, options, mode="complex") for r in items)
    yield from merge(simple, complex_rows, key=lambda r: -int(r["day"].replace("-", "")))


def collect_slices(target, row):
    for (family, rev), amounts in row.get("_slices", {}).items():
        settlement_schedule.add(target, family, rev, *amounts)


def zero_empty_prices(row):
    """Only an idle period has known zero prices without a settlement."""
    if any(row.get(k) for k in ("orders", "tokens", "requests", "media_orders", "pending_orders",
                                "pending_tokens", "unposted_orders", "unposted_batches", "partial_orders",
                                "unposted", "settlement_pending", "pending_reason")):
        return
    if row.get("official_usd") is None and row.get("settlement_usd") is None:
        row.update(official_usd=Decimal("0.00"), settlement_usd=Decimal("0.00"))


def totals(conn, query, by=None):
    if not query.channels:
        query = query.display(conn)
    dims = [by] if by else query.scope.dimensions
    groups = {dim: {} for dim in dims}
    options = {key: {} for key in query.scope.dimensions[2:]}
    total, month, today, slices = {}, {}, {}, {}
    first = query.today[:8] + "01"
    def periods():
        # Today and month-to-date ignore the period control. Avoid scanning the years
        # in between when reconciling a historical month.
        if by:
            yield from _subtotals(conn, query, query.start, query.end, options)
        elif query.end < first or query.start > query.today:
            yield from _subtotals(conn, query, first, query.today)
            yield from _subtotals(conn, query, query.start, query.end, options)
        else:
            yield from _subtotals(conn, query, min(query.start, first), max(query.end, query.today), options)

    for row in periods():
        if first <= row["day"] <= query.today:
            add(month, row)
            if row["day"] == query.today:
                add(today, row)
        if not query.start <= row["day"] <= query.end:
            continue
        add(total, row)
        collect_slices(slices, row)
        for dim in dims:
            group = groups[dim].setdefault(row[dim], {})
            add(group, row)
            if not by:
                for sub in DRILL.get(dim, ()):
                    child = group.setdefault("children", {}).setdefault(sub, {}).setdefault(row[sub], {})
                    add(child, row)
    # Reorder only channel groups, including every model drill-down. All
    # measures above have already been assigned once at the original precision.
    options["channel"] = {k: v for k, v in options["channel"].items() if not channel_display.deleted(k)}
    channel_groups = [groups.get("channel", {})]
    if not by:
        channel_groups.extend(r["children"]["channel"] for r in groups["model"].values())
    for rows in channel_groups:
        for key in list(rows):
            if channel_display.deleted(key):
                row = rows.pop(key)
                if any(row.get(k) for k in MEASURES):
                    rows[key] = row
    label = labels(conn)
    members = {key: label(key, sample) for key, sample in options["member"].items()}
    result = dict(total=total, groups=groups, members=members, options={k: sorted(v) for k, v in options.items()},
                  today=today, month=month)
    if query.scope.admin and query.settlement:
        if query.settlement[1].get("statement"):
            from server import site_amounts
            site_amounts.apply(conn, query, result)
        elif not query.filters:
            for row in (total, month, today):
                zero_empty_prices(row)
    if query.scope.admin:
        result["callers"] = callers(conn)
        choices = dict.fromkeys([INTERNAL, *result["callers"], *options["caller"]])
        result["options"]["caller"] = list(choices)
        # Include disabled and idle keys in an unfiltered monthly statement.
        if "caller" in groups and not query.filters and not isinstance(conn, site_reset.Reader):
            for key in choices:
                groups["caller"].setdefault(key, dict(orders=0, requests=0, tokens=0, posted_orders=0,
                                                       unposted_orders=0, partial_orders=0, unposted_batches=0))
    return result


def _postings(conn, query, posted_day=None):
    """Show repairs made during the selected period or affecting it, without adding them to totals."""
    member = token_usage._member_sql(conn, "k")
    where, args = query.scope.sql("k.project", member)
    caller = _caller_sql(_caller_key(conn)) if query.scope.admin else "NULL"
    window = "(l.day BETWEEN ? AND ? OR l.posted_day BETWEEN ? AND ?)"
    dates = [query.start, query.end] * 2
    if posted_day is not None:
        window += " AND l.posted_day=?"
        dates.append(posted_day)
    sql = f"""SELECT l.id,l.posted_day,l.day,l.task_id,l.model,l.adapter,l.usd,l.tokens,l.requests,
              COALESCE(k.project,'default') project,{member} member,{caller} caller,
              k.account,g.platform,{query.channels.gateway_id} cid,NULL AS answer_key
              FROM usage_late_postings l CROSS JOIN usage_ledger k USING(task_id,part)
              LEFT JOIN gateway_parts g ON g.task_id=k.task_id AND g.part=k.part
              WHERE {window} AND {where}"""
    params = [*dates, *args]
    allowed, grants = _answer_scope(query)
    sql += f""" UNION ALL SELECT l.id,l.posted_day,l.day,NULL,l.model,l.adapter,l.usd,l.tokens,l.requests,
              COALESCE(a.project,?),COALESCE(a.member,?),CASE WHEN a.member IS NULL THEN l.caller ELSE ? END,l.channel,NULL,NULL,l.caller
              FROM usage_late_postings l LEFT JOIN assist_principals a ON a.key_id=l.caller
              WHERE l.task_id IS NULL AND {window} AND {allowed}"""
    params.extend([EXTERNAL, EXTERNAL, INTERNAL, *dates, *grants])
    for record in conn.execute(sql + " ORDER BY posted_day DESC,id DESC", params):
        row = dict(record)
        adapter, account = row.pop("adapter"), row.pop("account")
        row["member"] = row["member"] or UNKNOWN
        platform, cid, key = row.pop("platform"), row.pop("cid"), row.pop("answer_key")
        row["channel"] = (query.task_channel(channel(adapter, account), row["day"], platform, cid)
                          if row["task_id"] else query.answer_channel(account, row["day"], key, row["model"], row["requests"]))
        if not query.scope.admin:
            row.pop("caller")
        if not query.matches(row):
            continue
        posting = row.pop("id")
        row["confirmed_usd"] = Decimal(row.pop("usd"))
        if query.internal_owner or query.par:
            late = internal_settlement.late(
                conn, query.internal_owner, posting, row["confirmed_usd"], query.review) if query.internal_owner else {}
            if query.par:
                price = late.get("official_usd")
                price = row["confirmed_usd"] if price is None or "settlement_pending" in late else price
                late = dict(official_usd=price, settlement_usd=price)
            row.update(late)
        yield row


def _posting_days(conn, query):
    result = []
    for stamp, rows in groupby(_postings(conn, query), lambda r: r["posted_day"]):
        tasks = set()
        total = dict(posted_day=stamp)
        for row in rows:
            if row["task_id"] is not None:
                tasks.add(row["task_id"])
            for key in ("confirmed_usd", "confirmed_discounted", "tokens", "requests", *internal_settlement.MEASURES):
                if key in row:
                    total[key] = total.get(key, 0) + row[key]
        result.append(dict(total, orders=len(tasks)))
    return result


def _mark_deleted(conn, rows):
    if not rows or not token_usage.has_deleted_usage(conn):
        return rows
    ids = json.dumps([row["task_id"] for row in rows])
    deleted = {r[0] for r in conn.execute("SELECT id FROM deleted_usage WHERE id IN (SELECT value FROM json_each(?))", (ids,))}
    for row in rows:
        if row["task_id"] in deleted:
            for part in [row, *row.get("lines", ())]:
                part.update(deleted=True, title="已删除的任务")
    return rows


def postings(db, query, posted_day, page, size):
    with snapshot(db, display=True) as conn, localcontext() as ctx:
        ctx.prec = 72
        query = query.display(conn)
        records = list(islice(_postings(conn, query, posted_day), (page-1)*size, page*size+1))
        member = labels(conn)
        hidden = local_projects.hidden_order_ids(conn, query.visibility)
        for row in records[:size]:
            _redact([row], hidden)
            row["who"] = member(row["member"], row["task_id"])
        return public(dict(page=page, more=len(records)>size, records=_mark_deleted(conn, records[:size])))


def _running_media(conn, query):
    """Media has a task count and may have an official charge, but never has Tokens."""
    where, args = query.scope.sql("t.project", "t.submitter_member_id")
    caller = _caller_sql("t.client_key_id") if query.scope.admin else "NULL"
    for job in conn.execute(f"""SELECT t.id,t.project,t.submitter_member_id member,{caller} caller,
            j.media_type,j.model,j.provider_name,j.provider_id,j.request,j.count,j.seconds,j.updated_at,
            u.day,u.other FROM tasks t INDEXED BY usage_active_media
            CROSS JOIN media_jobs j ON j.task_id=t.id LEFT JOIN member_usage u ON u.source=t.id
            WHERE t.kind='media' AND t.status='running' AND t.finished_at IS NULL AND t.internal_job IS NULL
            AND {where}""", args):
        day = job["day"] or (job["updated_at"][:10] if job["count"] else None) or query.today
        kind = job["media_type"]
        name = query.task_channel(kind, day, job["provider_name"], job["provider_id"])
        amount = Decimal(job["other"]) if job["day"] else None
        if amount is None and job["count"]:
            # With quota tracking off there is no cached projection.
            price = media_prices.quote(kind, job["model"], job["request"], job["count"], job["seconds"])
            if kind not in ("audio", "speech") or price.get("per") != "image":
                amount = price.get("usd")
        row = dict(task_id=job["id"], project=job["project"] or "default", member=job["member"] or UNKNOWN,
                   day=day, month=day[:7], model=job["model"], channel=name, orders=0,
                   official=amount or Decimal(0), **dict.fromkeys(COUNTERS, 0))
        if amount is None:
            row["amount_pending"] = True
        if query.scope.admin:
            row["caller"] = job["caller"]
        yield [row]


def _running_tasks(conn, query):
    from server import usage_display

    scope = query.scope
    where, args = Scope(scope.projects, None).sql("project", "")
    caller_sql = _caller_sql("tasks.client_key_id") if scope.admin else "NULL"
    for tid, day, mid, project, parts in usage_display.active_parts(
            conn, where, args, query.today, member=scope.member):
        model, caller = conn.execute(f"SELECT task_model,{caller_sql} FROM tasks WHERE id=?", (tid,)).fetchone()
        base = dict(task_id=tid, day=day, month=day[:7], member=mid or UNKNOWN, project=project, orders=0)
        if scope.admin:
            base["caller"] = caller
        grouped = {}
        for part, lines in parts:
            platform = part.get("platform")
            cid = None
            if platform and part.get("lease"):
                cid = conn.execute(f"SELECT {query.channels.gateway_id} FROM (SELECT ? lease, ? platform) g",
                                   (part["lease"], platform)).fetchone()[0]
            key = channel(part["adapter"], part.get("account"))
            name = query.task_channel(key, day, platform, cid)
            own = part.get("own_source", False)
            for target, counts, official, _ in lines:
                row = grouped.setdefault((target, name, own), dict(base, model=target, channel=name, official=Decimal(0)))
                if own:
                    row.update(own_source=True, quota_usd="0.00")
                row["official"] += official
                for key, n in zip(COUNTERS, counts):
                    row[key] = row.get(key, 0) + (n or 0)
                if counts[-1] is None:
                    row["collecting"] = True
        rows = list(grouped.values())
        if not rows:
            rows.append(dict(base, model=model or UNKNOWN, channel=UNKNOWN, collecting=True,
                             official=Decimal(0), **dict.fromkeys(COUNTERS)))
        yield rows


def _running_orders(conn, query, options=None):
    """Authorized display lines only. Never pass these through orders(), totals() or CSV."""
    first = query.today[:8] + "01"
    if query.end < first or query.start > query.today or query.scope.projects == []:
        return
    for rows in chain(_running_tasks(conn, query), _running_media(conn, query)):
        day = rows[0]["day"]
        if not first <= day <= query.today:
            continue
        if options is not None and query.start <= day <= query.end:
            for row in rows:
                for key in options:
                    if key != "channel" or not channel_display.deleted(row[key]):
                        options[key].setdefault(row[key], row["task_id"])
        selected = [r for r in rows if query.matches(r)]
        if selected:
            # Exactly one order after filtering, even across retries, models and channels.
            selected[-1]["orders"] = 1
            yield selected


def _running_summary(conn, query):
    options = {key: {} for key in query.scope.dimensions[2:]}
    groups = {key: {} for key in query.scope.dimensions}
    total, month, today = {}, {}, {}

    def accumulate(bucket, line):
        for key in (*COUNTERS, "orders", "official"):
            bucket[key] = bucket.get(key, 0) + (line[key] or 0)
        for flag in ("collecting", "amount_pending"):
            if line.get(flag):
                bucket[flag] = True

    for rows in _running_orders(conn, query, options):
        for row in rows:
            accumulate(month, row)
            if row["day"] == query.today:
                accumulate(today, row)
            if not query.start <= row["day"] <= query.end:
                continue
            accumulate(total, row)
            for dim, values in groups.items():
                group = values.setdefault(row[dim], {})
                accumulate(group, row)
                for sub in DRILL.get(dim, ()):
                    child = group.setdefault("children", {}).setdefault(sub, {}).setdefault(row[sub], {})
                    accumulate(child, row)
    label = labels(conn)
    return dict(total=total, today=today, month=month, groups=groups,
                options={k: sorted(v) for k, v in options.items()},
                members={mid: label(mid, tid) for mid, tid in options["member"].items()})


def report(db, query, *, live=False):
    with snapshot(db, page=True, display=True) as conn, localcontext() as ctx:
        ctx.prec = 72
        query = query.display(conn)
        data = totals(conn, query)
        if live:
            data["running"] = _running_summary(conn, query)
        if query.scope.admin and query.settlement:
            data["settlement"] = {k: v for k, v in query.settlement[1].items() if k not in ("extended", "replay")}
        data.update(start=query.start, end=query.end, as_of=query.today, budget=query.discounts,
                    unposted_reasons={k: list(v) for k, v in usage_finance.REASONS.items()},
                    late_postings=_posting_days(conn, query), rebuild_percent=usage_rebuild.progress(conn),
                    preparing_orders=_preparing(conn, query), history_percent=usage_rebuild.history_percent(conn),
                    cumulative=_cumulative(conn, query))
        data["order_count"] = data["total"].get("orders", 0) + data["preparing_orders"]
        return public(data)


def _redact(items, hidden):
    # Apply after group/order calculations, before serializing any line or derived detail.
    if items[0]["task_id"] in hidden:
        for row in items:
            row["task_id"] = None


def _pending_page(conn, query, offset, size, reason, order_id):
    """Merge simple keys with fully evaluated retries, media and daily API rows.
    Follow orders()'s stable day / source / task ordering within one snapshot."""
    start, end = query.start, query.end

    def simple():
        for day, task, project, member, caller, bucket, platform, cid in _ledger(conn, query, start, end, False, "pending"):
            if order_id and order_id not in task:
                continue
            if reason or query.filters:
                row = json.loads(bucket)
                if reason and reason not in row["codes"]:
                    continue
                row["channel"] = query.task_channel(row["channel"], day, platform, cid)
                row.update(day=day, month=day[:7], member=member or UNKNOWN, project=project or "default", caller=caller)
                if not query.matches(row):
                    continue
            yield (-int(day.replace("-", "")), 0, task), None

    def other():
        for items in orders(conn, query, start, end, mode="complex"):
            if not next(_unposted_rows(items, reason, order_id), None):
                continue
            row = items[0]
            source = 2 if row["task_id"] is None else int(bool(row.get("media_orders")))
            yield (-int(row["day"].replace("-", "")), source, row["task_id"]), items

    keys = merge(simple(), other(), key=lambda pair: pair[0])
    page = list(islice(keys, offset, offset + size + 1))
    ids = tuple(key[2] for key, items in page if items is None)
    loaded = {items[0]["task_id"]: items for items in orders(conn, query, start, end, mode=ids)} if ids else {}
    for key, items in page:
        yield items or loaded[key[2]]


def details(db, query, page, size, unpriced, missing_usage=False, pending=False,
            unposted_reason=None, order_id=None, review_only=False, *, live=False):
    """Page by order, never split a retry across pages."""
    with snapshot(db, page=True, display=True) as conn, localcontext() as ctx:
        ctx.prec = 72
        query = query.display(conn)
        if review_only:
            if not query.review:
                return dict(page=page, more=False, orders=[])
            query.review.detail = True
        rows = []
        hidden = local_projects.hidden_order_ids(conn, query.visibility)
        extra = {}
        if live and page == 1 and not (pending or missing_usage or unpriced or review_only or order_id):
            running = []
            for lines in _running_orders(conn, query):
                if query.start <= lines[0]["day"] <= query.end:
                    _redact(lines, hidden)
                    running.extend(lines)
            if running:
                extra["running"] = running
        skip = (page - 1) * size
        if pending and not unpriced and not missing_usage and not (order_id and hidden):
            stream = _pending_page(conn, query, skip, size, unposted_reason, order_id)
            skip = 0
        else:
            stream = orders(conn, query, query.start, query.end)
        with closing(stream):
            for items in stream:
                if review_only and not any(r.get("settlement_pending") for r in items):
                    continue
                if pending:
                    # Searching a private ID must not confirm its existence.
                    if order_id and items[0]["task_id"] in hidden:
                        continue
                    filtered = list(_unposted_rows(items, unposted_reason, order_id))
                    if not filtered:
                        continue
                if missing_usage and not any(r.get("missing_orders") for r in items):
                    continue
                if unpriced and not any(r["reason"] for r in items):
                    continue
                if skip:
                    skip -= 1
                    continue
                if len(rows) == size:
                    return public(dict(page=page, more=True, orders=_mark_deleted(conn, rows), **extra))
                total = {}
                for row in items:
                    add(total, row)
                # Count retry parts with the true order ID, then mask both projections.
                _redact(items, hidden)
                if pending:
                    _redact(filtered, hidden)
                rows.append(dict(task_id=items[0]["task_id"], total=total, partial=bool(total["partial_orders"]),
                                 lines=filtered if pending else items))
        return public(dict(page=page, more=False, orders=_mark_deleted(conn, rows), **extra))


def _financial_rows(items):
    """Use the same partitions for the checklist and CSV without duplicating counts."""
    counted = False
    for row in items:
        parts = row.get("finance_lines") or [{}]
        owner = next((i for i, p in enumerate(parts) if p.get("pending_reason")), 0)
        for i, part in enumerate(parts):
            item = {k: row[k] for k in ("day", "task_id", "project", "member", "model", "channel")}
            item.update(part, partial=row.get("partial", False))
            if row.get("own_source"):
                item["own_source"] = True
            for field in ("orders", "posted_orders", "unposted_orders", "no_charge_orders", "partial_orders"):
                item[field] = row[field] if i == owner else 0
            if "caller" in row:
                item.update(caller=row["caller"], requests=part.get("requests", row["requests"] if not i else 0))
            if item.get("pending_reason") and not counted:
                item["pending_orders"] = 1
                counted = True
            yield item


def _unposted_rows(items, reason, order_id):
    if order_id and order_id not in (items[0]["task_id"] or ""):
        return
    if not any(r.get("pending_reason") for r in items):
        return
    for part in _financial_rows(items):
        if part.get("pending_reason") and (not reason or reason == part["unposted_code"]):
            yield part


def csv_field(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, str) and value.lstrip(" \t\r\n\ufeff").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _csv_rows(conn, query, kind, by, en, unposted_reason=None, order_id=None):
    query = query.display(conn, csv=True)

    lang = en if isinstance(en, str) else "en" if en else "zh"
    en = lang != "zh"

    def text(zh, english):
        return english if lang == "en" else i18n.tr(lang, zh)

    channels = {
        channel_display.DELETED: text("已删除的通道", "Deleted channels"),
        "claude_subscription": text("Claude 订阅", "Claude subscription"),
        "gpt_subscription": text("GPT 订阅", "GPT subscription"),
        "gemini_subscription": text("Gemini 订阅", "Gemini subscription"),
        "bedrock": "AWS Bedrock", "vertex": "Google Vertex AI", "foundry": "Microsoft Foundry",
        "api": text("官方 API", "Official API"), "relay": text("第三方 API", "Third-party API"),
        "image": text("图像", "Images"), "video": text("视频", "Video"), "audio": text("语音", "Audio"),
        UNKNOWN: text("未记录渠道", "Unrecorded channel"),
    }

    projects = {row[0]: row[1] for row in conn.execute("SELECT name,display_name FROM projects") if row[1]}

    caller_names = callers(conn) if query.scope.admin else {}

    def name(key, value):
        if key == "caller":
            if value == ACCOUNT_TEST:
                return text("账号测试", "Account test")
            if value == INTERNAL:
                return text("内部任务", "Internal tasks")
            return caller_names.get(value, {}).get("name", text("未记录调用方", "Unknown caller"))
        if key in ("project", "member") and value == EXTERNAL:
            return text("对外 API", "Public API")
        if key == "project":
            return projects.get(value, value)
        if key == "channel":
            if value.startswith("relay:"):
                return channels["relay"] + " · " + value[6:]
            return channels.get(value, value)
        if key == "model" and value == UNKNOWN:
            return text("未记录模型", "Unrecorded model")
        return value

    statement = query.settlement and query.settlement[1].get("statement")
    period_amounts = statement and kind == "summary" and by in ("day", "month")
    discount = period_amounts
    columns = dict(input=text("输入", "Input"), cache_read=text("缓存读", "Cache read"),
                   cache_write=text("缓存写", "Cache write"), output=text("输出", "Output"),
                   tokens=text("总 Token", "Total tokens"), orders=text("任务数", "Tasks"),
                   posted_orders=text("已入账任务数", "Posted tasks"),
                   unposted_orders=text("未入账任务数", "Unposted tasks"),
                   no_charge_orders=text("无费用任务数", "No-charge tasks"),
                   partial_orders=text("其中部分入账任务数", "Of which partially posted"),
                   pending_tokens=text("未入账 Token", "Unposted tokens"))
    columns["confirmed_discounted" if discount else "confirmed_usd"] = (
        text("预算金额 USD", "Budget amount USD") if query.scope.admin and query.settlement and not query.finance
        else text("已入账金额 USD", "Posted amount USD"))
    # Keep the price columns for a mirror admin even when sync returned no owner.
    # Statement-only sites receive settlement amounts by day or month only.
    if query.scope.admin and query.settlement and (not statement or period_amounts):
        columns.update(official_usd=text("官方原价 USD", "Official list price USD"),
                       settlement_usd=text("结算价 USD", "Settlement price USD"))
    if query.internal_owner or query.par or kind == "details":
        columns["settlement_basis"] = text("计价依据", "Pricing basis")
    columns["pending_reason_en" if en else "pending_reason"] = text("未入账原因", "Unposted reason")
    result = totals(conn, query, by) if kind == "summary" else None
    if kind == "details" or result and not any(result["total"].get(k) for k in _UNPOSTED[:3]):
        # Every use has an amount. One that failed to post still shows in its status below.
        for key in _UNPOSTED:
            columns.pop(key, None)

    def numbers(row):
        def value(key):
            if key == "pending_reason_en" and lang in ("ja", "es", "ko"):
                return " · ".join(i18n.tr(lang, s) for s in (row.get("pending_reason") or "").split(" · "))
            if key == "settlement_basis":
                basis = row.get(key) or (None if query.mirror or query.review else row.get("posting_basis"))
                label = settlement_cover.label(basis, lang) + (
                    text("（同步中）", " (syncing)") if row.get("settlement_pending") else "")
                if price := row.get("media_price"):
                    label = " · ".join((label, text("官方公开单价", "Official list price"), price["spec"],
                                        price["source"], price["checked"]))
                return label
            if key in ("confirmed_usd", "confirmed_discounted"):
                return row.get(key) or ("" if row.get("pending_reason") and not query.mirror else "0.00")
            # csv.writer leaves missing settlement amounts empty and preserves real zeros.
            return row.get(key)
        return [value(key) for key in columns]

    request_header = [text("请求数", "Requests")] if query.scope.admin else []

    def requests(row):
        return [row.get("requests", 0)] if query.scope.admin else []

    unattributed = text("未归属", "Unattributed")
    if kind == "summary":
        yield [text("名称", "Name"), *columns.values(), *request_header]
        groups = list(result["groups"][by].items())
        if by not in ("day", "month"):  # the page's order: highest cost first
            groups.sort(key=lambda item: (by == "channel" and channel_display.deleted(item[0]),
                                          -item[1].get("confirmed_discounted" if discount else "confirmed_usd", 0)))
        for key, row in groups:
            label = name(by, key)
            if by == "member" and key != EXTERNAL:
                who = result["members"][key]
                label = who["email"] or unattributed
                if who["email"] and who["name"] and who["name"] != who["email"]:
                    label = who["name"] + " " + who["email"]
            yield [label, *numbers(row), *requests(row)]
        yield [text("合计", "Total"), *numbers(result["total"]), *requests(result["total"])]
        return

    partial = text("部分入账", "Partially posted")
    member = labels(conn)
    hidden = local_projects.hidden_order_ids(conn, query.visibility)
    if kind == "unposted":
        yield [text("日期 UTC", "Date UTC"), text("任务编号", "Task ID"), text("项目", "Project"),
               text("成员", "Member"), text("模型", "Model"), text("渠道", "Channel"),
               text("Token 数", "Tokens"), text("未入账原因", "Unposted reason")]
        for items in orders(conn, query, query.start, query.end):
            _redact(items, hidden)
            for row in _unposted_rows(items, unposted_reason, order_id):
                who = member(row["member"], row["task_id"])
                why = row["pending_reason_en" if en else "pending_reason"]
                if row["partial"]:
                    why = partial + " · " + why
                yield [row["day"], row["task_id"], name("project", row["project"]),
                       who["name"] or who["email"] or (unattributed if row["task_id"] else name("member", EXTERNAL)),
                       name("model", row["model"]), name("channel", row["channel"]), row["pending_tokens"], why]
        return

    yield [text("日期 UTC", "Date UTC"), text("任务编号", "Task ID"), text("项目", "Project"),
           text("成员", "Member"), text("成员邮箱", "Member email"), text("模型", "Model"), text("渠道", "Channel"),
           *columns.values(), *([] if query.mirror else [
               text("报价日期", "Quote date"), text("单价 USD / 每百万 Token", "USD per million tokens")]),
           text("入账状态", "Posting status"), *request_header,
           *([text("调用方", "Caller")] if query.scope.admin else [])]

    for items in orders(conn, query, query.start, query.end):
        _redact(items, hidden)
        for row in _financial_rows(items):
            quotes = row.get("quotes", [])
            stamps = [q["as_of"] for q in quotes if "as_of" in q]
            rates = [", ".join(f"{k}={q[k]}" for k in usage_costs.FIELDS if k in q) for q in quotes]
            if price := row.get("media_price"):
                stamps = [price["checked"]]
                rates = [f"{price['unit']} / {text('张', 'image') if price['per'] == 'image' else text('秒', 'second') if price['per'] == 'second' else text('段', 'clip')}"]
            status = ""
            if row.get("pending_reason"):
                status = text("未入账", "Unposted") + " · " + (
                    row["pending_reason_en"] if lang == "en" else i18n.tr(lang, row["pending_reason"]))
            if row.get("confirmed_usd") is not None:
                status = text("已入账", "Posted")
                if other := row.get("priced_as"):
                    status += text(f" · 暂按 {other} 的价格", f" · Using {other} rates for now")
            if row.get("no_charge"):
                status = text("未产生费用", "No charge")
            elif row["partial"]:
                status = partial + " · " + status
            if query.mirror and query.internal_owner and row.get("tokens"):
                status = text("同步中", "Syncing") if row.get("settlement_pending") else text("已入账", "Posted")
            who = member(row["member"], row["task_id"])
            yield [row["day"], row["task_id"], name("project", row["project"]), who["name"], who["email"],
                   name("model", row["model"]), name("channel", row["channel"]) + (
                       " · " + text("自己的订阅，不扣额度", "Your subscription, no quota used")
                       if row.get("own_source") else ""), *numbers(row),
                   *([] if query.mirror else [" / ".join(stamps), " / ".join(rates)]), status, *requests(row),
                   *([name("caller", row["caller"])] if query.scope.admin else [])]


def export(db, query, kind, by, english, unposted_reason=None, order_id=None):
    """Starlette iterates this sync generator off-loop. Keep one bounded chunk and one order in memory."""
    import csv
    from io import StringIO

    yield b"\xef\xbb\xbf"
    with snapshot(db, display=True) as conn:
        rows = _csv_rows(conn, query, kind, by, english, unposted_reason, order_id)
        # Send the header and first records promptly even on a cold database.
        chunk_size = 1024
        while True:
            # Enter and exit within the same thread, even when consecutive chunks run on different threads.
            with localcontext() as ctx:
                ctx.prec = 72
                buffer = StringIO()
                writer = csv.writer(buffer)
                while buffer.tell() < chunk_size:
                    row = next(rows, None)
                    if row is None:
                        break
                    writer.writerow(map(csv_field, row))
            if not buffer.tell():
                return
            yield buffer.getvalue().encode("utf-8")
            chunk_size = 32768


def official_days(db, start, end):
    """Posted third-party receipts only, before discounts and channel multipliers.

    A frozen factor of zero means exempt. Never infer an endpoint from an editable
    channel name or re-read a provider after it was reassigned. No media credits.
    """
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    totals = {date.fromordinal(i).isoformat(): Decimal(0) for i in range(first.toordinal(), last.toordinal()+1)}
    with snapshot(db) as conn, localcontext() as ctx:
        ctx.prec = 72
        # Don't replace a good total with a partial one during a ledger rebuild.
        for row in conn.execute("SELECT DISTINCT day FROM usage_ledger WHERE day BETWEEN ? AND ? AND version!=?",
                                (start, end, usage_lines.VERSION)):
            totals.pop(row["day"], None)
        for row in conn.execute("""SELECT l.day,l.lines,r.factor FROM usage_ledger l
                JOIN site_part_rates r USING(task_id,part)
                WHERE l.day BETWEEN ? AND ? AND r.factor!='0' AND l.version=?""", (start, end, usage_lines.VERSION)):
            if row["day"] in totals:
                for line in json.loads(row["lines"]):
                    for piece in line["portions"]:
                        if not piece.get("reason") and "usd" in piece and "basis" not in piece:
                            totals[row["day"]] += Decimal(piece["usd"]) / Decimal(row["factor"])
        for day, parts in conn.execute("SELECT day,parts FROM openai_usage_finance WHERE day BETWEEN ? AND ?", (start, end)):
            if day in totals:
                for piece in json.loads(parts).values():
                    factor = piece.get("site_factor")
                    if factor and factor != "0" and not piece.get("reason") and "usd" in piece:
                        totals[day] += Decimal(piece["usd"]) / Decimal(factor)
    return {day: format(amount, "f") for day, amount in totals.items()}
