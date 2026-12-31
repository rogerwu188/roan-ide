"""Synthetic long polls. Exercise delivery, timeout, reconnect and negative admission caching."""
import asyncio
import time

import pytest

from sources_util import pool, previous_order  # noqa: F401


class Connected:
    async def is_disconnected(self):
        return False


async def until(condition, seconds=3):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end
        await asyncio.sleep(.005)


def open_poll(s, wid, connection=None):
    return asyncio.create_task(s.lease(s.LeaseIn(worker_id=wid), connection or Connected(), wait=10))


async def close(*tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
@pytest.mark.parametrize("transition", ["register", "offline"])
def test_worker_transition_closes_only_its_pending_polls(pool, monkeypatch, transition):
    s = pool.s
    wid, other = pool.machine("one"), pool.machine("two")
    monkeypatch.setattr(s, "package_info", lambda: {})
    monkeypatch.setattr(s, "LEASE_IDLE_SECONDS", 60)

    async def exercise():
        old = [open_poll(s, wid), open_poll(s, wid)]
        live = open_poll(s, other)
        try:
            await until(lambda: len(s.db.lease_wakeup.dispatch.polls) == 3)
            if transition == "register":  # no offline notification or generation from a legacy worker
                await s.register(s.RegisterIn(name="w", host="one", adapters=["codex"]))
            else:
                await s.offline(s.WorkerIn(worker_id=wid))
                await s.heartbeat(s.HeartbeatIn(worker_id=wid))
            assert await asyncio.wait_for(asyncio.gather(*old), 2) == [{"task": None}] * 2
            assert not s.idle_polls(wid) and wid not in s.poll_offers
            assert not live.done()
            tid = pool.submit(pin_worker=other)
            assert (await asyncio.wait_for(live, 2))["task"]["id"] == tid
        finally:
            await close(*old, live)

    asyncio.run(exercise())


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
@pytest.mark.parametrize("replay", [False, True])
def test_registration_between_claim_and_reply(pool, monkeypatch, replay):
    s = pool.s
    wid = pool.machine("one", claude=None)
    monkeypatch.setattr(s, "package_info", lambda: {})
    tid = pool.submit(adapter="codex")
    body = s.LeaseIn(worker_id=wid, request_id="a" * 32)

    class Reconnecting(Connected):
        async def is_disconnected(self):
            if pool.task(tid)["status"] == "leased":  # the original response has not been sent yet
                await s.register(s.RegisterIn(name="w", host="one", adapters=["codex"]))
                if replay:
                    assert (await s.lease(body, Connected(), wait=0))["task"]["id"] == tid
            return False

    assert asyncio.run(s.lease(body, Reconnecting(), wait=0)) == {"task": None}
    task = pool.task(tid)
    assert task["status"] == ("leased" if replay else "queued")
    assert task["attempt"] == 0


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
@pytest.mark.parametrize("pinned", [False, True])
def test_two_orders_only_two_recipients(pool, monkeypatch, pinned):
    s = pool.s
    workers = [pool.machine(f"station{i}", claude=None) for i in range(8)]
    monkeypatch.setattr(s, "polling", {})
    calls, recipients = [], []
    wake = s.db.lease_wakeup
    wait = wake.wait

    async def observe(poll, timeout):
        await wait(poll, timeout)
        if poll.choice:
            recipients.append(poll.wid)

    monkeypatch.setattr(wake, "wait", observe)
    # Count actual claims separately from the broker's candidate checks.
    take = s._try_lease

    def counted(w):
        calls.append(w["id"])
        return take(w)

    monkeypatch.setattr(s, "_try_lease", counted)

    async def exercise():
        requests = [open_poll(s, wid) for wid in workers]
        try:
            await until(lambda: len(s.db.lease_wakeup.dispatch.polls) == 8)
            ids = {s.create_task(s.TaskIn(prompt="job", pin_worker=wid if pinned else None))[0]["id"] for wid in workers[-2:]}
            await until(lambda: sum(task.done() for task in requests) >= 2)
            assert {task.result()["task"]["id"] for task in requests if task.done()} == ids
            assert len(calls) == len(set(calls)) == 2
            assert sorted(recipients) == sorted(calls)
            if pinned:
                assert sorted(calls) == workers[-2:]
        finally:
            await close(*requests)
        assert not s.db.lease_wakeup.dispatch.polls and not s.db.lease_wakeup.dispatch.offers

    asyncio.run(exercise())


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
@pytest.mark.parametrize("disconnect", [True, False])
def test_unanswered_preferred_poll_is_replaced(pool, monkeypatch, disconnect):
    s = pool.s
    first = pool.machine("a", codex=None)
    second = pool.machine("b", claude="relay", codex=None)
    monkeypatch.setattr(s, "polling", {})
    monkeypatch.setattr(s, "LEASE_IDLE_SECONDS", 60)
    original = s.db.lease_wakeup.wait
    notified = asyncio.Event()

    async def lose_signal(poll, timeout):
        if poll.wid == first:
            await poll.event.wait()
            notified.set()
            await asyncio.Event().wait()
        else:
            await original(poll, timeout)

    monkeypatch.setattr(s.db.lease_wakeup, "wait", lose_signal)

    async def exercise():
        a, b = open_poll(s, first), open_poll(s, second)
        try:
            await until(lambda: len(s.db.lease_wakeup.dispatch.polls) == 2)
            tid = s.create_task(s.TaskIn(prompt="job", task_type="coding"))[0]["id"]
            await asyncio.wait_for(notified.wait(), 2)
            assert not b.done()
            if disconnect:
                a.cancel()
            result = await asyncio.wait_for(b, 2)
            assert result["task"]["id"] == tid
            assert pool.task(tid)["worker_id"] == second
            assert s.db.one("SELECT COUNT(*) n FROM events WHERE kind='leased'")["n"] == 1
        finally:
            await close(a, b)

    # This fallback scenario permits the API while a subscription is still idle.
    with previous_order(s):
        asyncio.run(exercise())


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
def test_unrelated_enqueue_and_repoll_do_not_recheck_blocked_order(pool, monkeypatch):
    s = pool.s
    wid = pool.machine("a", slots=5)
    pool.usage("a", "codex", pct=0)
    monkeypatch.setattr(s, "polling", {})
    monkeypatch.setattr(s, "LEASE_IDLE_SECONDS", 60)
    calls = []
    project = s.continuation.project

    def observed(site, t, *args, **kwargs):
        calls.append(t["id"])
        return project(site, t, *args, **kwargs)

    monkeypatch.setattr(s.continuation, "project", observed)

    async def exercise():
        blocked = s.create_task(s.TaskIn(prompt="blocked", adapter="codex",
                                         model=s.task_models.default_model(s, "codex")))[0]["id"]
        request = open_poll(s, wid)
        try:
            await until(lambda: blocked in s.db.lease_wakeup.dispatch.misses)
            calls.clear()
            ready = s.create_task(s.TaskIn(prompt="ready", adapter="claude_code"))[0]["id"]
            assert (await asyncio.wait_for(request, 2))["task"]["id"] == ready
            request = open_poll(s, wid)
            await asyncio.sleep(.05)
            assert blocked not in calls
            s.record_auto_quota("a", "codex", dict(pct=80, reset=None, window="5h", windows={}))
            assert (await asyncio.wait_for(request, 2))["task"]["id"] == blocked
        finally:
            await close(request)

    asyncio.run(exercise())


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
def test_offered_slot_is_rechecked_and_another_worker_can_claim(pool, monkeypatch):
    s = pool.s
    first, second = [pool.machine(host, slots=1, claude=None) for host in ("one", "two")]
    monkeypatch.setattr(s, "polling", {})
    take = s._try_lease
    called = []

    def race(w):
        called.append(w["id"])
        if len(called) == 1:
            s.op_set_slots(w["host"], "codex", 0)
        return take(w)

    monkeypatch.setattr(s, "_try_lease", race)

    async def exercise():
        polls = [open_poll(s, wid) for wid in (first, second)]
        try:
            await until(lambda: len(s.db.lease_wakeup.dispatch.polls) == 2)
            tid = s.create_task(s.TaskIn(prompt="race", adapter="codex"))[0]["id"]
            done, _ = await asyncio.wait(polls, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == 1 and next(iter(done)).result()["task"]["id"] == tid
            assert called == [first, second] and pool.task(tid)["worker_id"] == second
        finally:
            await close(*polls)

    asyncio.run(exercise())


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
def test_reconnecting_poll_does_not_read_unchanged_queue(pool, monkeypatch):
    s = pool.s
    wid = pool.machine("only", claude=None)
    monkeypatch.setattr(s, "polling", {})
    scans = []
    queue = s.lease_queue

    def counted():
        scans.append(1)
        return queue()

    monkeypatch.setattr(s, "lease_queue", counted)

    async def exercise():
        s.create_task(s.TaskIn(prompt="blocked", adapter="claude_code",
                               model=s.task_models.default_model(s, "claude_code")))
        dispatch = s.db.lease_wakeup.dispatch
        first = open_poll(s, wid)
        try:
            await until(lambda: dispatch.idle_keys)
        finally:
            await close(first)
        assert len(scans) == 1
        second = open_poll(s, wid)
        try:
            await until(lambda: dispatch.polls)
            await asyncio.sleep(.02)
            assert len(scans) == 1
            tid = s.create_task(s.TaskIn(prompt="ready", adapter="codex"))[0]["id"]
            assert (await asyncio.wait_for(second, 2))["task"]["id"] == tid
        finally:
            await close(second)

    asyncio.run(exercise())


@pytest.mark.parametrize("pool", [":memory:"], indirect=True)
def test_offer_does_not_survive_reassignment_or_bypass_the_writer(pool, monkeypatch):
    s = pool.s
    first, second = [pool.machine(host, claude=None) for host in ("a", "b")]
    monkeypatch.setattr(s, "polling", {})
    tid = s.create_task(s.TaskIn(prompt="move", pin_worker=first))[0]["id"]
    take = s._try_lease
    calls = []

    def move(w):
        calls.append(w["id"])
        if len(calls) == 1:
            # The dispatcher chose the first poll, but the submitter changed
            # the binding before it reached BEGIN IMMEDIATE.
            s.db.run("UPDATE tasks SET pin_worker=? WHERE id=?", second, tid)
            s.db.lease_wakeup.notify()
        return take(w)

    monkeypatch.setattr(s, "_try_lease", move)

    async def exercise():
        requests = [open_poll(s, wid) for wid in (first, second)]
        try:
            assert (await asyncio.wait_for(requests[1], 2))["task"]["id"] == tid
            assert calls == [first, second]
            assert pool.task(tid)["worker_id"] == second
            assert not requests[0].done()
        finally:
            await close(*requests)

    asyncio.run(exercise())
