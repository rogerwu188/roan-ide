"""What a metered channel may still spend: its total, its daily limit and its expiry date.

Every request reserves money before it leaves and is settled when it ends. Reserving, and comparing with the limit,
is one transaction, so requests that arrive together cannot all use the same last dollar:

- used >= limit: refused.
- used + reserved + this one <= limit: sent.
- otherwise: sent only when no other request of the channel is open. So the limit is passed by one request at most.

What was used is read from the ledgers the usage pages also use (gateway_days, gateway_confirmed, media_jobs), so an
older version that ran in between is counted too. A request whose usage never arrived is booked at its reservation
(channel_extra). Days are UTC, as everywhere in the server's accounting.
"""
from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal

SPENT = "额度已用完"
DAILY = "今日已到上限"
EXPIRED = "已过到期日"
TIGHT = "剩余额度已为运行中的任务预留"
BUSY = "busy"
OVER = (SPENT, EXPIRED)            # the channel is finished for this order: it moves on to another source
MARKS = (80, 95, 100)
STOP = "CHANNEL_BUDGET"             # the stop reason of an order that lost its channel this way
SENDER = "channel-budget"
HISTORY = 50                       # requests the reservation looks back at
LONGEST_OUTPUT = 128000            # no history and no limit in the request
IMAGE_TOKENS = 3000
KEEP_DAYS = 62

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_requests(
 id INTEGER PRIMARY KEY, channel TEXT NOT NULL, kind TEXT, at TEXT NOT NULL, day TEXT NOT NULL,
 state TEXT NOT NULL, hold TEXT NOT NULL, usd TEXT, estimated INTEGER NOT NULL DEFAULT 0, lease INTEGER, output INTEGER);
CREATE INDEX IF NOT EXISTS channel_requests_recent ON channel_requests(channel,state,id);
CREATE TABLE IF NOT EXISTS channel_extra(
 channel TEXT, day TEXT, usd TEXT NOT NULL, PRIMARY KEY(channel,day));
CREATE TABLE IF NOT EXISTS channel_notices(
 channel TEXT, period TEXT, mark INTEGER, at TEXT, PRIMARY KEY(channel,period,mark));
"""
CENT = Decimal("0.01")
_PICTURE = re.compile(rb'(?:"data" ?: ?"|"data:[\w/+.;=-]{1,80},)[A-Za-z0-9+/=]{2000,}"')


def usd(value) -> Decimal:
    return Decimal(str(value or 0))


def reached(spent, limit) -> bool:
    """A limit in whole cents is used up when what is left would be shown as 0.00."""
    spent, limit = usd(spent), usd(limit)
    return spent >= limit or limit % CENT == 0 and spent.quantize(CENT, rounding=ROUND_HALF_UP) >= limit


def provided(channel) -> bool:
    """A channel the main site provides: its limits are known to the running process only (mirror_models)."""
    return channel.startswith("sm_")


def limited(row) -> bool:
    return row.get("total_limit_usd") is not None or row.get("daily_limit_usd") is not None


def recover(db):
    """At start: requests of a process that is gone count at their reservation. If one of them still ends (the old
    process of a rolling restart), settle() replaces the estimate."""
    for row in db.all("SELECT id,hold FROM channel_requests WHERE state='open'"):
        settle(db, row["id"], row["hold"], estimated=True)


# ---- what was used

def add(db, channel, day, amount):
    """A charge that is only estimated (a negative one takes it back)."""
    row = db.one("SELECT usd FROM channel_extra WHERE channel=? AND day=?", channel, day)
    total = max(Decimal(0), usd(row and row["usd"]) + amount)
    db.run("INSERT OR REPLACE INTO channel_extra VALUES(?,?,?)", channel, day, str(total))


def book(db, channel, day, amount, confirmed=None):
    """An actual charge (None: unknown) on the channel's day."""
    row = db.one("SELECT usd,unknown FROM gateway_days WHERE channel=? AND day=?", channel, day)
    db.run("INSERT OR REPLACE INTO gateway_days VALUES(?,?,?,?)", channel, day,
           str(Decimal(row["usd"] if row else "0") + (amount or 0)), amount is None or bool(row and row["unknown"]))
    if confirmed is not None:
        prior = db.one("SELECT usd FROM gateway_confirmed WHERE channel=? AND day=?", channel, day)
        db.run("INSERT OR REPLACE INTO gateway_confirmed VALUES(?,?,?)", channel, day,
               str(Decimal(prior["usd"] if prior else "0") + confirmed))


