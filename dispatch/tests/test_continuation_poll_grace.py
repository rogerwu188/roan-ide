"""Continuation origin polling grace (independent, offline synthetic site).

An available polling origin gets the first chance for 400 ms after becoming
claimable. Busy or nonpolling origins release immediately. Private sessions, local
work and mandatory bindings stay protected.

All actors, repos, commits, native ids and machines are synthetic; only REST and the worker
protocol are used, against an isolated temporary SQLite.
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

ADMIN = {"Authorization": "Bearer admin-pg-synthetic"}
WORKER = {"Authorization": "Bearer worker-pg-synthetic"}
PROJECT = "synth-pg"
REPO = "synth-org/pg-repo"
BASE = "synth/base-pg"
ORIGIN = "origin:w"
OTHER = "other:w"
THIRD = "third:w"


def register(c, host, name, adapters, features=("slots", "prep"), max_concurrency=1):
    r = c.post("/w/register", headers=WORKER, json=dict(
        host=host, name=name, max_concurrency=max_concurrency, adapters=list(adapters),
        features=list(features)))
    assert r.is_success, r.text
    return f"{host}:{name}"


@pytest.fixture
def site(tmp_path, monkeypatch, request):
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AGENT_RUNTIME_API_KEY", "admin-pg-synthetic")
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "worker-pg-synthetic")
    monkeypatch.setenv("AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS", "1")
    path = getattr(request, "param", str(tmp_path / "pg.db"))
    monkeypatch.setenv("AGENT_RUNTIME_DB", path)
    from server import app as s
    monkeypatch.setattr(s, "db", s.DB(path), raising=False)
    monkeypatch.setattr(s, "polling", {})
    monkeypatch.setattr(s, "repair_polling", {})
    c = TestClient(s.app)
    assert c.post("/v1/projects", headers=ADMIN, json={"name": PROJECT}).is_success
    # Admit the synthetic repository without changing project defaults or routing.
    s.project_repositories.grant(s.db, PROJECT, REPO, REPO)
    r = c.post("/v1/clients", headers=ADMIN, json={"name": "pg-bot", "client": "program", "project": PROJECT})
    assert r.is_success, r.text
    key = {"Authorization": "Bearer " + r.json()["key"]}
    register(c, "origin", "w", ["codex"])
    register(c, "other", "w", ["claude_code", "codex"])
    register(c, "third", "w", ["claude_code", "codex"])
    try:
        yield s, c, key
    finally:
        c.close()
        s.db.conn.close()


def lease(c, wid, wait=0):
    r = c.post(f"/w/lease?wait={wait}", headers=WORKER, json={"worker_id": wid})
    assert r.is_success, r.text
    return r.json()["task"]


def submit(c, h, **kw):
    r = c.post("/v1/tasks", headers=h, json=kw)
    assert r.is_success, r.text
    return r.json()["id"]


def task(c, h, tid):
    r = c.get(f"/v1/tasks/{tid}", headers=h)
    assert r.is_success, r.text
    return r.json()


def row(c, h, tid):
    r = c.get("/v1/tasks?limit=50", headers=h)
    assert r.is_success, r.text
    return next(t for t in r.json()["tasks"] if t["id"] == tid)


def sha_of(tag):
    return (tag.encode().hex() * 40)[:40]


def succeed(c, tid, wid, native, tag):
    sha = sha_of(tag)
    result = {"final_text": f"summary {tag}: done", "branch": f"ar/{tid}", "commit_sha": sha,
              "push": {"pushed": True, "branch": f"ar/{tid}", "commit_sha": sha}}
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=wid, status="succeeded", result=result, native_session_id=native))
    assert r.is_success and r.json()["ok"], r.text
    return sha


def chain(site, **kwargs):
    """A pushed root on the origin worker (codex), no machine or executor named."""
    s, c, key = site
    root = submit(c, key, prompt="root requirement", repo=REPO, base_ref=BASE, push=True, **kwargs)
    got = lease(c, ORIGIN)
    assert got and got["id"] == root and got["adapter"] == "codex", got
    sha = succeed(c, root, ORIGIN, "native-origin-root", "root")
    return root, sha


def continuation(site, root, **kwargs):
    """The reported shape: automatic continuation, inherited codex, prefer claude_code, light."""
    s, c, key = site
    tid = submit(c, key, prompt="follow-up requirement", continue_from=root, prefer="claude_code",
                 resource_class="light", **kwargs)
    t = s.get_task(tid)
    assert (t["adapter"], t["adapter_inherited"], t["prefer"], t["pin_worker"]) == ("codex", 1, "claude_code", None)
    return tid


def backdate(s, tid, seconds, root=None):
    """Simulate a turn that has been waiting `seconds` since it was created and queued, with its
    session worker long free. created_at moves with queued_at; the root ended before this turn was
    queued, so only the turn's own queue time (not a same-session predecessor) is its claimable time."""
    stamp = s.now(-seconds)
    s.db.run("UPDATE tasks SET queued_at=?, created_at=MIN(created_at, ?) WHERE id=?", stamp, stamp, tid)
    if root:
        s.db.run("UPDATE tasks SET created_at=?, finished_at=? WHERE id=?",
                 s.now(-(seconds + 120)), s.now(-(seconds + 60)), root)
    s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now())   # heartbeat stays normal


