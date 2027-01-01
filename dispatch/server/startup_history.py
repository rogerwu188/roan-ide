"""Resumable SQLite maintenance. The HTTP process never shares its writer with this thread."""
import json
import sqlite3
import threading
import time

from server import background, personal_inbox, token_usage, usage_maintenance

TOTALS = "startup_usage_v1"
QUOTA = "startup_quota_v1"


def schedule(db, used_missing):
    """Freeze the boundary before live reports start incrementing the same counters."""
    with db.conn.transaction():
        projects = not db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_tokens'")
        if projects:
            db.run("""CREATE TABLE project_tokens(
                      project TEXT NOT NULL, host TEXT NOT NULL, adapter TEXT NOT NULL, tokens INTEGER NOT NULL,
                      PRIMARY KEY(project,host,adapter))""")
        if projects or used_missing:
            high = db.one("""SELECT (SELECT max(id) FROM events) AS event,
                             (SELECT max(rowid) FROM tasks) AS task,
                             (SELECT max(rowid) FROM gateway_requests) AS receipt""")
            if high["task"]:
                db.run("INSERT INTO meta(key,value) VALUES(?,?)", TOTALS,
                       json.dumps([high["event"] or 0, projects, used_missing, 0, high["task"], high["receipt"] or 0]))
        if not db.one("SELECT 1 FROM meta WHERE key=?", QUOTA):
            end = 0 if db.one("SELECT 1 FROM adapter_usage WHERE auto_at IS NOT NULL") else (
                db.one("SELECT max(id) AS id FROM events")["id"] or 0)
            db.run("INSERT INTO meta(key,value) VALUES(?,?)", QUOTA, str(end))


def totals(conn, stop):
    # The first installation of machine/project counters only. Read outside the write
    # transaction. Commit additive increments and cursor together, including on restart.
    while not stop.is_set():
        row = conn.execute("SELECT value FROM meta WHERE key=?", (TOTALS,)).fetchone()
        if not row:
            return
        end, projects, machines, last, *bounds = json.loads(row[0])
        # A four-field cursor from an earlier release already initialized used_tasks.
        task_end = bounds[0] if bounds else 2**63-1
        receipt_end = bounds[1] if len(bounds) > 1 else 0
        tasks = conn.execute("""SELECT t.rowid,t.id,t.worker_id,t.adapter,t.project,t.status,
                                coalesce(m.host,w.host) AS host FROM tasks t
                                LEFT JOIN worker_meta m ON m.worker_id=t.worker_id
                                LEFT JOIN workers w ON w.id=t.worker_id
                                WHERE t.rowid>? AND t.rowid<=? AND t.kind='run' ORDER BY t.rowid LIMIT 8""",
                             (last, task_end)).fetchall()
        if not tasks:
            conn.execute("DELETE FROM meta WHERE key=? AND value=?", (TOTALS, row[0]))
            return
        batch = list(token_usage.task_totals(conn, tasks, through=end, gateway_through=receipt_end))
        # A task already queued at the boundary can finish during backfill.
        # Live completion records its terminal event and counters in one commit.
        finished = []
        if machines and bounds:
            for t in tasks:
                if (t["host"] and t["adapter"] and t["status"] in ("succeeded", "failed")
                        and not conn.execute("""SELECT 1 FROM events WHERE task_id=? AND id>?
                                AND kind IN ('succeeded','failed') LIMIT 1""", (t["id"], end)).fetchone()):
                    finished.append((t["host"], t["adapter"]))
        if stop.is_set():
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("UPDATE meta SET value=? WHERE key=? AND value=?",
                                (json.dumps([end, projects, machines, tasks[-1]["rowid"], *bounds]),
                                 TOTALS, row[0])).rowcount:
                continue
            conn.executemany("""INSERT INTO adapter_usage(host,adapter,used_tasks) VALUES(?,?,1)
                                ON CONFLICT(host,adapter) DO UPDATE SET used_tasks=used_tasks+1""", finished)
            for project, host, adapter, n in batch:
                if projects:
                    conn.execute("""INSERT INTO project_tokens VALUES(?,?,?,?) ON CONFLICT(project,host,adapter)
                                    DO UPDATE SET tokens=tokens+excluded.tokens""", (project, host, adapter, n))
                if machines:
                    conn.execute("""INSERT INTO adapter_usage(host,adapter,used_tokens) VALUES(?,?,?)
                                    ON CONFLICT(host,adapter) DO UPDATE SET used_tokens=used_tokens+excluded.used_tokens""",
                                 (host, adapter, n))
        stop.wait(0.03)


