"""An idle poll costs next to nothing and still takes a new order at once. Synthetic workers, in-memory database."""
import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from server import app as s
from server.lease_wakeup import affects, changed
from test_lease_admission import client, heartbeat, lease, occupy, register, submit, WORKER  # noqa: F401

FULL = {"mem_total_mb": 16384, "mem_avail_mb": 9000, "disk_total_mb": 200000, "disk_free_mb": 90000}


@pytest.fixture
def parked(monkeypatch):
    """Set once a poll is in its long wait. The backstop is out of reach: only a wake-up can end it in time."""
    event, timer = Event(), s.quota_wakeup
    monkeypatch.setattr(s, "LEASE_IDLE_SECONDS", 60)
    monkeypatch.setattr(s, "LEASE_SETTLE_SECONDS", 0.05)

    def seen(host, delay):
        if delay == s.LEASE_IDLE_SECONDS:
            event.set()
        return timer(host, delay)

    monkeypatch.setattr(s, "quota_wakeup", seen)
    return event


def finish(c, tid, wid):
    c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json={"worker_id": wid, "status": "succeeded"}).raise_for_status()


def reported(c, wid, **machine):
    heartbeat(c, wid, machine=FULL | machine)


# what keeps the order waiting, what lets it go
def new_order(c, wid):
    return lambda: submit(c)


def cancelled(c, wid):
    s.op_set_slots("host3", "codex", 1)
    busy, tid = occupy(c, wid), submit(c)
    return lambda: c.post(f"/v1/tasks/{busy}/cancel").raise_for_status() and tid


def finished(c, wid):
    s.op_set_slots("host3", "codex", 1)
    busy, tid = occupy(c, wid), submit(c)
    return lambda: finish(c, busy, wid) or tid


def room(c, wid):
    s.op_set_slots("host3", "codex", 0)
    tid = submit(c)
    return lambda: s.op_set_slots("host3", "codex", 1) and tid


def local_room(c, wid):
    heartbeat(c, wid, slot_cap=1)
    occupy(c, wid)
    tid = submit(c)
    return lambda: heartbeat(c, wid, slot_cap=2) and tid


def memory(c, wid):
    reported(c, wid, mem_avail_mb=600)
    tid = submit(c)
    return lambda: reported(c, wid) or tid


def pressure(c, wid):
    reported(c, wid, mem={"high": True})
    tid = submit(c)
    return lambda: reported(c, wid, mem={"high": False}) or tid


def quota(c, wid):
    heartbeat(c, wid, usage={"codex": {"health": "quota"}})
    tid = submit(c)
    return lambda: heartbeat(c, wid, usage={"codex": {"health": "ok"}}) and tid


def pool(c, wid):
    s.record_pool("host3", "offline", [], "test")
    tid = submit(c)
    return lambda: s.record_pool("host3", "public", [], "test") or tid


def heavy(c, wid):
    s.op_set_machine_heavy_limit("host3", 0)
    tid = submit(c, resource_class="heavy")
    return lambda: s.op_set_machine_heavy_limit("host3", 2) and tid


def heavy_default(c, wid):
    s.op_set_heavy_limit(0)
    tid = submit(c, resource_class="heavy")
    return lambda: s.op_set_heavy_limit(2) and tid


def maintenance(c, wid):
    c.put(f"/v1/workers/{wid}/maintenance", json={"on": True}).raise_for_status()
    tid = submit(c)
    return lambda: c.put(f"/v1/workers/{wid}/maintenance", json={"on": False}).raise_for_status() and tid


def drain(c, wid):
    c.put("/v1/drain", json={"on": True}).raise_for_status()
    tid = submit(c)
    return lambda: c.put("/v1/drain", json={"on": False}).raise_for_status() and tid


def lease_pause(c, wid):
    s.db.run("INSERT INTO machine_leases(host,paused_at) VALUES('host3',?)", s.now())
    tid = submit(c)
    return lambda: s.resume_leases("host3") or tid


@pytest.mark.parametrize("change", [new_order, cancelled, finished, room, local_room, memory, pressure, quota, pool,
                                    heavy, heavy_default, maintenance, drain, lease_pause])
def test_a_change_wakes_the_waiting_poll(client, parked, change):
    wid = register(client)
    release = change(client, wid)
    with ThreadPoolExecutor(max_workers=1) as pool_:
        poll = pool_.submit(lease, client, wid, 25)
        assert parked.wait(15)
        assert not poll.done()
        start = time.perf_counter()
        tid = release()
        task = poll.result(timeout=20)
        took = time.perf_counter() - start
    assert task and task["id"] == tid
    print(change.__name__, round(took * 1000), "ms")
    assert took < 5   # far below any timed wait left in this test; a shared machine may still be slow


