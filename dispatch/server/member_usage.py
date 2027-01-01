"""Incremental projection of reconciliation's list-price amounts.

A source is one task (all leases, channels and appends), or one member
assistant daily bucket. Terminal postings replace the running projection.
The persistent dirty keys also catch repricing by the maintenance connection.
"""
from collections import defaultdict
from decimal import Decimal, localcontext
import json

from server import entry_usage, media_prices, token_usage, usage_costs, usage_lines, usage_posting

VENDORS = ("claude", "gpt", "other")
SCHEMA = """
CREATE TABLE IF NOT EXISTS member_usage(
    source TEXT PRIMARY KEY, member_id TEXT NOT NULL, day TEXT, claude TEXT DEFAULT '0',
    gpt TEXT DEFAULT '0', other TEXT DEFAULT '0', baseline TEXT, tasks INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS member_usage_day ON member_usage(member_id,day);
CREATE TABLE IF NOT EXISTS member_usage_dirty(
    member_id TEXT, source TEXT, PRIMARY KEY(member_id,source)) WITHOUT ROWID;
"""
# No triggers on traffic tables until the mirror administrator switches on.
_TASK = """INSERT INTO member_usage_dirty SELECT member_id,source FROM member_usage
           WHERE source={task} ON CONFLICT DO NOTHING;"""
_ANSWER = """INSERT INTO member_usage(source,member_id)
    SELECT json_array(NEW.day,NEW.key_id,NEW.model,NEW.channel),a.member FROM assist_principals a
    JOIN member_quota q ON q.member_id=a.member WHERE a.key_id=NEW.key_id AND NEW.day>=substr(q.counted_from,1,10)
    AND ((SELECT enabled FROM member_quota_settings WHERE id=1) OR a.member IN (SELECT member_id FROM trial_grants))
    ON CONFLICT DO NOTHING;
    INSERT INTO member_usage_dirty SELECT member_id,source FROM member_usage
    WHERE source=json_array(NEW.day,NEW.key_id,NEW.model,NEW.channel) ON CONFLICT DO NOTHING;"""
_TRIGGERS = {
    "task": ("INSERT ON tasks WHEN NEW.kind IN ('run','media') AND NEW.internal_job IS NULL",
             """INSERT INTO member_usage(source,member_id) SELECT NEW.id,member_id FROM member_quota
                WHERE member_id=NEW.submitter_member_id AND ((SELECT enabled FROM member_quota_settings WHERE id=1)
                OR member_id IN (SELECT member_id FROM trial_grants)) ON CONFLICT DO NOTHING;"""),
    "internal": ("UPDATE OF internal_job ON tasks WHEN NEW.internal_job IS NOT NULL",
                 _TASK.format(task="NEW.id")),
    "event": ("""INSERT ON events WHEN NEW.kind='stdout' AND instr(NEW.payload,'usage')>0""",
              _TASK.format(task="NEW.task_id")),
    "model": ("""UPDATE OF run_models ON tasks WHEN NEW.run_models IS NOT OLD.run_models
                 AND EXISTS (SELECT 1 FROM member_usage WHERE source=NEW.id AND day IS NOT NULL)""",
              _TASK.format(task="NEW.id")),
    "gateway": ("INSERT ON gateway_requests",
                _TASK.format(task="(SELECT task_id FROM gateway_leases WHERE lease=NEW.lease)")),
    "finish": ("UPDATE OF finished_at ON tasks WHEN NEW.finished_at IS NOT NULL", _TASK.format(task="NEW.id")),
}
for _table, _fields in (("usage_ledger", "lines,version"), ("media_jobs", "count,seconds,model,request"),
                        ("usage_lease_reports", "report")):
    for _verb in ("INSERT", "UPDATE OF " + _fields):
        _TRIGGERS[_table + _verb.split()[0]] = (_verb + " ON " + _table, _TASK.format(task="NEW.task_id"))
# A refresh can price an open turn before the next worker message. Restrict
# this to the partial active index. Final orders react to ledger publication.
for _table in ("official_prices", "official_context_prices", "official_claude_context", "official_gemini_prices"):
    for _verb in ("INSERT", "UPDATE"):
        _TRIGGERS[_table + _verb] = (_verb + " ON " + _table, """
            INSERT INTO member_usage_dirty SELECT u.member_id,u.source
            FROM tasks t INDEXED BY active_worker_tasks CROSS JOIN member_usage u ON u.source=t.id
            WHERE t.status IN ('leased','running') AND t.kind='run' AND u.day IS NOT NULL
            ON CONFLICT DO NOTHING;""")