def quota(conn, stop, parse):
    # Descending keyset, even if pruning left large gaps. A newer live report always wins.
    while not stop.is_set():
        last = int(conn.execute("SELECT value FROM meta WHERE key=?", (QUOTA,)).fetchone()[0])
        if not last:
            return
        first = conn.execute("SELECT min(id) FROM (SELECT id FROM events WHERE id<=? ORDER BY id DESC LIMIT 512)",
                             (last,)).fetchone()[0]
        rows = conn.execute("""SELECT e.ts,e.payload,t.adapter,w.host FROM events e
            CROSS JOIN tasks t ON t.id=e.task_id CROSS JOIN workers w ON w.id=t.worker_id
            WHERE e.id BETWEEN ? AND ? AND t.adapter!='gemini' AND e.kind='stdout'
              AND (e.payload LIKE '%rate_limit_event%' OR e.payload LIKE '%rate_limits%')
            ORDER BY e.id DESC""", (first, last)).fetchall()
        updates = {}
        for ts, payload, adapter, host in rows:
            if adapter and (host, adapter) not in updates and (q := parse(token_usage.parse(payload))):
                updates[host, adapter] = (host, adapter, q["pct"], q["reset"], q["window"], json.dumps(q["windows"]), ts)
        if stop.is_set():
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("""INSERT INTO adapter_usage(host,adapter,auto_pct,auto_reset,auto_window,auto_detail,auto_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(host,adapter) DO UPDATE SET auto_pct=excluded.auto_pct,
                auto_reset=excluded.auto_reset,auto_window=excluded.auto_window,auto_detail=excluded.auto_detail,
                auto_at=excluded.auto_at WHERE adapter_usage.auto_at IS NULL""", updates.values())
            conn.execute("UPDATE meta SET value=? WHERE key=? AND value=?", (str((first or 1)-1), QUOTA, str(last)))
        stop.wait(0.005)


