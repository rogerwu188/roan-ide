"""Wall-clock checks using real lease transactions and synthetic in-process workers."""
import asyncio
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from server import app as s
from test_lease_admission import client, heartbeat, lease, register, submit, occupy, WORKER  # noqa: F401


@pytest.mark.parametrize("event", ["submit", "memory", "pressure", "quota", "manual", "release"])
def test_wake_with_no_poll_timeout(client, monkeypatch, event):
    wid = register(client, slot_cap=1)
    if event == "memory":
        heartbeat(client, wid, machine={"mem_avail_mb": 900})
    if event == "pressure":
        heartbeat(client, wid, machine={"mem_avail_mb": 4096, "mem":{"high":True}})
    if event == "quota":
        heartbeat(client, wid, usage={"codex":{"health":"quota"}})
    if event == "manual":
        client.put("/v1/usage/host3/codex", json={"manual_pct":0}).raise_for_status()
    if event == "release":
        busy = occupy(client, wid)
    tid = None if event == "submit" else submit(client)
    ready = Event()
    wait = s.db.lease_wakeup.wait

    async def park(gen, timeout):
        ready.set()
        await wait(gen, 4)

    monkeypatch.setattr(s.db.lease_wakeup, "wait", park)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(lease, client, wid, 3)
        assert ready.wait(4)
        start = time.perf_counter()
        if event == "submit":
            tid = submit(client)
        elif event == "release":
            client.post(f"/w/tasks/{busy}/complete", headers=WORKER,
                        json={"worker_id":wid,"status":"succeeded"}).raise_for_status()
        elif event == "quota":
            heartbeat(client, wid, usage={"codex":{"health":"ok"}})
        elif event == "manual":
            client.put("/v1/usage/host3/codex", json={"manual_pct":90}).raise_for_status()
        else:
            heartbeat(client, wid, machine={"mem_avail_mb":4096, "mem":{"high":False}})
        assert result.result(timeout=3)["id"] == tid
        delay = time.perf_counter() - start
        print(event, round(delay*1000, 2), "ms")
        assert delay < 0.2


@pytest.mark.parametrize("upgraded", [False, True])
def test_100_submissions_5_machines_50_slots(client, upgraded):
    # One long-poll loop per machine, as on a real worker. No executor processes.
    hosts = [register(client, i+3, slot_cap=None, slot_cap_hint=2,
                      machine={"cpu_busy_pct": 5 + i*10, "mem_total_mb": 65536, "mem_avail_mb": 50000 - i*1000})
             if upgraded else register(client, i+3, slot_cap=10) for i in range(5)]
    for wid in hosts:
        s.op_set_slots(s.require_worker(wid)["host"], "codex", 10)

    class Connected:
        async def is_disconnected(self):
            return False

    async def burst():
        start = time.perf_counter()
        accepted = {}
        active = {}
        gate = asyncio.Event()

        async def send(i):
            await gate.wait()
            task, _ = s.create_task(s.TaskIn(prompt=f"synthetic {i}", adapter="codex"))
            return task["id"]

        async def drain(wid, count):
            for _ in range(count):
                task = (await s.lease(s.LeaseIn(worker_id=wid), Connected(), wait=5))["task"]
                assert task and task["id"] not in accepted
                accepted[task["id"]] = time.perf_counter() - start
                active[task["id"]] = wid
                await asyncio.sleep(0)

        async def finish(tid):
            await s.complete(tid, s.CompleteIn(worker_id=active.pop(tid), status="succeeded"))

        senders = [asyncio.create_task(send(i)) for i in range(100)]
        first = [asyncio.create_task(drain(wid, 10)) for wid in hosts]
        await asyncio.sleep(0)
        gate.set()
        submitted = set(await asyncio.gather(*senders))
        await asyncio.gather(*first)
        assert len(active) == 50 and all(s.worker_load(w) == 10 for w in hosts)
        assert not (await s.lease(s.LeaseIn(worker_id=hosts[0]), Connected(), wait=0))["task"]
        assert s.drain_view()["queued"] == 50
        initial = list(active)
        refilled = active[initial[0]]
        waiting = asyncio.create_task(drain(refilled, 1))
        await asyncio.sleep(0)
        freed = time.perf_counter()
        await finish(initial[0])
        await waiting
        refill = time.perf_counter()-freed
        assert len(active) == 50 and s.drain_view()["queued"] == 49
        for tid in initial[1:]:
            await finish(tid)
        await asyncio.gather(*(drain(w, 9 if w == refilled else 10) for w in hosts))
        assert set(accepted) == submitted and len(active) == 50
        times = sorted(accepted.values())
        print("seconds median=%.4f p90=%.4f max=%.4f refill=%.4f" %
              (statistics.median(times),times[89],times[-1],refill))
        assert refill < .2 and times[-1] < 3

    asyncio.run(burst())


def test_known_quota_reset_wakes_parked_request_without_heartbeat(client, monkeypatch):
    wid = register(client)
    tid = submit(client)
    s.db.run("INSERT OR REPLACE INTO adapter_usage(host,adapter,quota_until) VALUES(?,?,?)",
             "host3", "codex", s.now(.35))
    parked = Event()
    wait = s.db.lease_wakeup.wait

    async def park(generation, timeout):
        parked.set()
        await wait(generation, 4)

    monkeypatch.setattr(s.db.lease_wakeup, "wait", park)
    with ThreadPoolExecutor(max_workers=1) as pool:
        response = pool.submit(lease, client, wid, 3)
        assert parked.wait(1)
        assert response.result(timeout=1)["id"] == tid