for _table in ("openai_usage_finance", "openai_usage_daily"):
    for _verb in ("INSERT", "UPDATE"):
        _TRIGGERS[_table + _verb] = (_verb + " ON " + _table, _ANSWER)


def watch(db, enabled):
    for name, (event, sql) in _TRIGGERS.items():
        if enabled:
            db.run(f"CREATE TRIGGER IF NOT EXISTS mq_{name} AFTER {event} BEGIN {sql} END")
        else:
            db.run(f"DROP TRIGGER IF EXISTS mq_{name}")


def install(db):
    db.conn.executescript(SCHEMA)
    # Coalesce a whole event batch/price publication into one projection per
    # changed order, before COMMIT. No UDF dependency on external writers.
    def changed():
        db.conn.quota_flush = lambda: flush(db)

    db.conn._c.create_function("mq_changed", 0, changed)
    db.run("""CREATE TEMP TRIGGER mq_changed AFTER INSERT ON main.member_usage_dirty
              BEGIN SELECT mq_changed(); END""")
    if db.quota_enabled:
        # Replace earlier unscoped trigger definitions on upgrade.
        for name in ("task", "openai_usage_financeINSERT", "openai_usage_financeUPDATE",
                     "openai_usage_dailyINSERT", "openai_usage_dailyUPDATE"):
            db.run(f"DROP TRIGGER IF EXISTS mq_{name}")
        watch(db, True)
        # Media rates ship with the application. Retry completed outputs
        # awaiting a quote after a deployment, without replaying priced jobs.
        db.run("""INSERT OR IGNORE INTO member_usage_dirty
                  SELECT u.member_id,u.source FROM media_jobs j JOIN member_usage u ON u.source=j.task_id
                  WHERE j.phase='done' AND u.day IS NULL""")
        rebuild(db)
    elif db.one("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='mq_task'"):
        # Restoring a mirror database on the primary must not enable tracking.
        watch(db, False)


def _listed(parts, *, answers=False):
    total = Decimal(0)
    for part in parts:
        # A substitute for an absent quote is not an official rate.
        if (part.get("no_charge") or part.get("reason") or part.get("gap") == "no_rate"
                or part.get("priced_as") or "usd" not in part):
            continue
        value = Decimal(part.get("official", part["usd"]))
        if answers and "basis" not in part and "official" not in part and part.get("site_factor"):
            factor = Decimal(part["site_factor"])
            if factor:
                value /= factor
        total += value
    return total


def _vendor(adapter):
    name = usage_costs.BUCKETS.get(adapter)
    return name if name in VENDORS else "other"


def _answer(db, source):
    row = db.one("""SELECT * FROM openai_usage_daily LEFT JOIN openai_usage_finance
        USING(day,key_id,model,channel) WHERE day=? AND key_id=? AND model=? AND channel=?""", *json.loads(source))
    if row:
        parts = usage_posting.post_answers(db.conn, row, entry_usage.daily_parts(row))
        return row["day"], {_vendor(row["adapter"]): _listed(parts.values(), answers=True)}, row["requests"]


def _task(db, source):
    t = db.one("SELECT * FROM tasks WHERE id=?", source)
    if not t:
        t = db.one("SELECT * FROM deleted_usage WHERE id=?", source)
    if not t:
        return
    if t.get("internal_job"):
        return None, {}, 0
    if t["kind"] == "media":
        j = db.one("SELECT * FROM media_jobs WHERE task_id=?", source)
        if not j or (t["status"] != "succeeded" and not j["count"]):
            return
        price = media_prices.quote(j["media_type"], j["model"], j["request"], j["count"], j["seconds"])
        # The media provider currently falls back to the image tariff for
        # unsupported types. This is not a quote for speech.
        if j["media_type"] in ("audio", "speech") and price.get("per") == "image":
            return
        if price.get("usd") is None:
            return
        return (t["finished_at"] or j["updated_at"])[:10], {"other": Decimal(str(price["usd"]))}, 1
    if t["finished_at"]:
        parts = db.all("SELECT adapter,lines,version FROM usage_ledger WHERE task_id=?", source)
        if not parts or any(p["version"] != usage_lines.VERSION or not p["lines"] for p in parts):
            return  # retain the last good amount through an asynchronous rebuild
    else:
        stamp = db.one("SELECT ts FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1", source)
        if not stamp:
            return
        t["finished_at"] = stamp["ts"]
        parts = token_usage.preview(db.conn, t)
    totals = defaultdict(Decimal)
    for part in parts:
        for line in json.loads(part["lines"], parse_float=Decimal):
            totals[_vendor(part["adapter"])] += _listed(line["portions"])
    return t["finished_at"][:10], totals, int(bool(totals))