def test_fake_idle_origin_hands_off_after_short_grace(site):
    """Reported case: origin online, heartbeat normal, spare capacity, but no lease poll; after the
    short grace another idle poller takes the portable continuation with its context (not 15 min)."""
    s, c, key = site
    root, sha = chain(site)
    tid = continuation(site, root)

    # A heartbeat by itself reserves no capacity, even on the first poll.
    assert row(c, key, tid)["queue_detail"] == "origin_not_claiming"
    view = task(c, key, tid)
    assert view["queue_reason"] == "awaiting_lease" and view["handoff_reason"] == "unpolled"
    assert view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code", got
    assert got["attempt"] == 0 and not got.get("native_session_id")
    assert got["repo"] == REPO and got["push"] is True and got["base_ref"] == sha
    assert got["project"] == PROJECT and tid in got["work_subdir"]
    assert sha in got["prompt"] and "follow-up requirement" in got["prompt"]
    assert "native-origin-root" not in str(got)
    # Nothing is handed out twice; the leased turn no longer carries queue fields.
    for wid in (ORIGIN, OTHER):
        assert lease(c, wid) is None
    assert s.get_task(tid)["status"] == "leased" and s.get_task(tid)["worker_id"] == OTHER
    handoff = [r for r in s.receipts.history(s.db, tid) if r["type"] == "handoff"]
    assert len(handoff) == 1
    assert handoff[0]["reason"] == "unpolled" and handoff[0]["from_worker"] == ORIGIN
    assert handoff[0]["to_worker"] == OTHER and handoff[0]["to_adapter"] == "claude_code"


def test_real_long_poll_on_origin_keeps_turn(site):
    """A real open lease long-poll on the origin claims the continuation with its native session."""
    s, c, key = site
    root, _ = chain(site)
    box = {}

    def poll():
        client = TestClient(s.app)
        try:
            r = client.post("/w/lease?wait=4", headers=WORKER, json={"worker_id": ORIGIN})
            box["task"] = r.json()["task"]
        finally:
            client.close()

    with ThreadPoolExecutor(1) as pool:
        fut = pool.submit(poll)
        deadline = time.time() + 5
        while not s.polling.get(ORIGIN) and time.time() < deadline:
            time.sleep(0.01)
        assert s.polling.get(ORIGIN), "origin long-poll did not open"
        tid = continuation(site, root)
        assert lease(c, OTHER) is None
        fut.result(timeout=15)
    got = box["task"]
    assert got and got["id"] == tid and got["adapter"] == "codex"
    assert got["native_session_id"] == "native-origin-root" and not got.get("handoff")
    assert not any(r["type"] == "handoff" for r in s.receipts.history(s.db, tid))


def test_stuck_poll_does_not_block_forever(site):
    """A polling flag that never claims (stuck poll) is released after the short grace."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    backdate(s, tid, 600, root)
    s.polling[ORIGIN] = 1          # an open poll that never takes the turn
    view = task(c, key, tid)
    assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    assert "尚未发起" in view["queue_reason_text"]
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code"
    assert lease(c, ORIGIN) is None and s.get_task(tid)["worker_id"] == OTHER


def test_origin_claiming_takes_back_without_handoff(site):
    """Even after the release, the origin's own fresh poll takes its turn back (native session)."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    backdate(s, tid, 600, root)
    assert task(c, key, tid)["handoff_reason"] == "unpolled"
    s.polling[ORIGIN] = 1
    # A fresh release (the origin just became free) restores its claim within the grace.
    s.db.run("UPDATE tasks SET finished_at=? WHERE id=?", s.now(), root)
    assert lease(c, OTHER) is None
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["native_session_id"] == "native-origin-root"
    assert not got.get("handoff")
    assert not any(r["type"] == "handoff" for r in s.receipts.history(s.db, tid))


def test_origin_freed_by_capacity_and_polling_keeps_short_grace(site):
    """When the origin was full and its slot just freed, a polling origin keeps the turn for the
    short grace instead of losing it to another idle station immediately."""
    s, c, key = site
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('origin','codex',1)")
    root, _ = chain(site)
    busy = submit(c, ADMIN, prompt="busy", pin_worker=ORIGIN, priority=0)
    assert lease(c, ORIGIN)["id"] == busy
    tid = continuation(site, root)
    backdate(s, tid, 899, root)
    finish(c, busy, ORIGIN)
    s.polling[ORIGIN] = 1
    assert lease(c, OTHER) is None
    assert not task(c, key, tid).get("handoff_reason")
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["native_session_id"] == "native-origin-root"