def extras(db, day):
    """{channel: usd booked on this day without a usage report}."""
    return {r["channel"]: usd(r["usd"]) for r in db.all("SELECT channel,usd FROM channel_extra WHERE day=?", day)}


def reported(billing):
    """The dollars one media job was charged, or None. Credits and tokens are not dollars."""
    data = json.loads(billing or "{}")
    for part in (data, data.get("billing"), data.get("usage")):
        if isinstance(part, dict):
            value = part.get("cost_usd", part.get("amount_usd"))
            if value is None and part.get("currency") == "USD":
                value = part.get("charge", part.get("cost"))
            if type(value) in (int, float) and 0 <= value < 1e15:
                return Decimal(str(value))


_MEDIA: dict = {}


def _media_used(db, channel, start):
    """Finished media jobs: the amount reported, else what was set aside for them."""
    where = "FROM media_jobs WHERE provider_id=? AND phase='done' AND updated_at>=? AND (upstream_status=2 OR budget_usd IS NOT NULL)"
    mark = db.one("SELECT COUNT(*) n, MAX(updated_at) at, MAX(rowid) last " + where, channel, start)
    if not mark["n"]:
        return Decimal(0)
    key, stamp = (id(db), channel, start), (mark["n"], mark["at"], mark["last"])
    if _MEDIA.get(key, (None,))[0] != stamp:
        total = Decimal(0)
        for job in db.all("SELECT billing,budget_usd " + where, channel, start):
            amount = reported(job["billing"])
            total += usd(job["budget_usd"]) if amount is None else amount
        if len(_MEDIA) > 200:
            _MEDIA.clear()
        _MEDIA[key] = (stamp, total)
    return _MEDIA[key][1]


def used(db, channel, start="", end=None) -> Decimal:
    """Dollars from `start` on (one day: `end` too). Of the two ledgers of a day the higher one counts: a price
    published later can only raise what was booked at an older rate."""
    span, args = " AND day>=?", [channel, start]
    if end:
        span, args = span + " AND day<=?", args + [end]
    total = _media_used(db, channel, start)
    for r in db.all(f"""SELECT d.usd,c.usd confirmed FROM gateway_days d LEFT JOIN gateway_confirmed c USING(channel,day)
                        WHERE channel=?{span}""", *args):
        total += max(usd(r["usd"]), usd(r["confirmed"]))
    for r in db.all(f"SELECT usd FROM channel_extra WHERE channel=?{span}", *args):
        total += usd(r["usd"])
    return total


def held(db, channel):
    """(dollars set aside, requests open)."""
    rows = [r["hold"] for r in db.all("""SELECT hold FROM channel_requests WHERE channel=? AND state='open' UNION ALL
                                         SELECT budget_usd FROM media_jobs WHERE provider_id=? AND phase!='done'
                                         AND budget_usd IS NOT NULL""", channel, channel)]
    return sum(map(usd, rows), Decimal(0)), len(rows)


def caps(db, row, day):
    """[(why, limit, used)] of every limit this channel has."""
    out = []
    if row.get("total_limit_usd") is not None:
        out.append((SPENT, usd(row["total_limit_usd"]), used(db, row["id"], row.get("total_from") or "")))
    if row.get("daily_limit_usd") is not None:
        out.append((DAILY, usd(row["daily_limit_usd"]), used(db, row["id"], day)))
    return out


