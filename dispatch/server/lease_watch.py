"""Rule-based queue watchdog. Only an authenticated worker request may create a lease."""
import asyncio
import json

from server import lease_pins, queue_view

INTERVAL = 2
MAX_INTERVAL = 30
LATE = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS lease_watch(
    task_id TEXT PRIMARY KEY, since TEXT NOT NULL, observed_at TEXT NOT NULL,
    code TEXT NOT NULL, reason TEXT NOT NULL, retries INTEGER NOT NULL, alert INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS lease_watch_alert ON lease_watch(alert) WHERE alert=1;
"""


def explain(s, task, fact, ids, workers):
    """Use the queue's admissible stations. Never copy private host names or attachment contents."""
    code = fact.get("executor_fault") or fact["queue_reason"]
    if code != "awaiting_lease":
        if code == "no_matching_executor" and task.get("repo") and any(
                s.repo_denied(task, w) for w in workers.values()):
            return "repo_denied", "候选工位缺少仓库授权", False
        return code or "unknown", queue_view.TEXT.get(code) or "排队原因未确认", False
    if s.input_hold(task):
        return "inputs", "所需输入文件不完整或不可访问", False
    ready = [workers[wid] for wid in ids if wid in workers and s.eligible(task, workers[wid])]
    if not ready:
        return "changed", "候选工位的准入条件已变化", False
    if not any(s.idle_polls(w["id"]) for w in ready):
        if any(s.checking_inputs.get(w["id"]) for w in ready):
            return "preflight", "正在为任务接收请求核验输入文件", False
        return "no_poll", "有可用工位，尚未发起任务接收请求", False
    if not any(s.available_poller(w, task) for w in ready):
        return "poll_protocol", "任务接收请求已排除所需执行器或缺少必要协议", False
    if s.refs.manifest(s, task["id"]):
        return "references", "等待引用文件预检或签名后接收任务", False
    return "unclaimed", "可用工位已发起轮询，尚未接收任务", True


def _environment(s):
    """Only admission changes count. Heartbeat timestamps, output and renewals do not."""
    revision = s.db.lease_wakeup.admission()
    active = s.db.all("""SELECT id,worker_id,adapter,resource_class FROM tasks INDEXED BY active_worker_tasks
                        WHERE kind='run' AND status IN ('leased','running')""")
    workers = s.db.all("""SELECT id,status,last_heartbeat_at>=? AS live,
                         json_extract(admission,'$.at')>=? AS recent FROM workers""",
                       s.now(-s.WORKER_ONLINE_SECONDS), s.now(-s.lease_diag_mod.REPORT_STALE_SECONDS))
    # A stale probe or a window reset can change effective quota without
    # another report. Compare the boundary crossings, never heartbeat times.
    quota = s.db.all("""SELECT host,adapter,mode,account_auto,manual_pct,auto_pct,manual_at>=auto_at AS manual,
                        auto_reset,auto_reset>? AS pending,quota_until,quota_until>? AS paused,
                        health,health_at>=? AS valid,provider_fault,task_ok_at>=? AS recent FROM adapter_usage""",
                     s.now(), s.now(), s.now(-s.HEALTH_STALE_S), s.now(-s.HEALTH_STALE_S))
    polls = frozenset((wid, bool(s.idle_polls(wid)), bool(s.checking_inputs.get(wid)),
                       frozenset((frozenset(o["_checkout_poll"]), frozenset(o["_exclude_adapters"]),
                                  o.get("_internal_poll"), o["_gateway_poll"], o.get("checking", False))
                                 for o in tuple(s.poll_offers.get(wid, ()))))
                      for wid in s.polling.copy())
    return (revision, polls, *(tuple(tuple(r.values()) for r in rows) for rows in (active, workers, quota)))


def _record(s, updates):
    if not updates:
        return
    # Do not open the writer to find out there is no work. Guard every row
    # again in the short batch transaction in case it moved during projection.
    with s.db.conn.transaction():
        for t, since, code, reason, retries, event in updates:
            tid = t["id"]
            if not s.db.run("""INSERT OR REPLACE INTO lease_watch(task_id,since,observed_at,code,reason,retries,alert)
                               SELECT id,?,?,?,?,?,? FROM tasks WHERE id=? AND status='queued'
                               AND COALESCE(queued_at,created_at)=? AND pin_worker IS ?""",
                            since, s.now(), code, reason, retries, retries >= 2, tid, since, t["pin_worker"]).rowcount:
                continue
            if event:
                s.db.event(tid, "lease_check", {"condition": code, "reason": reason, "retries": retries})


def _observe(s, batch, workers):
    """Read one changed page. A waiting merge needs no worker-specific projection."""
    merges = [t["id"] for t in batch if t["internal_job"] == "merge"]
    waiting, expiry = s.merge_auto.waiting_jobs(merges) if merges else (set(), None)
    pending = [t for t in batch if t["id"] not in waiting]
    projected, awaiting, updates = {}, {}, []
    previous = {r["task_id"]: r for r in s.db.all(
        "SELECT * FROM lease_watch WHERE task_id IN (SELECT value FROM json_each(?))",
        json.dumps([t["id"] for t in batch]))}
    with s.heavy_poll_scope(fresh=True) as cache:
        if pending:
            if workers is None:
                workers = {w["id"]: w for w in s.online_executors()}
            facts = queue_view.views(s, pending, online=list(workers.values()), summary=True,
                                     projected=projected, awaiting=awaiting)
        for t in batch:
            tid = t["id"]
            since = t["queued_at"] or t["created_at"]
            if tid in waiting:
                code, reason, runnable = "merge_wait", queue_view.TEXT["merge_wait"], False
            else:
                code, reason, runnable = explain(s, projected[tid], facts[tid], awaiting[tid], workers)
            old = previous.get(tid)
            if old and old["since"] != since:
                old = None
            changed = not old or old["code"] != code
            if not changed and not runnable and not old["retries"]:
                continue
            # The input event already woke the broker. Never invalidate all
            # its negative answers from a diagnostic pass over the same event.
            retries = (old["retries"] if old else 0) + 1 if runnable else 0
            updates.append((t, since, code, reason, retries, changed or retries == 2))
        deadlines = [s.source_policy.state().next_reset, *cache.get("mem_expiry", {}).values()]
    _record(s, updates)
    deadline = min((d for d in deadlines if d), default=None)
    return workers, {t["id"]: expiry if t["id"] in waiting else deadline for t in batch}


def check(s):
    lease_pins.expire(s)
    previous = getattr(s.db, "watch_inputs", {})
    current = {}
    at = s.now()
    workers = environment = None
    cursor, changed, delay = 0, False, MAX_INTERVAL
    while True:
        # Never retain prompts or histories between pages. A new enqueue
        # need not invalidate unrelated orders already in the queue.
        batch = s.db.all("""SELECT rowid AS watch_cursor,*,id IN local_snapshot_tasks AS local_snapshot
                            FROM tasks INDEXED BY queued_runs WHERE rowid>? AND status='queued'
                            AND kind='run' ORDER BY rowid LIMIT 100""", cursor)
        dirty = []
        for t in batch:
            tid, cursor = t["id"], t["watch_cursor"]
            age = s.task_times.seconds(t["queued_at"] or t["created_at"], at)
            if age is None or age <= LATE:
                delay = min(delay, INTERVAL)
                continue
            if t["pin_source"] == "system" and t["pin_worker"] and age < lease_pins.AFTER:
                delay = min(delay, lease_pins.AFTER - age)
            if environment is None:
                environment = _environment(s)
            key = hash(tuple(t.values())), environment
            old, expiry = previous.get(tid, (None, None))
            if old != key or (expiry and expiry <= at):
                dirty.append(t)
            current[tid] = key, expiry
        if dirty:
            changed = True
            workers, deadlines = _observe(s, dirty, workers)
            for t in dirty:
                tid = t["id"]
                expiry = deadlines[tid]
                current[tid] = current[tid][0], expiry if expiry and expiry > at else None
        if len(batch) < 100:
            break
    s.db.watch_inputs = current
    for _, expiry in current.values():
        if expiry and (remaining := s.task_times.seconds(at, expiry)) is not None:
            delay = min(delay, remaining)
    return changed, delay


def attention(s, allow, user):
    where = s.p_sql(allow) if allow is not None else "1"
    full, params = s.ide_remote.content_filter(s, user)
    rows = s.db.all(f"""SELECT t.*,t.id IN local_snapshot_tasks AS local_snapshot,g.reason,g.retries FROM tasks t JOIN lease_watch g ON g.task_id=t.id
                        WHERE g.alert=1 AND t.status='queued' AND g.since=COALESCE(t.queued_at,t.created_at)
                        AND {where} AND {full} ORDER BY g.since""", *(allow or []), *params)
    return [dict(id=t["id"], title=t["title"], project=s.task_project(t), reason=t["reason"], retries=t["retries"],
                 can_retry=bool(lease_pins.allowed(s, t, user))) for t in rows
            if s.local_projects.visible(s, t, user)]


async def loop(s):
    wake = s.db.lease_wakeup
    interval = INTERVAL
    while True:
        generation = wake.snapshot()
        admission = wake.admission()
        try:
            changed, due = await asyncio.to_thread(check, s)
            interval = INTERVAL if changed else min(MAX_INTERVAL, 2 * interval)
        except Exception as exc:
            print(f"lease watchdog: {type(exc).__name__}", flush=True)
            interval = due = INTERVAL
        # Snapshot before scanning: a concurrent commit cannot get lost.
        # Sleep after work even if a slow scan exceeded its nominal interval.
        timeout = min(interval, max(.01, due))
        until = asyncio.get_running_loop().time() + timeout
        await wake.wait(generation, timeout)
        latest = wake.snapshot()
        if generation != latest:
            interval = INTERVAL
            # Enqueue already ran the broker. New orders aren't eligible for
            # diagnostics until LATE. Let the claim use the connection first,
            # respecting earlier deadlines and any intervening admission event.
            remaining = until - asyncio.get_running_loop().time()
            if remaining > 0 and admission == wake.admission():
                await wake.wait(latest, min(LATE, remaining))