def test_capacity_exhausted_releases_at_once(site):
    """A full origin releases a portable continuation immediately."""
    s, c, key = site
    root, _ = chain(site)
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('origin','codex',1)")
    busy = submit(c, ADMIN, prompt="busy", pin_worker=ORIGIN, priority=0)
    assert lease(c, ORIGIN)["id"] == busy
    tid = continuation(site, root)
    view = task(c, key, tid)
    assert view["handoff_reason"] == "busy" and view["queue_detail"] == "capacity_exhausted"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code"
    assert s.get_task(busy)["status"] == "leased"


@pytest.mark.parametrize("paused,reason", [(False, "local_limit"), (True, "local_memory")])
def test_local_admission_releases_portable_continuation(site, paused, reason):
    s, c, key = site
    root, _ = chain(site)
    if not paused:
        busy = submit(c, ADMIN, prompt="busy", pin_worker=ORIGIN, priority=0)
        assert lease(c, ORIGIN)["id"] == busy
    r = c.post("/w/heartbeat", headers=WORKER,
               json={"worker_id": ORIGIN, "slot_cap": 1, "admission_paused": paused})
    assert r.is_success, r.text
    tid = continuation(site, root)
    assert s.worker_budget(s.require_worker(ORIGIN)).reason == reason
    assert task(c, key, tid)["handoff_reason"] == "busy"
    assert lease(c, OTHER)["id"] == tid


def test_missing_capability_reports_detail(site):
    """No station has the required preparation capability: capability_missing, nobody takes it."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    s.db.run("UPDATE workers SET features='[]'")
    backdate(s, tid, 600, root)
    view = task(c, key, tid)
    assert view["queue_reason"] == "no_matching_executor"
    assert view["queue_detail"] == "capability_missing"
    assert view["handoff_reason"] == "unavailable"
    assert lease(c, OTHER) is None and lease(c, ORIGIN) is None


@pytest.mark.parametrize("binding", ["named", "local", "private"])
def test_hard_bindings_are_not_transferred(site, binding):
    """Named sessions and private pools stay bound. A local unpushed head is left behind."""
    s, c, key = site
    root, _ = chain(site, **({"session_key": "named-thread"} if binding == "named" else {}))
    if binding == "local":
        data = json.loads(s.get_task(root)["result"])
        data.pop("push", None)
        data["commit_sha"] = "c" * 40
        s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps(data), root)
    tid = continuation(site, root)
    if binding == "private":
        s.record_pool("origin", "private", [], "synthetic")
    backdate(s, tid, 901, root)
    if binding == "local":
        got = lease(c, OTHER)
        assert got["id"] == tid and "c"*40 not in str(got) and "start_from" not in got
        return
    assert lease(c, OTHER) is None and lease(c, THIRD) is None
    view = task(c, key, tid)
    assert view["queue_detail"] == "not_transferable"
    assert s.get_task(tid)["status"] == "queued"
    # The bound origin can still take its own turn (a private pool needs an explicit destination).
    if binding != "private":
        s.db.run("UPDATE workers SET last_heartbeat_at=?", s.now())
        got = lease(c, ORIGIN)
        assert got and got["id"] == tid


def test_origin_not_claiming_alone_and_origin_recovers(site):
    """With no other station, the queue says the origin is not claiming; its later poll takes it."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    s.db.run("UPDATE workers SET status='offline' WHERE id IN (?,?)", OTHER, THIRD)
    backdate(s, tid, 600, root)
    view = task(c, ADMIN, tid)
    assert view["queue_reason"] == "awaiting_lease" and view["handoff_reason"] == "unpolled"
    assert view["queue_detail"] == "origin_not_claiming"
    assert "尚未发起" in view["queue_reason_text"]
    assert view["expected_worker_id"] == ORIGIN
    # A client key sees the same reason but never the machine id.
    assert task(c, key, tid)["expected_worker_id"] is None
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["native_session_id"] == "native-origin-root"
    assert not got.get("handoff")


