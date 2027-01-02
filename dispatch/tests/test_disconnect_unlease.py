"""Suspend the poll after leasing, while another transition can supersede it."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from test_lease_reconnect import runtime  # noqa: F401


def snapshot(s, tid):
    return (s.get_task(tid),
            s.db.all("SELECT * FROM events WHERE task_id=? ORDER BY id", tid),
            s.db.all("SELECT * FROM receipts WHERE task_id=? ORDER BY seq", tid))


def check_return(s, tid, original):
    task, events, receipts = snapshot(s, tid)
    assert (task["status"], task["worker_id"], task["lease_expires_at"]) == ("queued", None, None)
    for key in ("created_at", "started_at", "attempt"):
        assert task[key] == original[key]
    assert sum(e["kind"] == "lease_returned" for e in events) == 1
    assert sum(r["type"] == "retry" for r in receipts) == 1


@pytest.mark.parametrize("change", ["reclaimed", "attempt", "worker", "running", "succeeded", "none"])
def test_disconnect(runtime, change):
    s, clock = runtime
    tid = s.create_task(s.TaskIn(prompt="synthetic"))[0]["id"]

    clock.t += 5

    async def scenario():
        resume = asyncio.Event()
        checking = asyncio.Event()
        first = True

        async def disconnected():
            nonlocal first
            if first:
                first = False
                return False
            checking.set()
            await resume.wait()
            return True

        poll = asyncio.create_task(s.lease(s.WorkerIn(worker_id="a"),
                                           SimpleNamespace(is_disconnected=disconnected), wait=0))
        await asyncio.wait_for(checking.wait(), timeout=5)
        old = s.get_task(tid)
        assert old["status"] == "leased"
        clock.t += 1
        if change == "reclaimed":
            s.unlease(tid, "a")
            new = s.try_lease(s.require_worker("a"))
            assert new["id"] == tid and new["attempt"] == old["attempt"]
            assert new["leased_at"] != old["leased_at"]
        elif change == "attempt":
            s.db.run("UPDATE tasks SET attempt=attempt+1 WHERE id=?", tid)
        elif change == "worker":
            s.db.run("UPDATE tasks SET worker_id='b' WHERE id=?", tid)
        elif change != "none":
            s.db.run("UPDATE tasks SET status=? WHERE id=?", change, tid)
        before = snapshot(s, tid)
        resume.set()
        assert await poll == {"task": None}
        if change == "none":
            check_return(s, tid, old)
        else:
            assert snapshot(s, tid) == before

    asyncio.run(scenario())


def test_concurrent_returns(runtime):
    s, clock = runtime
    tid = s.create_task(s.TaskIn(prompt="synthetic"))[0]["id"]
    clock.t += 5
    job = s.try_lease(s.require_worker("a"))
    original = s.get_task(tid)
    clock.t += 1
    barrier = Barrier(2)

    def give_back():
        barrier.wait(timeout=5)
        s.unlease(tid, "a", leased_at=job["leased_at"], attempt=job["attempt"])

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(give_back) for _ in range(2)]
        for future in futures:
            future.result()
    check_return(s, tid, original)


def test_replay_wins_race_with_original_disconnect(runtime):
    s, clock = runtime
    tid = s.create_task(s.TaskIn(prompt="synthetic"))[0]["id"]
    clock.t += 5
    body = s.LeaseIn(worker_id="a", request_id="a" * 32)

    async def scenario():
        async def connected():
            return False

        checks = 0

        async def disconnect():
            nonlocal checks
            checks += 1
            if checks == 1:
                return False
            retry = await s.lease(body, SimpleNamespace(is_disconnected=connected), wait=0)
            assert retry["task"]["id"] == tid
            return True

        assert await s.lease(body, SimpleNamespace(is_disconnected=disconnect), wait=0) == {"task": None}
        task, events, _ = snapshot(s, tid)
        assert task["status"] == "leased"
        assert [e["kind"] for e in events if e["kind"].startswith("lease")] == ["leased"]

    asyncio.run(scenario())


def test_slow_admission_keeps_loop_free_and_cancel_returns_the_grant(runtime, monkeypatch):
    import threading

    s, _ = runtime
    tid = s.create_task(s.TaskIn(prompt="synthetic"))[0]["id"]
    entered, release = threading.Event(), threading.Event()
    original = s.try_lease

    def delayed(w):
        task = original(w)
        assert task["id"] == tid
        entered.set()
        assert release.wait(10)
        return task

    async def scenario():
        async def connected():
            return False

        monkeypatch.setattr(s, "try_lease", delayed)
        poll = asyncio.create_task(s.lease(s.WorkerIn(worker_id="a"), SimpleNamespace(is_disconnected=connected), wait=0))
        try:
            assert await asyncio.to_thread(entered.wait, 8)
            assert (await s.healthz())["ok"]
            assert not poll.done()
            poll.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await poll
        assert s.get_task(tid)["status"] == "queued"
        assert not s.polling.get("a")

    asyncio.run(scenario())


def test_parked_poll_search_does_not_block_the_loop(runtime, monkeypatch):
    import threading

    s, _ = runtime
    dispatch = s.db.lease_wakeup.dispatch
    called = threading.Event()
    threads = []

    def choose(*_):
        threads.append(threading.get_ident())
        called.set()
        return None, None, [], None

    async def scenario():
        async def connected():
            return False

        monkeypatch.setattr(dispatch, "select", choose)
        poll = asyncio.create_task(s.lease(s.WorkerIn(worker_id="a"), SimpleNamespace(is_disconnected=connected), wait=15))
        try:
            assert await asyncio.to_thread(called.wait, 8)
            assert threading.get_ident() not in threads
        finally:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)

    asyncio.run(scenario())