def test_a_missed_wakeup_is_covered_by_the_backstop(client, parked, monkeypatch):
    wid = register(client)
    monkeypatch.setattr(s, "LEASE_IDLE_SECONDS", 1.5)
    with ThreadPoolExecutor(max_workers=1) as pool_:
        poll = pool_.submit(lease, client, wid, 20)
        assert parked.wait(15)
        monkeypatch.setattr(s.db.lease_wakeup, "notify", lambda: None)
        s.db.conn.on_admission = None
        start = time.perf_counter()
        tid = submit(client)
        assert poll.result(timeout=15)["id"] == tid
        assert time.perf_counter() - start < 10
    assert s.LEASE_POLL_SECONDS > 5   # the shipped backstop fits several times into one poll


def test_dispatch_policy_wakes_a_parked_worker(client, parked, monkeypatch):
    wid = register(client)
    with ThreadPoolExecutor(max_workers=1) as pool_:
        poll = pool_.submit(lease, client, wid, 25)
        assert parked.wait(15)
        # Drop only the enqueue notification to isolate the policy change.
        with monkeypatch.context() as patch:
            patch.setattr(s.db.lease_wakeup, "notify", lambda: None)
            patch.setattr(s.db.conn, "on_admission", None)
            tid = submit(client)
        assert not poll.done()
        asyncio.run(s.change_policy(s.dispatch.Change(image_priority=s.routing.DEFAULT_PRIORITY),
                                    {"name": "admin"}))
        assert poll.result(timeout=5)["id"] == tid


def test_idle_polls_leave_the_database_alone(client, parked, monkeypatch):
    wid = register(client)
    away = register(client, 4)
    submit(client, pin_worker=away)   # waits for another worker: nothing this poll may take
    reads, execute = [], s._LockedConn.execute
    with ThreadPoolExecutor(max_workers=1) as pool_:
        poll = pool_.submit(lease, client, wid, 6)
        assert parked.wait(15)
        time.sleep(0.3)   # the last reads before the wait
        with monkeypatch.context() as m:
            m.setattr(s._LockedConn, "execute",
                      lambda conn, sql, args=(): reads.append(sql) or execute(conn, sql, args))
            time.sleep(1.2)
            assert not poll.done() and not reads
        assert poll.result(timeout=20) is None


def test_no_candidate_answers_before_any_capacity_read(client, monkeypatch):
    wid = register(client)
    for name in ("worker_load", "host_mem_room", "worker_room", "mem_ok"):
        monkeypatch.setattr(s, name, lambda *a, **k: pytest.fail("capacity read without an order"))
    w = s.require_worker(wid) | {"last_heartbeat_at": s.now()}
    assert s.try_lease(w) is None and "_waiting" not in w


def test_one_pass_counts_running_orders_once_and_the_claim_counts_again(client, monkeypatch):
    wids = [register(client, n) for n in (3, 4, 5)]
    monkeypatch.setattr(s, "polling", {w: 1 for w in wids[1:]})
    occupy(client, wids[0])
    with s.heavy_poll_scope() as cache:
        assert [s.worker_load(w) for w in wids] == [1, 0, 0]
        s.db.run("UPDATE tasks SET status='succeeded' WHERE worker_id=?", wids[0])
        assert s.worker_load(wids[0]) == 1
        cache["reads"] = None   # what a lease does once it holds the writer
        assert s.worker_load(wids[0]) == 0
    assert s.worker_load(wids[0]) == 0


def test_a_claim_never_exceeds_the_room_seen_before_the_lock(client, monkeypatch):
    wid = register(client)
    s.op_set_slots("host3", "codex", 1)
    tid = submit(client)
    route = s.route_pair

    def taken_meanwhile(*a):
        # Another connection fills the last place after this pass has read the load.
        s.db.run("""INSERT OR IGNORE INTO tasks(id,title,prompt,status,kind,project,adapter,worker_id,worker_host,created_at)
                    VALUES('other','t','p','running','run','default','codex',?,'host3',?)""", wid, s.now())
        return route(*a)

    monkeypatch.setattr(s, "route_pair", taken_meanwhile)
    assert lease(client, wid) is None
    assert s.get_task(tid)["status"] == "queued"


def test_routine_heartbeats_do_not_wake_anyone(client):
    wid = register(client)
    reported(client, wid, mem={"high": False, "tasks": {}})
    before = s.db.lease_wakeup.snapshot()
    for n in range(4):
        reported(client, wid, mem_avail_mb=8000 + n * 500, disk_free_mb=90000 + n * 100,
                 mem={"high": False, "tasks": {"t": 100 + n}})
        lease(client, wid)
    assert s.db.lease_wakeup.snapshot() == before
    reported(client, wid, disk_free_mb=500)
    low = s.db.lease_wakeup.snapshot()
    reported(client, wid)
    assert low > before and s.db.lease_wakeup.snapshot() > low