def test_concurrent_claims_no_duplicate(site):
    """Concurrent polls after the grace hand the turn to exactly one station, once."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    backdate(s, tid, 600, root)
    barrier = Barrier(4)

    def grab(wid):
        client = TestClient(s.app)
        try:
            barrier.wait(timeout=10)
            r = client.post("/w/lease?wait=0", headers=WORKER, json={"worker_id": wid})
            assert r.is_success, r.text
            return r.json()["task"]
        finally:
            client.close()

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(grab, [OTHER, THIRD, ORIGIN, OTHER]))
    claimed = [r for r in results if r]
    assert len(claimed) == 1 and claimed[0]["id"] == tid, results
    assert s.get_task(tid)["status"] == "leased"
    assert len([r for r in s.receipts.history(s.db, tid) if r["type"] == "handoff"]) <= 1
    for wid in (ORIGIN, OTHER, THIRD):
        assert lease(c, wid) is None


def test_optional_field_compatibility(site):
    """Old queue fields keep their shape; queue_detail is an optional addition on list and detail."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    backdate(s, tid, 30, root)
    detail, listed = task(c, key, tid), row(c, key, tid)
    for k in ("queue_reason", "queue_reason_text", "queue_position", "expected_worker_id", "queue_note"):
        assert detail[k] == listed[k], k
    assert detail["queue_reason"] == "awaiting_lease"
    assert detail["queue_detail"] == "origin_not_claiming"
    # A free independent order keeps its old fields and gains no unexpected value.
    fresh = submit(c, key, prompt="independent")
    view = task(c, key, fresh)
    assert view["queue_reason"] == "awaiting_lease" and "queue_detail" not in view
    # After a lease the queue fields disappear as before.
    assert lease(c, OTHER)["id"] == tid
    assert lease(c, OTHER)["id"] == fresh
    leased = task(c, key, fresh)
    assert "queue_reason" not in leased and "queue_detail" not in leased


def finish(c, tid, wid):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
               json={"worker_id": wid, "status": "succeeded", "result": {}})
    assert r.is_success and r.json()["ok"], r.text


def test_unrelated_finishes_do_not_reset_grace(site):
    """Unrelated short orders finishing on the same worker, host or executor never move the turn's
    real claimable time: a fake-idle origin still loses the turn after the short grace."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    register(c, "origin", "x", ["codex"])          # same host, same executor
    backdate(s, tid, 90, root)
    view = task(c, key, tid)
    assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    for wid in (ORIGIN, "origin:x"):
        for n in range(3):
            short = submit(c, ADMIN, prompt=f"short {n}", pin_worker=wid, priority=0)
            assert lease(c, wid)["id"] == short
            finish(c, short, wid)
    view = task(c, key, tid)
    assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code"


def test_backlog_fallback_not_bypassed_by_unrelated_finishes(site):
    """While the origin is full with unrelated short orders, the 15-minute backlog fallback still
    opens the turn even though those orders keep finishing and being replaced."""
    s, c, key = site
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('origin','codex',1)")
    root, _ = chain(site)
    busy = submit(c, ADMIN, prompt="busy", pin_worker=ORIGIN, priority=0)
    assert lease(c, ORIGIN)["id"] == busy
    tid = continuation(site, root)
    backdate(s, tid, 899, root)
    assert task(c, key, tid)["handoff_reason"] == "busy"
    # The short order ends and another unrelated order takes the slot: the claimable time does not move.
    nxt = submit(c, ADMIN, prompt="next busy", pin_worker=ORIGIN, priority=0)
    finish(c, busy, ORIGIN)
    assert lease(c, ORIGIN)["id"] == nxt
    backdate(s, tid, 901, root)
    view = task(c, key, tid)
    assert view["handoff_reason"] == "busy" and view["queue_detail"] == "capacity_exhausted"
    got = lease(c, OTHER)
    assert got and got["id"] == tid


def test_prequeued_continuation_gets_grace_after_predecessor_ends(site):
    """A continuation queued behind its same-session predecessor only becomes claimable when that
    predecessor ends; it keeps the short grace from then even when created long before."""
    s, c, key = site
    root = submit(c, key, prompt="root requirement", repo=REPO, base_ref=BASE, push=True)
    assert lease(c, ORIGIN)["id"] == root
    tid = submit(c, key, prompt="prequeued follow-up", continue_from=root, prefer="claude_code", when_busy="wait")
    t = s.get_task(tid)
    assert t["status"] == "queued" and t["adapter"] == "codex"
    # It waited behind a long predecessor: created long ago, not claimable yet.
    s.db.run("UPDATE tasks SET created_at=?, queued_at=? WHERE id=?", s.now(-1200), s.now(-1200), tid)
    s.db.run("UPDATE tasks SET created_at=? WHERE id=?", s.now(-1500), root)
    assert task(c, key, tid)["queue_reason"] == "session_busy"
    assert lease(c, OTHER) is None
    succeed(c, root, ORIGIN, "native-origin-root", "root")
    # Its session no longer blocks the turn. No poll, no grace.
    view = task(c, key, tid)
    assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and "prequeued follow-up" in got["prompt"]


def test_prequeued_continuation_polling_origin_claims_after_predecessor(site):
    """With a real open poll, the prequeued turn's freshly claimable grace lets the origin take it."""
    s, c, key = site
    root = submit(c, key, prompt="root requirement", repo=REPO, base_ref=BASE, push=True)
    assert lease(c, ORIGIN)["id"] == root
    tid = submit(c, key, prompt="prequeued follow-up", continue_from=root, prefer="claude_code", when_busy="wait")
    s.db.run("UPDATE tasks SET created_at=?, queued_at=? WHERE id=?", s.now(-1200), s.now(-1200), tid)
    s.db.run("UPDATE tasks SET created_at=? WHERE id=?", s.now(-1500), root)
    succeed(c, root, ORIGIN, "native-origin-root", "root")
    s.polling[ORIGIN] = 1
    assert lease(c, OTHER) is None
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["native_session_id"] == "native-origin-root"
    assert not got.get("handoff")