# ---- what one request may cost

def recent(db, channel):
    """(highest cost, longest answer) of the channel's last requests."""
    row = db.one("""SELECT MAX(CAST(usd AS REAL)) usd, MAX(output) output FROM (SELECT usd,output FROM channel_requests
                    WHERE channel=? AND state='done' AND estimated=0 AND CAST(usd AS REAL)>0 ORDER BY id DESC LIMIT ?)""",
                 channel, HISTORY)
    return usd(row["usd"]), row["output"]


def input_tokens(body: bytes) -> int:
    """Never less than the real count: about 3 bytes a token. An embedded picture is not text."""
    text, pictures = _PICTURE.subn(b'""', body)
    return len(text) // 3 + pictures * IMAGE_TOKENS


def answer_tokens(data) -> int:
    """How long an answer was, for one that came without a usage report."""
    return len(json.dumps(data, ensure_ascii=False).encode()) // 3 if data else 0


def price(db, adapter, model, day, factor, size, out):
    """Dollars for `size` tokens in and `out` tokens back. Nothing known of the model: 0."""
    from server import usage_costs
    usage = dict(input_tokens=size, output_tokens=out, total_tokens=size + out)
    if adapter == "claude_code":   # everything written to the cache for an hour is the dearest input there is
        usage = dict(input_tokens=0, output_tokens=out, cache_read_input_tokens=0,
                     cache_creation=dict(ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=size))
    try:
        return usage_costs.gateway_charge(db.conn, day, adapter, model, usage, factor)[2] or Decimal(0)
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return Decimal(0)


def estimate(db, channel, adapter, model, body, data, day, factor=None):
    """(what to set aside, the input's part). The higher of the channel's recent requests and this one's own size."""
    high, longest = recent(db, channel)
    asked = next((data[k] for k in ("max_output_tokens", "max_completion_tokens", "max_tokens")
                  if type(data.get(k)) is int and data[k] > 0), LONGEST_OUTPUT)
    output = min(asked, max(2 * longest, 4096)) if longest else asked
    size = input_tokens(body)
    return max(high, price(db, adapter, model, day, factor, size, output)), price(db, adapter, model, day, factor, size, 0)


# ---- one text request

def _row(db, channel):
    """The channel with its limits as they are now."""
    if provided(channel):
        return None
    return db.one("SELECT * FROM media_providers WHERE id=?", channel)


def verdict(db, row, amount, day):
    """None: may be sent now."""
    if row.get("expires_on") and day > row["expires_on"]:
        return EXPIRED
    limits = caps(db, row, day)
    for why, limit, spent in limits:
        if reached(spent, limit):
            return why
    if limits:
        reserved, n = held(db, row["id"])
        if n and any(spent + reserved + amount > limit for _, limit, spent in limits):
            return BUSY


def reserve(s, ch, kind, amount, lease=None):
    """(reservation id, None), or (None, why not). One transaction."""
    db, at = s.db, s.now()
    with db.conn.transaction():
        if why := verdict(db, _row(db, ch["id"]) or ch, amount, at[:10]):
            return None, why
        cur = db.run("INSERT INTO channel_requests(channel,kind,at,day,state,hold,lease) VALUES(?,?,?,?,'open',?,?)",
                     ch["id"], kind, at, at[:10], str(amount), lease)
        if not cur.lastrowid % 500:
            db.run("DELETE FROM channel_requests WHERE state='done' AND at<?", s.now(-KEEP_DAYS * 86400))
        return cur.lastrowid, None