@pytest.mark.parametrize("sql,args,hit", [
    ("UPDATE workers SET last_heartbeat_at=?, status='online' WHERE id=?", (), False),
    ("UPDATE workers SET last_heartbeat_at=? WHERE features=?", (), False),
    ("UPDATE workers SET maintenance_at=NULL, maintenance_by=NULL WHERE id=?", (), True),
    ("UPDATE project_sessions SET last_task_at=? WHERE project=?", (), False),
    ("UPDATE projects SET concurrency_limit=? WHERE name=?", (), True),
    ("INSERT OR REPLACE INTO repo_denials VALUES(?,?,?)", (), True),
    ("DELETE FROM repo_denials WHERE worker_id=?", (), True),
    ("INSERT INTO events(task_id) VALUES(?)", (), False),
    ("INSERT INTO meta(key,value) VALUES(?,?)", ("heavy_limit_default", "3"), True),
    ("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", ("model_policy", "{}"), True),
    ("INSERT INTO meta(key,value) VALUES(?,?)", ("admin-run:t", "1"), False),
    ("SELECT * FROM projects", (), False),
])
def test_which_writes_wake(sql, args, hit):
    assert changed(sql, args, 1) is hit and not changed(sql, args, 0)
    assert bool(affects(sql)) or not hit


def test_queries_on_the_waiting_path_never_read_finished_history(client):
    def plan(sql, *args):
        return " | ".join(r["detail"] for r in s.db.all("EXPLAIN QUERY PLAN " + sql, *args))

    active = "status IN ('leased','running')"
    assert "INDEX active_worker_tasks" in plan(      # whether SQLite also calls it covering depends on its version
        f"SELECT COUNT(*) n FROM tasks WHERE worker_id=? AND kind='run' AND {active}", "w")
    seen, execute = [], s._LockedConn.execute
    wid = register(client)
    submit(client, pin_worker=register(client, 4))
    submit(client)
    try:
        s._LockedConn.execute = lambda conn, sql, args=(): seen.append((sql, args)) or execute(conn, sql, args)
        assert lease(client, wid)
        s.lease_watch.check(s)
        s.merge_queue.reap_unclaimed()
        s.op_workers()
    finally:
        s._LockedConn.execute = execute
    for sql, args in seen:
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            how = plan(sql, *args)
            assert "tasks_inbox (kind=?)" not in how, (sql, how)


def test_empty_and_unrelated_queue_use_one_read(client):
    mine = register(client)
    other = register(client, 4, adapters=("claude_code",))
    w = s.require_worker(mine)

    def check():
        statements = []
        s.db.conn._c.set_trace_callback(statements.append)
        try:
            assert s.try_lease(w) is None
        finally:
            s.db.conn._c.set_trace_callback(None)
        assert len(statements) == 1
        assert "queued_run_pins" in statements[0] and "queued_system_pins" in statements[0]

    check()
    submit(client, pin_worker=other)
    # Under subscriptions-first an API adapter alone is a preference. A named model makes it a hard requirement.
    tid = submit(client, adapter="claude_code", model=s.task_models.default_model(s, "claude_code"))
    assert s.get_task(tid)["adapter"] == "claude_code"
    check()


def test_capacity_cache_lasts_one_pass_only(client):
    wid = register(client, slot_cap=1)
    w = s.require_worker(wid)
    tid = submit(client)
    with s.heavy_poll_scope():
        assert s.worker_budget(w).room == 1
        s.db.run("UPDATE tasks SET status='running',worker_id=? WHERE id=?", wid, tid)
        assert s.worker_room(w) == 1 and s.worker_load(wid) == 0
        with s.heavy_poll_scope(fresh=True):
            assert not s.worker_room(w) and s.worker_load(wid) == 1
    assert not s.worker_room(w)


def test_existing_worker_index_is_upgraded(tmp_path):
    path = str(tmp_path / "worker-index.sqlite")
    db = s.DB(path)
    try:
        db.run("DROP INDEX active_worker_tasks")
        db.run("""CREATE INDEX active_worker_tasks ON tasks(worker_id,kind)
                  WHERE status IN ('leased','running')""")
    finally:
        db.conn.close()
    db = s.DB(path)
    try:
        assert [c["name"] for c in db.all("PRAGMA index_info(active_worker_tasks)")] == [
            "worker_id", "kind", "status"]
    finally:
        db.conn.close()