def test_list_projects_once_and_carries_queued_at(site, monkeypatch):
    """The task list carries queued_at, matches the detail view, and projects each queued turn once."""
    s, c, key = site
    # A requeued turn keeps its own queue time distinct from creation time in list and detail.
    q = submit(c, key, prompt="requeue me", pin_worker=OTHER)
    assert lease(c, OTHER)["id"] == q
    done = c.post(f"/w/tasks/{q}/complete", headers=WORKER,
                  json={"worker_id": OTHER, "status": "failed", "error_code": "WORKER_UPGRADE"})
    assert done.is_success and s.get_task(q)["status"] == "queued"
    roots = []
    for n in range(3):
        root = submit(c, key, prompt=f"root {n}", repo=REPO, base_ref=BASE, push=True)
        assert lease(c, ORIGIN)["id"] == root
        succeed(c, root, ORIGIN, f"native-{n}", f"root{n}")
        roots.append(root)
    tids = [continuation(site, root) for root in roots]
    for tid in tids:
        backdate(s, tid, 600)
    calls = []
    real = s.continuation.project

    def counted(*args, **kwargs):
        row = args[1] if len(args) > 1 else kwargs.get("row")
        calls.append(row.get("id") if isinstance(row, dict) else None)
        return real(*args, **kwargs)

    monkeypatch.setattr(s.continuation, "project", counted)
    r = c.get("/v1/tasks?limit=50", headers=key)
    assert r.is_success, r.text
    listed = {t["id"]: t for t in r.json()["tasks"]}
    assert all(calls.count(tid) == 1 for tid in tids), calls
    for tid in tids:
        row, detail = listed[tid], task(c, key, tid)
        assert "queued_at" in row and row["queued_at"] == detail["queued_at"] is not None
        for field in ("queue_reason", "queue_reason_text", "queue_position", "expected_worker_id",
                      "queue_note", "queue_detail", "handoff_reason"):
            assert row.get(field) == detail.get(field), (field, row.get(field), detail.get(field))
        assert row["queue_reason"] == "awaiting_lease" and row["handoff_reason"] == "unpolled"
        assert row["queue_detail"] == "origin_not_claiming"
    row, detail = listed[q], task(c, key, q)
    assert row["queued_at"] and row["queued_at"] != row["created_at"]
    assert row["queued_at"] == detail["queued_at"]
    assert row["queue_reason"] == detail["queue_reason"]


def test_release_queries_use_indexes_and_do_not_grow_with_history(site, monkeypatch):
    """Claimable-time and release lookups use the session/time indexes; unrelated old history does
    not change the number of statements a lease poll runs."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    backdate(s, tid, 0, root)
    s.polling[ORIGIN] = 1
    old = s.now(-86400)
    plans = [
        ("""SELECT max(finished_at) f FROM tasks
            WHERE session_key=? AND status IN ('succeeded','failed','cancelled')
              AND finished_at IS NOT NULL AND finished_at>?
              AND (created_at, rowid) < (?, (SELECT rowid FROM tasks WHERE id=?))""",
         ("continue:" + root, old, old, tid)),
        ("""SELECT finished_at, leased_at FROM tasks
            WHERE worker_id=? AND kind='run' AND status IN ('succeeded','failed','cancelled')
              AND finished_at IS NOT NULL AND finished_at>?
            ORDER BY finished_at DESC, rowid DESC LIMIT ?""", (ORIGIN, old, 6)),
        ("""SELECT finished_at, leased_at FROM tasks
            WHERE COALESCE(project,'default')=? AND kind='run' AND status IN ('succeeded','failed','cancelled')
              AND finished_at IS NOT NULL AND finished_at>?
            ORDER BY finished_at DESC, rowid DESC LIMIT ?""", (PROJECT, old, 6)),
        ("""SELECT finished_at, leased_at FROM tasks
            WHERE worker_host=? AND kind='run' AND resource_class='heavy'
              AND status IN ('succeeded','failed','cancelled')
              AND finished_at IS NOT NULL AND finished_at>?
            ORDER BY finished_at DESC, rowid DESC LIMIT ?""", ("origin", old, 6)),
        ("""SELECT finished_at, leased_at FROM tasks
            WHERE worker_host=? AND adapter=? AND kind='run'
              AND status IN ('succeeded','failed','cancelled')
              AND finished_at IS NOT NULL AND finished_at>?
            ORDER BY finished_at DESC, rowid DESC LIMIT ?""", ("origin", "codex", old, 6)),
    ]
    for sql, args in plans:
        detail = " ".join(str(r["detail"]) for r in s.db.all("EXPLAIN QUERY PLAN " + sql, *args))
        assert "USING INDEX" in detail or "USING COVERING INDEX" in detail, detail
        assert "SCAN tasks" not in detail and "SCAN " + "tasks" not in detail, detail

    real_exec = s.db.conn.execute
    seen = []

    def counting(sql, args=()):
        seen.append(sql)
        return real_exec(sql, args)

    monkeypatch.setattr(s.db.conn, "execute", counting)
    assert lease(c, OTHER) is None
    before = list(seen)
    seen.clear()
    with s.db.conn.transaction():
        for n in range(400):
            s.db.conn.execute("""INSERT INTO tasks(id,kind,status,project,worker_host,adapter,worker_id,
                                 created_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                              (f"hist-{n}", "run", "succeeded", PROJECT, "origin", "codex", ORIGIN,
                               old, old))
    seen.clear()
    assert lease(c, OTHER) is None
    after = list(seen)
    assert len(after) == len(before), (len(before), len(after))


