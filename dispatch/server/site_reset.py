"""The mirror's display window. Only presentation readers get these TEMP views.

The writer, maintenance readers and the site's upstream accounting never get a
view. A reader is bound to one window for its lifetime, including cached pages.
"""
from __future__ import annotations

import json
import re
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal, localcontext

SCHEMA = """
CREATE TABLE IF NOT EXISTS site_resets(owner TEXT PRIMARY KEY, since TEXT, actor TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS site_reset_log(
    id INTEGER PRIMARY KEY, owner TEXT NOT NULL, since TEXT, actor TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS site_reset_owner ON site_reset_log(owner,id);
CREATE TABLE IF NOT EXISTS mirror_window(owner TEXT PRIMARY KEY, since TEXT, posting INTEGER);
CREATE TABLE IF NOT EXISTS display_base_internal_requests(
    since TEXT, request_hash TEXT, event TEXT, PRIMARY KEY(since,request_hash)) WITHOUT ROWID;
"""

# Created lazily, only on mirrors that receive a reset. No payloads or secrets.
DAILY = {
    "openai_usage_daily": "day,key_id,model,channel",
    "openai_usage_finance": "day,key_id,model,channel",
    "openai_usage_reprice": "day,key_id,model,channel,tokens,basis",
    "project_token_days": "project,day",
    "public_task_usage": "key_id,day",
}
LIVE = {
    "adapter_usage": ("host,adapter", "used_tasks,used_tokens"),
    "gemini_personal_used": ("member_id,worker_id", "used_tasks,used_tokens"),
    "project_tokens": ("project,host,adapter", "tokens"),
}


def _baseline(db, table, key, columns, where="", *args):
    base = "display_base_" + table
    db.run(f"CREATE TABLE IF NOT EXISTS {base} AS SELECT {columns} FROM {table} WHERE 0")
    db.run(f"CREATE UNIQUE INDEX IF NOT EXISTS {base}_key ON {base}({key})")
    db.run(f"DELETE FROM {base}")
    db.run(f"INSERT INTO {base} SELECT {columns} FROM {table} {where}", *args)


def _finance_baseline(db, day):
    from server.entry_usage import daily_parts
    db.run("""CREATE TABLE IF NOT EXISTS display_base_postings(
        id INTEGER PRIMARY KEY, requests INTEGER, tokens INTEGER, usd TEXT)""")
    db.run("DELETE FROM display_base_postings")
    # The next answer upgrades a legacy rollup to parts. Capture the same
    # representation now so that this upgrade cannot resurrect old requests.
    for row in db.all("""SELECT * FROM display_base_openai_usage_daily
            LEFT JOIN display_base_openai_usage_finance USING(day,key_id,model,channel)
            WHERE parts IS NULL"""):
        db.run("INSERT INTO display_base_openai_usage_finance VALUES(?,?,?,?,?)",
               day, row["key_id"], row["model"], row["channel"], json.dumps(daily_parts(row), default=str))