def settle(db, rid, amount, *, estimated=False, output=None):
    """Replace a reservation. An actual amount is booked in gateway_days by the caller, an estimate here.
    A later actual amount replaces an estimate; nothing replaces an actual one."""
    with db.conn.transaction():
        row = db.one("SELECT * FROM channel_requests WHERE id=?", rid)
        if not row or row["state"] == "done" and (not row["estimated"] or estimated):
            return False
        if row["state"] == "done":
            add(db, row["channel"], row["day"], -usd(row["usd"]))
        db.run("UPDATE channel_requests SET state='done',usd=?,estimated=?,output=? WHERE id=?",
               str(usd(amount)), int(estimated), output, rid)
        if estimated and usd(amount):
            add(db, row["channel"], row["day"], usd(amount))
        if row["lease"] is not None and usd(amount):
            db.run("UPDATE source_leases SET usd=CAST(COALESCE(usd,0) AS REAL)+? WHERE lease=?", float(amount), row["lease"])
        return True


# ---- can the channel take another order

def running(db, channel):
    from server import app as s
    prefix = f"ch:{channel}:"
    row = db.one("""SELECT COUNT(*) n FROM tasks WHERE kind='run' AND status IN ('leased','running')
                    AND substr(source_id,1,?)=?""", len(prefix), prefix)
    return row["n"] + sum(n for source, n in s.openai_entry.direct_running().items() if source.startswith(prefix))


def closed(db, ch, day):
    """Why no new order may start on this channel, or None."""
    if ch.get("expires_on") and day > ch["expires_on"]:
        return EXPIRED
    if not limited(ch):
        return None
    limits = caps(db, ch, day)
    for why, limit, spent in limits:
        if reached(spent, limit):
            return why
    each = recent(db, ch["id"])[0]
    reserved = max(held(db, ch["id"])[0], running(db, ch["id"]) * each if each else 0)
    if reserved and any(limit - spent < reserved for _, limit, spent in limits):
        return TIGHT


# ---- pictures and videos

def media_known(db, channel, model=None):
    """The most one job (of this model) has been charged in dollars lately, or None. There is no official price list
    for pictures and videos here, so a channel's own reports are the only rate."""
    where, args = ("AND model=?", [model]) if model else ("", [])
    rows = db.all(f"""SELECT billing FROM media_jobs WHERE provider_id=? {where} AND phase='done' AND upstream_status=2
                      AND billing IS NOT NULL ORDER BY updated_at DESC LIMIT ?""", channel, *args, HISTORY)
    return max((x for r in rows if (x := reported(r["billing"])) is not None), default=None)


def media_enter(s, tid):
    """Set the job's money aside before it is sent. None: go ahead."""
    db = s.db
    with db.conn.transaction():
        job = db.one("SELECT provider_id,model,budget_usd FROM media_jobs WHERE task_id=?", tid)
        if job["budget_usd"] is not None:
            return None
        row = db.one("SELECT * FROM media_providers WHERE id=?", job["provider_id"])
        if not row:
            return None
        amount = media_known(db, row["id"], job["model"]) or Decimal(0)
        if why := verdict(db, row, amount, s.now()[:10]):
            return why
        db.run("UPDATE media_jobs SET budget_usd=? WHERE task_id=?", str(amount), tid)


def media_unknown(s, tid):
    """The request was sent and no answer came: it may have been charged, whatever a retry costs."""
    with s.db.conn.transaction():
        job = s.db.one("SELECT provider_id,budget_usd FROM media_jobs WHERE task_id=?", tid)
        if job and usd(job["budget_usd"]):
            add(s.db, job["provider_id"], s.now()[:10], usd(job["budget_usd"]))


def media_done(db, tid):
    """After a job closed: money set aside for one that was certainly not charged is free again."""
    db.run("""UPDATE media_jobs SET budget_usd=NULL WHERE task_id=? AND phase='done' AND budget_usd IS NOT NULL AND NOT
              (COALESCE(upstream_status,0)=2 OR upstream_task_id IS NOT NULL AND COALESCE(upstream_status,0) NOT IN (3,4))""", tid)


# ---- the view and the notices