# ---- Four reported regressions: list, detail and the real lease must agree ----------------

def test_released_origin_poll_does_not_block_other_worker(site):
    """Issue 1: root codex on origin, the only other station offers claude_code, the continuation
    merely prefers codex (soft), backdated past the grace with a stuck poll flag on origin. List
    and detail both report unpolled, and the idle other station really leases it."""
    s, c, key = site
    register(c, "other", "w", ["claude_code"])
    root, sha = chain(site)
    tid = submit(c, key, prompt="follow-up requirement", continue_from=root, prefer="codex",
                 resource_class="light")
    t = s.get_task(tid)
    assert (t["adapter"], t["adapter_inherited"], t["prefer"], t["pin_worker"]) == ("codex", 1, "codex", None)
    backdate(s, tid, 901, root)
    s.polling[ORIGIN] = 1
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["queue_reason"] == "awaiting_lease"
        assert view["handoff_reason"] == "unpolled"
        assert view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code", got
    assert got["attempt"] == 0 and not got.get("native_session_id")
    assert sha in got["prompt"] and "follow-up requirement" in got["prompt"]
    assert "native-origin-root" not in str(got)
    assert lease(c, OTHER) is None and lease(c, THIRD) is None and lease(c, ORIGIN) is None
    handoff = [r for r in s.receipts.history(s.db, tid) if r["type"] == "handoff"]
    assert len(handoff) == 1 and handoff[0]["reason"] == "unpolled"
    assert handoff[0]["from_worker"] == ORIGIN and handoff[0]["to_worker"] == OTHER
    assert handoff[0]["to_adapter"] == "claude_code"


def test_released_origin_active_claim_keeps_native_session(site):
    """Issue 1: the same released shape still lets the origin's own active lease take the turn back
    with its native session and without a handoff."""
    s, c, key = site
    register(c, "other", "w", ["claude_code"])
    root, _ = chain(site)
    tid = submit(c, key, prompt="follow-up requirement", continue_from=root, prefer="codex",
                 resource_class="light")
    backdate(s, tid, 901, root)
    s.polling[ORIGIN] = 1
    detail, listed = task(c, key, tid), row(c, key, tid)
    assert detail["handoff_reason"] == listed["handoff_reason"] == "unpolled"
    assert detail["queue_detail"] == listed["queue_detail"] == "origin_not_claiming"
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["adapter"] == "codex"
    assert got["native_session_id"] == "native-origin-root" and not got.get("handoff")
    assert not any(r["type"] == "handoff" for r in s.receipts.history(s.db, tid))


def test_cancelled_never_leased_task_does_not_reset_release(site):
    """Issue 2: project concurrency 1, backdated past the grace with a stuck poll; cancelling an
    unrelated order that was never leased must not count as a project slot release."""
    s, c, key = site
    r = c.put(f"/v1/projects/{PROJECT}/concurrency", headers=ADMIN, json={"concurrency_limit": 1})
    assert r.is_success, r.text
    root, _ = chain(site)
    tid = continuation(site, root)
    unrelated = submit(c, key, prompt="unrelated never leased", pin_worker=ORIGIN)
    backdate(s, tid, 901, root)
    s.polling[ORIGIN] = 1
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    r = c.post(f"/v1/tasks/{unrelated}/cancel", headers=key)
    assert r.is_success, r.text
    cancelled = s.get_task(unrelated)
    assert cancelled["status"] == "cancelled" and cancelled["leased_at"] is None and cancelled["finished_at"]
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code", got
    assert not got.get("native_session_id")
    handoff = [r for r in s.receipts.history(s.db, tid) if r["type"] == "handoff"]
    assert len(handoff) == 1 and handoff[0]["reason"] == "unpolled"