def reposted(conn, identity, settle, charge, tokens, posting):
    """Follow an old pending batch into its new bucket, using the posted unit
    amount. Only the part pending at handover belongs to the display baseline."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='display_base_openai_usage_reprice'").fetchone():
        return
    row = conn.execute("""SELECT r.n,f.parts FROM display_base_openai_usage_reprice r
        JOIN display_base_openai_usage_finance f USING(day,key_id,model,channel)
        WHERE (day,key_id,model,channel,tokens,basis)=(?,?,?,?,?,?)
        AND EXISTS (SELECT 1 FROM mirror_window WHERE since IS NOT NULL)""", identity).fetchone()
    if not row:
        return
    n, raw = row
    parts = settle({"parts": raw}, n)
    conn.execute("""UPDATE display_base_openai_usage_finance SET parts=?
        WHERE (day,key_id,model,channel)=(?,?,?,?)""", (parts, *identity[:4]))
    conn.execute("""DELETE FROM display_base_openai_usage_reprice
        WHERE (day,key_id,model,channel,tokens,basis)=(?,?,?,?,?,?)""", identity)
    if posting is not None:
        conn.execute("INSERT INTO display_base_postings VALUES(?,?,?,?)",
                     (posting, n, tokens*n, str(charge*n)))
    return n, conn.execute("SELECT since FROM mirror_window").fetchone()[0]


def _live_baselines(db, since):
    from server import token_usage
    for table, (key, counters) in LIVE.items():
        _baseline(db, table, key, key + "," + counters)

    def retain(task, project, host, adapter, n, orders=0):
        db.run("""UPDATE display_base_project_tokens SET tokens=max(0,tokens-?)
                  WHERE project=? AND host=? AND adapter=?""", n, project, host, adapter)
        db.run("""UPDATE display_base_adapter_usage SET used_tokens=max(0,used_tokens-?),
                  used_tasks=max(0,used_tasks-?) WHERE host=? AND adapter=?""", n, orders, host, adapter)
        if adapter == "gemini":
            db.run("""UPDATE display_base_gemini_personal_used SET used_tokens=max(0,used_tokens-?),
                      used_tasks=max(0,used_tasks-?) WHERE member_id=? AND worker_id=?""",
                   n, orders, task["submitter_member_id"], task["worker_id"])

    # Live counters advance on stdout, before settlement. Leave all of each
    # open task's leases in view, even tokens already seen before the cutoff.
    active = db.conn.execute("""SELECT id,project,worker_id,adapter,submitter_member_id FROM tasks
        WHERE kind='run' AND status IN ('queued','leased','running')""")
    for task in active:
        for totals in token_usage.task_totals(db.conn, [task]):
            retain(task, *totals)

    # A task may settle between the primary commit and the mirror's next
    # exchange. Its completed parts also belong to the new window.
    for row in db.all("""SELECT k.project,k.host,k.adapter,k.day,
            COALESCE(t.submitter_member_id,d.submitter_member_id) submitter_member_id,
            COALESCE(t.worker_id,d.worker_id) worker_id,
            SUM(COALESCE(k.tokens,0)) tokens,SUM(k.orders) orders FROM task_tokens k
            LEFT JOIN tasks t ON t.id=k.task_id LEFT JOIN deleted_usage d ON d.id=k.task_id
            WHERE k.day>=? AND COALESCE(t.finished_at,d.finished_at)>=?
            GROUP BY 1,2,3,4,5,6""", since[:10], since):
        retain(row, row["project"], row["host"], row["adapter"], row["tokens"], row["orders"] or 0)
        db.run("""UPDATE display_base_project_token_days SET tokens=max(0,tokens-?)
            WHERE project=? AND day=?""", row["tokens"], row["project"], row["day"])


def primary(db, owner):
    row = db.one("SELECT since FROM site_resets WHERE owner=?", owner)
    return row and row["since"]


def _internal_baseline(db, since, *, reset):
    """Capture the journal cursor and pre-cut requests in the same transaction."""
    from server.entry_vouchers import _digest
    # A legacy snapshot without a cursor can only admit later increments.
    # Earlier receive() also created windows with a cursor but no request
    # joins. Recover those from retained records without advancing the cursor.
    if reset or not db.one("SELECT 1 FROM display_base_internal WHERE since=?", since):
        db.run("""INSERT OR REPLACE INTO display_base_internal
                  SELECT ?,COALESCE(MAX(id),0) FROM internal_events""", since)
    if reset:
        db.run("DELETE FROM display_base_internal_requests")
    elif db.one("SELECT 1 FROM display_base_internal_requests WHERE since=? LIMIT 1", since):
        return
    # Retain opaque joins for delayed single calls and metered attempts.
    # The access records themselves can expire before the next report.
    for rid, in db.conn.execute("""SELECT id FROM openai_requests
            WHERE at>=? AND at<? AND usage_recorded=0""", (since[:10], since)):
        db.run("INSERT INTO display_base_internal_requests VALUES(?,?,?)", since,
               _digest("request", rid), _digest("api", _digest("call", rid, None)))
    # A paid attempt doesn't rule out another reservation for that request.
    db.run("""INSERT INTO display_base_internal_requests
              SELECT ?,metered_hash,NULL FROM openai_requests
              WHERE at>=? AND at<? AND usage_recorded=1 AND metered_hash IS NOT NULL""",
           since, since[:10], since)


def migrate_internal(db, owner):
    """In the schema transaction, before even synchronous receipt backfill."""
    row = db.one("SELECT since FROM mirror_window WHERE owner=?", owner)
    since = row and row["since"]
    if since:
        _internal_baseline(db, since, reset=False)
    return since


def load(db, owner):
    # The mirror registration may first become available after schema setup.
    with db.conn.transaction():
        since = migrate_internal(db, owner)
    db.conn.display_since = since


def _task_filter(since):
    return f"COALESCE(finished_at,'~') >= '{since}' AND (kind!='inbox' OR created_at >= '{since}')"


def receive(db, owner, since):
    """Inside the policy transaction, once per new timestamp, including after restart."""
    if since == db.conn.display_since:
        return
    from server import entry_access
    entry_access.flush_polls(db)
    db.run("DROP INDEX IF EXISTS display_calendar")
    if since is not None:
        # Only canonical UTC wire timestamps can become SQL literals.
        if not isinstance(since, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", since):
            raise ValueError("invalid UTC timestamp")
        datetime.fromisoformat(since[:-1])
        # Only mirrors using a window need this covering index. Reuse it across
        # resets, including when the compact usage_runs backfill is unfinished.
        db.run("CREATE INDEX IF NOT EXISTS display_task_finish ON tasks(kind,COALESCE(finished_at,'~'),id)")
        db.run(f"""CREATE INDEX display_calendar ON tasks(created_at,title,id,submitter,kind,finished_at,project)
                   WHERE {_task_filter(since)}""")
        for table, key in DAILY.items():
            _baseline(db, table, key, "*", "WHERE day=?", since[:10])
        _finance_baseline(db, since[:10])
        _internal_baseline(db, since, reset=True)
        _live_baselines(db, since)
    # A mirror DB holds only one set of baselines, tied to its registration.
    db.run("DELETE FROM mirror_window")
    db.run("""INSERT INTO mirror_window VALUES(?,?,(
        SELECT COALESCE(MAX(id),0) FROM usage_late_postings))""", owner, since)

    def committed():
        db.conn.display_since = since
        db.clear_console()

    db.conn.after_commit(committed)


def display(db):
    """For synchronous list operations that also run outside the console page cache."""
    return db.conn.reading(display=True) if getattr(getattr(db, "conn", None), "display_since", None) else nullcontext()


def visible_time(db, value):
    since = getattr(getattr(db, "conn", None), "display_since", None)
    return value if not since or value and value >= since else None


def ledger_period(conn, start, end):
    # The first branch of the ledger view already seeks past the entire
    # boundary day. A weaker lower bound from BETWEEN would undo that seek.
    if isinstance(conn, Reader) and start <= conn.since[:10]:
        return "l.day <= ?", (end,)
    return "l.day BETWEEN ? AND ?", (start, end)


def guard_days(conn, today):
    # Closed-day guards have no timestamps. Rescan just the cut day using
    # the task view, since the aggregate for that date was excluded.
    days = [today]
    if isinstance(conn, Reader) and conn.since[:10] < today:
        days.append(conn.since[:10])
    return days


def _money(current, before):
    if before is None:
        return current
    with localcontext() as ctx:
        ctx.prec = 72
        delta = Decimal(current or 0) - Decimal(before)
        return str(delta) if delta > 0 else None


def _parts(raw, before, *, hashed=False):
    """Finance buckets include pending reasons, counts and exact decimal money."""
    if not before:
        return raw
    parts = json.loads(raw)
    baseline = json.loads(before)
    if hashed:
        from server.entry_vouchers import _digest
        baseline = {k: baseline[h] for k in parts if (h := _digest("line", k)) in baseline}
    for key, old in baseline.items():
        part = parts.get(key)
        if not part:
            continue
        part["requests"] -= old["requests"]
        if part["requests"] <= 0:
            del parts[key]
            continue
        part["counts"] = [None if a is None else a - (b or 0) for a, b in zip(part["counts"], old["counts"])]
        if "usd" in old:
            part["usd"] = _money(part.get("usd"), old["usd"]) or "0"
    return json.dumps(parts)


class _Delayed:
    """Extra display deductions for verified single calls missing from the old rollup."""
    def __init__(self):
        self.counts = [0] * 5
        self.parts = {}
        self.daily = {}

    def step(self, line, proof, covered, posting):
        proof = json.loads(proof)
        tokens = proof["tokens"]
        counts = [tokens[0], tokens[2], sum(tokens[3:7]), tokens[1], sum(tokens[:7])]
        part = self.parts.setdefault(line, dict(requests=0, counts=[0]*5, usd=Decimal(0)))
        part["requests"] += 1
        for i, n in enumerate(counts):
            self.counts[i] += n
            part["counts"][i] += n
        with localcontext() as ctx:
            ctx.prec = 72
            amount = Decimal(covered)
            part["usd"] += amount
            if posting is None:  # Late price postings update finance only.
                # Match entry_usage._append even when a fallback quote is
                # verified for settlement. The two columns can share a bucket.
                column = "estimated_usd" if proof.get("fallback") else "usd"
                self.daily[column] = self.daily.get(column, 0) + amount

    def finalize(self):
        return json.dumps(dict(counts=self.counts, parts=self.parts, **self.daily), default=str)


def _delayed_views(conn, at, day):
    from server.entry_vouchers import _digest
    conn.create_function("display_digest", -1, _digest, deterministic=True)
    conn.create_aggregate("display_deductions", 4, _Delayed)
    conn.create_function("display_deduct_parts", 2, lambda raw, old: _parts(raw, old, hashed=True))
    # Already counted batches follow reposted() and hidden_since. Only match
    # single calls that were still missing from the original rollup.
    yield "display_delayed", f"""SELECT e.* FROM main.internal_events e
        WHERE e.owner=(SELECT owner FROM main.mirror_window WHERE since={at})
        AND e.id>(SELECT last_id FROM main.display_base_internal WHERE since={at})
        AND e.day={day} AND e.hidden_since IS NOT {at} AND e.event IN (
            SELECT event FROM main.display_base_internal_requests WHERE since={at} AND event IS NOT NULL
            UNION ALL SELECT display_digest('api',v.call_hash) FROM main.display_base_internal_requests r
            JOIN main.openai_usage_vouchers v USING(request_hash) WHERE r.since={at})"""
    yield "display_deductions_by_bucket", """SELECT bucket,count(*) n,
        display_deductions(line,proof,covered,posting) old FROM display_delayed GROUP BY bucket"""
    join = f"""LEFT JOIN display_deductions_by_bucket b ON d.day={day}
        AND b.bucket=display_digest('bucket',d.day,d.key_id,d.model,d.channel)"""
    yield "display_adjusted_daily", f"""SELECT d.day,d.key_id,d.model,d.channel,d.adapter,
        d.requests-COALESCE(n,0) requests,
        d.input_tokens-COALESCE(json_extract(old,'$.counts[0]'),0) input_tokens,
        d.cache_read-COALESCE(json_extract(old,'$.counts[1]'),0) cache_read,
        d.cache_write-COALESCE(json_extract(old,'$.counts[2]'),0) cache_write,
        d.output_tokens-COALESCE(json_extract(old,'$.counts[3]'),0) output_tokens,
        display_money(d.usd,json_extract(old,'$.usd')) usd,
        display_money(d.estimated_usd,json_extract(old,'$.estimated_usd')) estimated_usd
        FROM main.openai_usage_daily d {join}"""
    yield "display_adjusted_finance", f"""SELECT d.day,d.key_id,d.model,d.channel,
        display_deduct_parts(d.parts,json_extract(old,'$.parts')) parts
        FROM main.openai_usage_finance d {join}"""


def _views(conn, since, delayed):
    for table, (keys, counters) in LIVE.items():
        cols = []
        for _, name, *_ in conn.execute(f"PRAGMA main.table_info({table})"):
            if name in counters.split(","):
                cols.append(f"max(0,COALESCE(d.{name},0)-COALESCE(b.{name},0)) AS {name}")
            else:
                cols.append(f'd."{name}"')
        where = " WHERE d.tokens>COALESCE(b.tokens,0)" if table == "project_tokens" else ""
        yield table, (f"SELECT {','.join(cols)} FROM main.{table} d "
                      f"LEFT JOIN display_base_{table} b USING({keys}){where}")
    at, day = f"'{since}'", f"'{since[:10]}'"
    daily, finance = "main.openai_usage_daily", "main.openai_usage_finance"
    posting_filter = ""
    if delayed:
        yield from _delayed_views(conn, at, day)
        daily, finance = "display_adjusted_daily", "display_adjusted_finance"
        posting_filter = "AND l.id NOT IN (SELECT posting FROM display_delayed WHERE posting IS NOT NULL)"
    # Inbox tickets are messages, even if never acknowledged. Runs and media
    # settle on finished_at, including all leases of an in-flight task.
    finished = f"COALESCE(finished_at,'~') >= {at}"
    yield "tasks", f"SELECT rowid,* FROM main.tasks WHERE {_task_filter(since)}"
    yield "display_calendar_rows", f"""SELECT rowid,* FROM main.tasks INDEXED BY display_calendar
        WHERE {_task_filter(since)}"""
    yield "deleted_usage", f"SELECT * FROM main.deleted_usage WHERE {finished}"
    yield "usage_runs", f"SELECT * FROM main.usage_runs WHERE {finished}"
    # Settlement day is the UTC finish day. A non-correlated list is built
    # once per statement, without fetching wide task rows for old orders.
    boundary = f"""SELECT id FROM main.tasks
        WHERE kind='run' AND {finished} AND COALESCE(finished_at,'~') < '{since[:10]}Z'
        UNION ALL SELECT id FROM main.deleted_usage WHERE kind='run' AND {finished}
        AND COALESCE(finished_at,'~') < '{since[:10]}Z'"""
    for table in ("task_tokens", "usage_ledger"):
        yield table, f"""SELECT * FROM main.{table} k WHERE k.day > {day}
            UNION ALL SELECT * FROM main.{table} k WHERE k.day={day} AND k.task_id IN ({boundary})"""
    yield "project_token_days", f"""SELECT d.project,d.day,d.tokens-COALESCE(b.tokens,0) tokens
        FROM main.project_token_days d LEFT JOIN display_base_project_token_days b USING(project,day)
        WHERE d.day >= {day} AND d.tokens>COALESCE(b.tokens,0)"""
    yield "usage_guard_days", f"SELECT * FROM main.usage_guard_days WHERE day > {day}"
    yield "usage_late_postings", f"""SELECT l.id,l.posted_day,l.day,l.task_id,l.part,l.adapter,l.model,
        display_money(l.usd,b.usd) usd,l.tokens-COALESCE(b.tokens,0) tokens,l.caller,l.channel,
        l.requests-COALESCE(b.requests,0) requests FROM main.usage_late_postings l
        LEFT JOIN display_base_postings b ON b.id=l.id WHERE l.day >= {day} {posting_filter} AND
        (l.task_id IS NOT NULL OR l.day > {day} OR
         (l.id>(SELECT posting FROM mirror_window WHERE since={at}) AND l.requests>COALESCE(b.requests,0)))"""
    yield "openai_usage_daily", f"""SELECT d.day,d.key_id,d.model,d.channel,d.adapter,
        d.requests-COALESCE(b.requests,0) requests,
        d.input_tokens-COALESCE(b.input_tokens,0) input_tokens,
        d.cache_read-COALESCE(b.cache_read,0) cache_read,
        d.cache_write-COALESCE(b.cache_write,0) cache_write,
        d.output_tokens-COALESCE(b.output_tokens,0) output_tokens,
        display_money(d.usd,b.usd) usd,display_money(d.estimated_usd,b.estimated_usd) estimated_usd
        FROM {daily} d LEFT JOIN display_base_openai_usage_daily b USING(day,key_id,model,channel)
        WHERE d.day >= {day} AND d.requests>COALESCE(b.requests,0)"""
    yield "openai_usage_finance", f"""SELECT d.day,d.key_id,d.model,d.channel,display_parts(d.parts,b.parts) parts
        FROM {finance} d LEFT JOIN display_base_openai_usage_finance b USING(day,key_id,model,channel)
        WHERE d.day >= {day}"""
    yield "public_task_usage", f"""SELECT d.key_id,d.day,d.requests-COALESCE(b.requests,0) requests,d.last_used_at
        FROM main.public_task_usage d LEFT JOIN display_base_public_task_usage b USING(key_id,day)
        WHERE d.last_used_at >= {at}"""
    yield "openai_requests", f"SELECT rowid,* FROM main.openai_requests WHERE at >= {at}"
    for table in ("safety_events", "assist_events", "entry_access"):
        yield table, f"SELECT * FROM main.{table} WHERE at >= {at}"
    yield "assist_conversations", f"SELECT rowid,* FROM main.assist_conversations WHERE updated_at >= {at}"
    yield "project_sessions", f"""SELECT * FROM main.project_sessions p WHERE
        created_at >= {at} OR last_task_at >= {at} OR closed_at >= {at} OR
        EXISTS (SELECT 1 FROM tasks t WHERE t.session_key='ps:'||p.project||'/'||p.name)"""
    yield "inbox_sessions", f"SELECT * FROM main.inbox_sessions WHERE last_poll_at >= {at}"
    yield "inbox_staff", f"""SELECT * FROM main.inbox_staff i WHERE created_at >= {at} OR revived_at >= {at}
        OR target IN (SELECT target FROM inbox_sessions)
        OR EXISTS (SELECT 1 FROM tasks t WHERE t.kind='inbox' AND t.target=i.target
                   AND COALESCE(t.project,'default')=i.project)"""
    yield "merge_requests", """SELECT rowid,* FROM main.merge_requests m
        WHERE EXISTS (SELECT 1 FROM tasks t WHERE t.id=m.task_id)"""
    yield "cloud_objects", f"""SELECT * FROM main.cloud_objects c WHERE
        EXISTS (SELECT 1 FROM tasks t WHERE t.id=c.task) OR (created_at >= {at}
        AND NOT EXISTS (SELECT 1 FROM main.tasks t WHERE t.id=c.task))"""


# SQLite cannot apply INDEXED BY to a view. Drop just the planner hints for
# shadowed tables, leaving all conditions (and hints on other tables) intact.
_HINT = re.compile(r"\bINDEXED BY (?:access_ip|tasks_calendar|recent_successes|tasks_run_use|active_worker_tasks|usage_active_(?:member|media)|"
                   r"queued_runs|queued_run_pins|queued_system_pins|queued_continuations|merge_requests_pending|"
                   r"usage_ledger_(?:version|summary|complex))\b")


class Reader:
    def __init__(self, conn, since):
        self.conn, self.since = conn, since
        self._delayed = conn.execute("SELECT 1 FROM display_base_internal_requests WHERE since=? LIMIT 1",
                                     (since,)).fetchone()
        self._delayed_ids = None
        conn.create_function("display_money", 2, _money)
        conn.create_function("display_parts", 2, _parts)
        conn.execute("PRAGMA query_only=OFF")
        try:
            for table, query in _views(conn, since, self._delayed):
                conn.execute(f"CREATE TEMP VIEW {table} AS {query}")
        finally:
            conn.execute("PRAGMA query_only=ON")

    def delayed_ids(self):
        # attach() is called per bucket. Resolve the opaque joins only once
        # per read snapshot, never across transactions on a cached page reader.
        if not self._delayed:
            return ()
        if self._delayed_ids is None or not self.conn.in_transaction:
            self._delayed_ids = {r[0] for r in self.conn.execute("SELECT id FROM display_delayed")}
        return self._delayed_ids

    def execute(self, sql, args=()):
        if sql == "BEGIN":
            self._delayed_ids = None
        if "INDEXED BY" in sql:
            sql = sql.replace("FROM tasks INDEXED BY tasks_calendar", "FROM display_calendar_rows")
            sql = _HINT.sub("", sql)
        elif "FROM tasks GROUP BY 1" in sql:
            # The project menu counts all visible tasks on every page.
            sql = sql.replace("FROM tasks GROUP BY 1", "FROM display_calendar_rows GROUP BY 1")
        return self.conn.execute(sql, args)

    def __getattr__(self, name):
        return getattr(self.conn, name)


def receipts(db):
    """Receipt cursor validation and acknowledgements still use every row."""
    since = getattr(getattr(db, "conn", None), "display_since", None)
    if not since:
        return "", ()
    return """ AND ts>=? AND NOT EXISTS (
        SELECT 1 FROM tasks t WHERE t.id=task_id AND t.finished_at<?)""", (since, since)


def filter_directories(db, projects):
    """Keep real capacity, including bytes owned by hidden tasks."""
    if not getattr(getattr(db, "conn", None), "display_since", None):
        return

    def base(item):
        return re.sub(r"-retry-[0-9]+$", "", item["name"])

    names = {base(item) for project in projects for item in project["top"]}
    if not names:
        return
    with display(db):
        hidden = {r["id"] for r in db.all("""SELECT id FROM main.tasks WHERE id IN (SELECT value FROM json_each(?))
            AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=main.tasks.id)""", json.dumps(list(names)))}
        if any(n.startswith("s_") for n in names):
            from common.sessions import session_dir_name
            visible = {session_dir_name(r["session_key"]) for r in db.all(
                "SELECT DISTINCT session_key FROM tasks WHERE session_key IS NOT NULL")}
            hidden.update(n for n in names if n.startswith("s_") and n not in visible)
    for project in projects:
        project["top"] = [item for item in project["top"] if base(item) not in hidden]
