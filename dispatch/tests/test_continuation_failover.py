f"""The last turn ended on {4:d}#. A fresh continuation must be claimable elsewhere immediately."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import perf_counter

import pytest

from test_continuation_poll_grace import (ORIGIN, OTHER, REPO, THIRD, WORKER, chain, continuation,
                                          lease, row, site, submit, task)  # noqa: F401

# Exercise the same REST handlers without counting shared filesystem sync
# latency against the long-poll deadline. The grace suite also covers file DBs.
pytestmark = pytest.mark.parametrize("site", [":memory:"], indirect=True)


def pressure(c, high=True):
    r = c.post("/w/heartbeat", headers=WORKER, json={"worker_id": ORIGIN, "machine": {
        "mem_total_mb": 8192, "mem_avail_mb": 4096, "mem": {"high": high}}})
    r.raise_for_status()


def check_context(c, tid, root, sha):
    got = lease(c, OTHER)
    assert got and got["id"] == tid and got["attempt"] == 0
    assert got["base_ref"] == sha and got["start_from"]["task"] == root
    assert got["repo"] == REPO and got["push"] is True
    assert all(x in got["prompt"] for x in ("root requirement", "summary root: done", "ar/" + root,
                                            sha, "follow-up requirement"))
    assert not got["native_session_id"] and "native-origin-root" not in str(got)
    assert not lease(c, THIRD)


@pytest.mark.parametrize("fault,reason", [
    ("pressure", "memory_pressure"), ("full", "busy"), ("offline", "offline"),
    ("quota", "quota"), ("maintenance", "unavailable"), ("paused", "unavailable"),
    ("local", "busy"), ("low", "memory_short"),
])
def test_previous_public_pin_never_waits_on_blocked_origin(site, fault, reason):
    s, c, key = site
    s.set_machine("origin", {"num": 4})
    s.set_machine("other", {"num": 3})
    root, sha = chain(site, pin_worker=f"{4:d}#")
    busy = None
    if fault == "pressure":
        pressure(c)
    elif fault == "low":
        c.post("/w/heartbeat", headers=WORKER, json={"worker_id": ORIGIN, "machine": {
            "mem_total_mb": 8192, "mem_avail_mb": 900}}).raise_for_status()
    elif fault == "full":
        s.op_set_slots("origin", "codex", 1)
        busy = submit(c, key, prompt="still running", pin_worker=ORIGIN)
        assert lease(c, ORIGIN)["id"] == busy
    elif fault == "quota":
        s.apply_usage_report("origin", {"codex": {"health": "quota"}})
    elif fault == "maintenance":
        s.db.run("UPDATE workers SET maintenance_at=? WHERE id=?", s.now(), ORIGIN)
    elif fault == "paused":
        s.db.run("INSERT OR REPLACE INTO machine_leases(host,paused_at) VALUES(?,?)", "origin", s.now())
    elif fault == "local":
        c.post("/w/heartbeat", headers=WORKER, json={"worker_id": ORIGIN, "admission_paused": True}).raise_for_status()
    else:
        s.db.run("UPDATE workers SET status='offline' WHERE id=?", ORIGIN)
    # An outstanding request must not reserve a turn for an ineligible machine.
    s.polling[ORIGIN] = 1
    tid = continuation(site, root)
    for view in (task(c, key, tid), row(c, key, tid)):
        assert view.get("handoff_reason") == reason
        assert view["queue_reason"] == "awaiting_lease"
    check_context(c, tid, root, sha)
    assert s.get_task(root)["status"] == "succeeded" and s.get_task(root)["worker_id"] == ORIGIN
    if busy:
        assert s.get_task(busy)["status"] == "leased"


@pytest.mark.parametrize("edge", ["pressure", "low", "quota", "full", "local"])
def test_origin_transition_wakes_another_parked_poll(site, monkeypatch, edge):
    s, c, key = site
    root, sha = chain(site)
    pressure(c, False)
    if edge == "full":
        s.op_set_slots("origin", "codex", 1)
        busy = submit(c, key, prompt="urgent", pin_worker=ORIGIN, priority=0)
    s.polling[ORIGIN] = 1
    tid = continuation(site, root)
    parked = Event()
    wait = s.db.lease_wakeup.wait

    async def park(generation, timeout):
        parked.set()
        await wait(generation, 4)

    monkeypatch.setattr(s.db.lease_wakeup, "wait", park)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(lease, c, OTHER, 3)
        assert parked.wait(2)
        started = perf_counter()
        if edge == "pressure":
            pressure(c)
        elif edge == "low":
            c.post("/w/heartbeat", headers=WORKER, json={"worker_id": ORIGIN, "machine": {
                "mem_total_mb": 8192, "mem_avail_mb": 900, "mem": {"high": False}}}).raise_for_status()
        elif edge == "quota":
            s.apply_usage_report("origin", {"codex": {"health": "quota"}})
        elif edge == "full":
            assert lease(c, ORIGIN)["id"] == busy
        else:
            c.post("/w/heartbeat", headers=WORKER, json={"worker_id": ORIGIN,
                                                        "admission_paused": True}).raise_for_status()
        got = result.result(timeout=1)
        elapsed = perf_counter() - started
    print("continuation", edge, round(elapsed * 1000, 2), "ms")
    assert elapsed < 1
    assert got["id"] == tid and got["base_ref"] == sha and got["native_session_id"] is None
    assert "ar/" + root in got["prompt"] and "summary root: done" in got["prompt"]


def test_existing_system_copy_of_parent_pin_can_move_but_user_pin_stays(site):
    s, c, key = site
    root, sha = chain(site, pin_worker=ORIGIN)
    pressure(c)
    tid = continuation(site, root)
    s.db.run("UPDATE tasks SET pin_worker=?,pin_source='user' WHERE id=?", ORIGIN, tid)
    assert lease(c, OTHER) is None
    s.db.run("UPDATE tasks SET pin_source='system' WHERE id=?", tid)
    check_context(c, tid, root, sha)


def test_text_only_history_follows_without_native_state(site):
    # No machine named: a named one is kept instead (test_continuation_pin_inherit.py).
    s, c, key = site
    root = submit(c, key, prompt="x" * 700 + " last instruction")
    assert lease(c, ORIGIN)["id"] == root
    c.post(f"/w/tasks/{root}/complete", headers=WORKER, json={
        "worker_id": ORIGIN, "status": "succeeded", "native_session_id": "native-original",
        "result": {"final_text": "y" * 1100 + " last receipt"}}).raise_for_status()
    pressure(c)
    tid = continuation(site, root)
    got = lease(c, OTHER)
    assert got and got["id"] == tid and not got["native_session_id"]
    assert "last instruction" in got["prompt"] and "last receipt" in got["prompt"]
    assert "native-original" not in str(got) and "start_from" not in got