def test_cancelled_leased_task_still_counts_as_release(site):
    """Issue 2 companion: a task that really held the project slot and was cancelled does release
    it, so a polling origin keeps the short grace and can still claim its turn."""
    s, c, key = site
    r = c.put(f"/v1/projects/{PROJECT}/concurrency", headers=ADMIN, json={"concurrency_limit": 1})
    assert r.is_success, r.text
    root, _ = chain(site)
    tid = continuation(site, root)
    busy = submit(c, key, prompt="busy in project", pin_worker=ORIGIN, priority=0)
    got = lease(c, ORIGIN)
    assert got and got["id"] == busy and got["adapter"] == "codex", got
    backdate(s, tid, 901, root)
    s.polling[ORIGIN] = 1
    r = c.post(f"/v1/tasks/{busy}/cancel", headers=key)
    assert r.is_success, r.text
    assert s.get_task(busy)["leased_at"] is not None
    assert not task(c, key, tid).get("handoff_reason")
    assert row(c, key, tid).get("handoff_reason") is None
    assert lease(c, OTHER) is None
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["native_session_id"] == "native-origin-root"
    assert not got.get("handoff")


def seed_origin_codex_recovery(s, health_at, task_ok_at, task_ok_leased_at):
    s.db.run("INSERT OR IGNORE INTO adapter_usage(host, adapter) VALUES('origin','codex')")
    s.db.run("UPDATE adapter_usage SET health='auth', health_at=?, task_ok_at=?, task_ok_leased_at=? "
             "WHERE host='origin' AND adapter='codex'", health_at, task_ok_at, task_ok_leased_at)


def complete_unrelated_short(site, wid=ORIGIN, adapter=None):
    s, c, key = site
    kw = {"adapter": adapter} if adapter else {}
    short = submit(c, ADMIN, prompt="unrelated short", pin_worker=wid, priority=0, **kw)
    got = lease(c, wid)
    assert got and got["id"] == short, got
    finish(c, short, wid)
    return short