def view(db, row, day):
    if row.get("total_limit_usd") is None:
        return {"total_limit_usd": None, "used_usd": None, "used_pct": None}
    limit, spent = usd(row["total_limit_usd"]), used(db, row["id"], row.get("total_from") or "")
    return {"total_limit_usd": float(limit), "used_usd": float(round(spent, 4)),
            "used_pct": float(min(Decimal(100), round(spent * 100 / limit, 2))) if limit else 100.0}


def notify(s, channel):
    """80, 95 and 100 percent, once each for one total. Never part of a request's own bookkeeping."""
    db = s.db
    row = _row(db, channel)
    if not row or not row.get("total_limit_usd"):
        return []
    limit, spent = usd(row["total_limit_usd"]), used(db, channel, row.get("total_from") or "")
    period, sent = f"{limit.normalize():f}|{row.get('total_from') or ''}", []
    more_hint = "请联系平台增加额度" if provided(channel) else "请在「模型接入」中提高总额度"
    for mark in MARKS:
        if spent * 100 < limit * mark and not (mark == 100 and reached(spent, limit)):
            break
        with db.conn.transaction():
            if not db.run("INSERT OR IGNORE INTO channel_notices VALUES(?,?,?,?)", channel, period, mark, s.now()).rowcount:
                continue
            who, spent_usd, limit_usd = row["name"], f"{spent:,.2f}", f"{limit:,.2f}"
            title = f"{who} 额度已用完" if mark == 100 else f"{who} 额度已用 {mark}%"
            text = (f"{who} 已用 {spent_usd} / {limit_usd} 美元。任务已切换至其他来源。{more_hint}。" if mark == 100
                    else f"{who} 已用 {spent_usd} / {limit_usd} 美元。额度用完后将自动停用该通道并切换来源。")
            _admins(s, title, text)
            sent.append(mark)
    return sent


def _admins(s, title, text):
    for m in s.db.all("SELECT instance_id FROM members WHERE project=? AND role='admin'", s.project()):
        tid = s.receipts.system_ticket(s.db, s.now(), s.project(), m["instance_id"], title, text, SENDER)
        s.personal_inbox.address(s.get_task(tid), system=True, push=True)


def tell_fault(s, channel, fault):
    """The channel has no money left, or its key is refused: said once a day, orders go to other sources meanwhile."""
    try:
        now = s.now()
        with s.db.conn.transaction():
            row = s.db.one("SELECT name FROM media_providers WHERE id=?", channel)
            if row and s.db.run("INSERT OR IGNORE INTO channel_notices VALUES(?,?,?,?)", channel, f"{fault}|{now[:10]}", 0, now).rowcount:
                what, act = (("余额不足", "充值后将在 15 分钟内自动恢复") if fault == "api_balance"
                             else ("密钥被拒", "请在「模型接入」中更新密钥"))
                _admins(s, f"{row['name']} {what}", f"{row['name']} 返回{what}，任务已切换至其他来源。{act}，"
                        "也可在「模型接入」中测试连接以立即恢复。")
    except Exception as exc:   # a notice must never fail the answer it is about
        print("channel fault notice failed:", type(exc).__name__)


def tell_model(s, channel, want, got):
    """The channel answers with another model than the one asked for: said once for each pair."""
    try:
        with s.db.conn.transaction():
            row = s.db.one("SELECT name FROM media_providers WHERE id=?", channel)
            if row and s.db.run("INSERT OR IGNORE INTO channel_notices VALUES(?,?,?,?)", channel, f"model|{want}|{got}", 0, s.now()).rowcount:
                _admins(s, f"{row['name']} 返回的模型与请求不符", f"{row['name']} 请求模型 {want}，实际返回 {got}。费用仍按 {want} 计算，"
                        "请向服务商核实。")
    except Exception as exc:   # a notice must never fail the answer it is about
        print("channel model notice failed:", type(exc).__name__)


def notify_quietly(s, channel):
    try:
        return notify(s, channel)
    except Exception as exc:   # a notice must never undo or fail what was just paid for
        print(f"channel notice error: {type(exc).__name__}", flush=True)
        return []