def _update(db, source, *, baseline=False):
    old = db.one("SELECT * FROM member_usage WHERE source=?", source)
    if not old:
        return 0
    result = _answer(db, source) if source.startswith("[") else _task(db, source)
    if not result:
        return 0
    day, amounts, count = result
    before = [Decimal(old[k]) for k in VENDORS]
    current = [amounts.get(k, 0) for k in VENDORS]
    if baseline:
        # Preserve prior enabled periods. An already open task or daily assistant
        # bucket may contain usage from before the switch was turned on.
        skip = [a - b for a, b in zip(current, before)] + [count - old["tasks"]]
        db.run("UPDATE member_usage SET baseline=? WHERE source=?", json.dumps(skip, default=str), source)
        return 0
    if old["baseline"]:
        skip = json.loads(old["baseline"])
        current = [max(0, a - Decimal(b)) for a, b in zip(current, skip)]
        # A task spanning the switch counts once when it incurs new usage.
        count = max(0, count - skip[-1]) if source.startswith("[") else int(any(current))
    db.run("UPDATE member_usage SET day=?,claude=?,gpt=?,other=?,tasks=? WHERE source=?",
           day, *map(str, current), count, source)
    return sum(current) - sum(before)


def flush(db, member=None, *, batch=False):
    """Only indexed dirty keys. Run under the same writer lock as the admission decision."""
    sql = "SELECT member_id,source FROM member_usage_dirty"
    rows = (db.all(sql + " WHERE member_id=?", member) if member else
            db.all(sql + " LIMIT 64" if batch else sql))
    if not rows:
        return
    with localcontext() as ctx:
        ctx.prec = 80
        enabled = db.one("SELECT enabled FROM member_quota_settings WHERE id=1")
        changes = defaultdict(Decimal)
        for row in rows:
            mid, source = row["member_id"], row["source"]
            if (enabled and enabled["enabled"]) or db.one("SELECT 1 FROM trial_grants WHERE member_id=?", mid):
                changes[mid] += _update(db, source)
            db.run("DELETE FROM member_usage_dirty WHERE member_id=? AND source=?", mid, source)
        for mid, change in changes.items():
            if change:
                old = db.one("SELECT used_usd FROM member_quota WHERE member_id=?", mid)
                db.run("UPDATE member_quota SET used_usd=? WHERE member_id=?", str(Decimal(old["used_usd"]) + change), mid)
                if change < 0:
                    db.lease_wakeup.notify()


def maintain(db):
    """Drain receipts published through a separate connection even on an idle site."""
    if db.one("SELECT 1 FROM member_usage_dirty LIMIT 1"):
        with db.conn.transaction():
            flush(db, batch=True)


def rebuild(db, *, reprice=False):
    """Replay dirty receipts and rebuild the per-member totals from the source journal."""
    with db.conn.transaction(), localcontext() as ctx:
        ctx.prec = 80
        if reprice:
            db.run("INSERT OR IGNORE INTO member_usage_dirty SELECT member_id,source FROM member_usage")
        flush(db)
        totals = defaultdict(Decimal)
        for mid, claude, gpt, other in db.conn.execute("SELECT member_id,claude,gpt,other FROM member_usage"):
            totals[mid] += Decimal(claude) + Decimal(gpt) + Decimal(other)
        for row in db.all("SELECT member_id,used_usd FROM member_quota"):
            value = totals[row["member_id"]]
            if value != Decimal(row["used_usd"]):
                db.run("UPDATE member_quota SET used_usd=? WHERE member_id=?", str(value), row["member_id"])


def activate(db, today):
    watch(db, True)
    ongoing = db.all("""SELECT id source,submitter_member_id member_id FROM tasks
        WHERE status IN ('queued','leased','running') AND kind IN ('run','media') AND internal_job IS NULL
        AND submitter_member_id IN (SELECT member_id FROM member_quota)
        UNION ALL SELECT json_array(day,key_id,model,channel),member FROM openai_usage_daily
        JOIN assist_principals USING(key_id) WHERE day=? AND member IN (SELECT member_id FROM member_quota)""", today)
    with localcontext() as ctx:
        ctx.prec = 80
        for row in ongoing:
            if db.one("SELECT 1 FROM trial_grants WHERE member_id=?", row["member_id"]):
                continue
            db.run("INSERT OR IGNORE INTO member_usage(source,member_id) VALUES(?,?)", row["source"], row["member_id"])
            _update(db, row["source"], baseline=True)