def test_unrelated_success_does_not_refresh_executor_unblock_time(site):
    """Issue 3: the origin's codex recovered from an auth probe (health auth at -480s, task ok at
    -320s). Completing another unrelated short order must not refresh that unblock time and cost
    a backdated continuation its transfer eligibility."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    seed_origin_codex_recovery(s, s.now(-480), s.now(-320), s.now(-360))
    backdate(s, tid, 901, root)
    s.polling[ORIGIN] = 1
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    complete_unrelated_short(site, ORIGIN)
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code", got
    assert not got.get("native_session_id")


def test_recovered_executor_keeps_short_grace_then_hands_off(site):
    """Issue 3: a recovery that just happened keeps the short grace for the polling origin; once
    that grace has passed, a later unrelated success still does not move the unblock time."""
    s, c, key = site
    root, _ = chain(site)
    tid = continuation(site, root)
    seed_origin_codex_recovery(s, s.now(-480), s.now(), s.now(-20))
    backdate(s, tid, 901, root)
    s.polling[ORIGIN] = 1
    assert not task(c, key, tid).get("handoff_reason")
    assert lease(c, OTHER) is None
    # Time passes well beyond the short grace (the recovery evidence itself is now old).
    seed_origin_codex_recovery(s, s.now(-480), s.now(-320), s.now(-360))
    complete_unrelated_short(site, ORIGIN)
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code", got


def issue4_site(site):
    """Origin machine: one Codex slot and one Claude slot; the origin worker offers both."""
    s, c, key = site
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('origin','codex',1),('origin','claude_code',1)")
    root, _ = chain(site)
    register(c, "origin", "w", ["codex", "claude_code"])
    busy = submit(c, ADMIN, prompt="busy codex", pin_worker=ORIGIN, priority=0, adapter="codex")
    got = lease(c, ORIGIN)
    assert got and got["id"] == busy and got["adapter"] == "codex", got
    tid = continuation(site, root)
    backdate(s, tid, 180, root)
    s.polling[ORIGIN] = 1
    return root, busy, tid


@pytest.fixture
def release_clock(site, monkeypatch):
    """Keep browser/API round trips inside one instant of the sub-second grace."""
    from datetime import datetime, timedelta
    s = site[0]
    at = datetime.fromisoformat(s.now())
    monkeypatch.setattr(s, "now", lambda offset=0: (at + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))


def test_codex_slot_release_keeps_short_grace_for_polling_origin(site, release_clock):
    """Issue 4: a busy Codex slot permits immediate handoff;
    when the Codex slot frees on the polling origin, the origin keeps the real executor's short
    grace instead of another station taking the turn immediately."""
    s, c, key = site
    root, busy, tid = issue4_site(site)
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "busy"
        assert view["queue_reason"] == "awaiting_lease"
    finish(c, busy, ORIGIN)
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert not view.get("handoff_reason"), view
        assert view.get("queue_detail") != "origin_not_claiming", view
    assert lease(c, OTHER) is None and lease(c, THIRD) is None
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["adapter"] == "codex"
    assert got["native_session_id"] == "native-origin-root" and not got.get("handoff")
    assert not any(r["type"] == "handoff" for r in s.receipts.history(s.db, tid))


def test_codex_release_grace_expires_and_unrelated_claude_finish_does_not_reset(site, release_clock):
    """Issue 4: after the short grace the Codex release expires and the turn is handed off; an
    unrelated Claude order finishing on the same machine never moves the Codex release time."""
    s, c, key = site
    root, busy, tid = issue4_site(site)
    finish(c, busy, ORIGIN)
    assert lease(c, OTHER) is None
    s.db.run("UPDATE tasks SET finished_at=? WHERE id=?", s.now(-61), busy)
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    complete_unrelated_short(site, ORIGIN, adapter="claude_code")
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert view["handoff_reason"] == "unpolled" and view["queue_detail"] == "origin_not_claiming"
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["adapter"] == "claude_code", got
    assert not got.get("native_session_id")


def test_codex_release_grace_does_not_delay_unrelated_work(site, release_clock):
    """Issue 4: while the polling origin keeps its short grace for the Codex continuation, an
    unrelated new order is still leased immediately by another station."""
    s, c, key = site
    root, busy, tid = issue4_site(site)
    finish(c, busy, ORIGIN)
    other_job = submit(c, ADMIN, prompt="independent job", priority=0, pin_worker=OTHER)
    got = lease(c, OTHER)
    assert got and got["id"] == other_job and got["adapter"] in ("claude_code", "codex"), got
    assert s.get_task(tid)["status"] == "queued"
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert not view.get("handoff_reason")
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["native_session_id"] == "native-origin-root"


def test_codex_slot_release_on_other_worker_of_host_keeps_short_grace(site, release_clock):
    """Issue 4: a machine executor slot is host-wide. An order on another worker of the same host
    holds the Codex slot; when it frees, the polling origin still keeps the short grace."""
    s, c, key = site
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('origin','codex',1),('origin','claude_code',1)")
    root, _ = chain(site)
    register(c, "origin", "w", ["codex", "claude_code"])
    register(c, "origin", "x", ["codex"])
    busy = submit(c, ADMIN, prompt="busy codex elsewhere", pin_worker="origin:x", priority=0, adapter="codex")
    got = lease(c, "origin:x")
    assert got and got["id"] == busy and got["adapter"] == "codex", got
    tid = continuation(site, root)
    backdate(s, tid, 180, root)
    s.polling[ORIGIN] = 1
    assert task(c, key, tid)["handoff_reason"] == "busy"
    finish(c, busy, "origin:x")
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert not view.get("handoff_reason"), view
        assert view.get("queue_detail") != "origin_not_claiming", view
    assert lease(c, OTHER) is None and lease(c, THIRD) is None
    got = lease(c, ORIGIN)
    assert got and got["id"] == tid and got["native_session_id"] == "native-origin-root"


@pytest.mark.parametrize("binding", ["named", "local", "private", "pin"])
def test_codex_release_keeps_hard_bindings(site, binding):
    """Issue 4: the new machine-slot release timing never loosens named sessions, local unpushed
    work, private pools or an explicit pin."""
    s, c, key = site
    s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('origin','codex',1),('origin','claude_code',1)")
    root, _ = chain(site, **({"session_key": "named-thread"} if binding == "named" else {}),
                    **({"pin_worker": ORIGIN} if binding == "pin" else {}))
    register(c, "origin", "w", ["codex", "claude_code"])
    if binding == "local":
        data = json.loads(s.get_task(root)["result"])
        data.pop("push", None)
        data["commit_sha"] = "c" * 40
        s.db.run("UPDATE tasks SET result=? WHERE id=?", json.dumps(data), root)
    busy = submit(c, ADMIN, prompt="busy codex", pin_worker=ORIGIN, priority=0, adapter="codex")
    assert lease(c, ORIGIN)["id"] == busy
    tid = continuation(site, root)
    if binding == "private":
        s.record_pool("origin", "private", [], "synthetic")
    backdate(s, tid, 901, root)
    finish(c, busy, ORIGIN)
    s.polling[ORIGIN] = 1
    assert lease(c, OTHER) is None and lease(c, THIRD) is None
    detail, listed = task(c, key, tid), row(c, key, tid)
    for view in (detail, listed):
        assert not view.get("handoff_reason"), view
        assert view["queue_reason"] != "awaiting_lease" or view.get("queue_detail") != "origin_not_claiming"
    assert s.get_task(tid)["status"] == "queued"
    if binding != "private":
        got = lease(c, ORIGIN)
        assert got and got["id"] == tid