def ledger(conn, stop, now):
    cutoff = now(-89 * 86400)[:10]
    while not stop.is_set() and conn.execute("""DELETE FROM project_token_days WHERE rowid IN
            (SELECT rowid FROM project_token_days WHERE day<? LIMIT 200)""", (cutoff,)).rowcount:
        stop.wait(0.01)
    last, size = 0, 1
    while not stop.is_set():
        tasks = conn.execute("""SELECT rowid,id FROM tasks WHERE rowid>? AND kind='run' AND finished_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM task_tokens WHERE task_id=tasks.id)
            ORDER BY rowid LIMIT ?""", (last, size)).fetchall()
        if not tasks:
            return
        if isinstance(conn, usage_maintenance.Connections):
            token_usage.backfill_task(conn, tasks[0]["id"], cutoff)
            last = tasks[0]["rowid"]
            stop.wait(0.03)
            continue
        # Start small, coalesce commits on a quiet server, and back off to
        # single-task snapshots under live writes. A stale snapshot rolls back
        # all parts, gateway evidence and daily increments together.
        try:
            with conn:
                conn.execute("BEGIN")
                token_usage.record_batch(conn, [row["id"] for row in tasks], cutoff)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_BUSY:
                raise
            size = max(1, size // 2)
            stop.wait(0.02)
            continue
        last = tasks[-1]["rowid"]
        size = min(16, size * 2)
        stop.wait(0.01)


def indexes(conn, stop):
    # These are optional access paths, never required by INDEXED BY. SQLite
    # builds one whole index per statement, interruptible via the progress handler.
    for sql in ("CREATE INDEX IF NOT EXISTS media_jobs_today ON media_jobs(updated_at, provider_id)",
                "CREATE INDEX IF NOT EXISTS merge_notice ON merge_requests(notice_id) WHERE notice_id IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS token_lease_host_event ON token_leases(host, event_id)"):
        if stop.is_set():
            return
        conn.execute(sql)


def restore_staff(conn, stop, staff_map):
    """Read missing legacy staff outside the write lock. Live registrations and numbers always win."""
    def fill(table, query, width):
        item = "(" + ",".join(["?"] * width) + ")"
        while not stop.is_set():
            rows = conn.execute(query + " LIMIT 64").fetchall()
            if not rows or stop.is_set():
                return
            values = ",".join([item] * len(rows))
            conn.execute(f"INSERT OR IGNORE INTO {table} VALUES {values}", tuple(v for r in rows for v in r))
            if len(rows) < 64:
                return

    fill("inbox_staff(project,target,created_at)", """
         SELECT COALESCE(t.project,'default'),t.target,MIN(t.created_at) FROM tasks t
         WHERE t.kind='inbox' AND t.target IS NOT NULL AND NOT EXISTS (
           SELECT 1 FROM inbox_staff s WHERE s.project=COALESCE(t.project,'default') AND s.target=t.target)
         GROUP BY COALESCE(t.project,'default'),t.target""", 3)
    fill("inbox_staff(project,target,created_at)", """
         SELECT 'default',target,last_poll_at FROM inbox_sessions i WHERE target IS NOT NULL
         AND NOT EXISTS (SELECT 1 FROM inbox_staff s WHERE s.target=i.target)""", 3)
    for code, info in staff_map.items():
        if stop.is_set():
            return
        for table, column in (("project_sessions", "name"), ("inbox_staff", "target")):
            conn.execute(f"""UPDATE {table} SET
                        display_name=CASE WHEN trim(coalesce(display_name,''))='' THEN ? ELSE display_name END,
                        role=CASE WHEN trim(coalesce(role,''))='' THEN ? ELSE role END,
                        location=CASE WHEN trim(coalesce(location,''))='' THEN ? ELSE location END
                        WHERE {column}=?""", (info["name"], info["role"], info["where"], code))
    fill("staff_numbers(kind,project,code,created_at)", """
         SELECT kind,project,code,created_at FROM (
           SELECT 'inbox' kind,project,target code,created_at FROM inbox_staff
           UNION ALL SELECT 'project',project,name,created_at FROM project_sessions) r
         WHERE NOT EXISTS (SELECT 1 FROM staff_numbers n
                           WHERE n.kind=r.kind AND n.project=r.project AND n.code=r.code)
         ORDER BY created_at IS NULL,created_at,kind,project,code""", 4)


def run(conn, stop, parse, now, *, log=False, staff_map=None):
    staff = [(restore_staff, (staff_map,))] if staff_map is not None else []
    for fn, args in ((indexes, ()), *staff, (personal_inbox.backfill, ()), (totals, ()),
                     (quota, (parse,)), (ledger, (now,))):
        if stop.is_set():
            return
        start = time.monotonic()
        fn(conn, stop, *args)
        if log and not stop.is_set():
            print(f"maintenance_timing {fn.__name__}={time.monotonic()-start:.3f}", flush=True)


def start(path, stop, parse, now, staff_map=None):
    def worker():
        background.lower_priority()
        while not stop.is_set():
            try:
                with usage_maintenance.connection(path) as conn:
                    conn.reader.set_progress_handler(stop.is_set, 10000)
                    run(conn, stop, parse, now, log=True, staff_map=staff_map)
                    usage_maintenance.finished(conn, "history", stop)
                    return
            except Exception as exc:
                if not stop.is_set():
                    print(f"startup history failed: {type(exc).__name__}", flush=True)
                    stop.wait(5)

    threading.Thread(target=worker, name="startup-history", daemon=True).start()
