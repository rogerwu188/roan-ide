"""One held request instead of a poll per order: real HTTP between the worker's Inbox/Watch and the server."""
import asyncio
import contextlib
import socket
import time

import httpx
import pytest
import uvicorn

from test_task_append import (WORKER, append, claim, new_key, open_channel, rt, status, submit,  # noqa: F401
                              wact)
import test_task_append_v2 as v2
from worker import network, task_append as wapp

rt2 = v2.rt


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Site:
    """The server on a port, a worker's HTTP client, and what went over it."""

    def __init__(self, s, monkeypatch, port=None):
        self.s, self.monkeypatch, self.port = s, monkeypatch, port or free_port()
        self.calls, self.down, self.old = [], False, False

    async def start(self):
        self.server = uvicorn.Server(uvicorn.Config(self.s.app, host="127.0.0.1", port=self.port, lifespan="off",
                                                    log_level="error", timeout_graceful_shutdown=1))
        self.serving = asyncio.create_task(self.server.serve())
        await until(lambda: self.server.started)

    async def stop(self):
        self.monkeypatch.setattr(self.s, "http_server", self.server)
        self.server.should_exit = True
        self.s.db.append_hub.notify()       # what TimedServer.wake_polls does
        await self.serving
        self.monkeypatch.setattr(self.s, "http_server", None)

    async def post(self, path, body):
        self.calls.append((path, body.get("action")))
        if self.down:
            raise httpx.ConnectError("cable pulled")
        if self.old and path == wapp.WATCH_PATH:
            return httpx.Response(404, json={"detail": "Not Found"})
        return await self.http.post(f"http://127.0.0.1:{self.port}{path}", json=body)

    def polls(self):
        return sum(action == "poll" for _, action in self.calls)

    def watches(self):
        return sum(path == wapp.WATCH_PATH for path, _ in self.calls)

    def inbox(self, tid, task, watch, host="one", workdir=None):
        owner = dict(worker_id=host + ":w", attempt=task["attempt"], leased_at=task["leased_at"])
        box = wapp.Inbox(self.post, tid, owner, lambda: False, workdir, watch)
        box.receiver = asyncio.create_task(box.receive())
        return box


@contextlib.asynccontextmanager
async def site(s, monkeypatch):
    it = Site(s, monkeypatch)
    it.http = network.Channels(dict(WORKER, **{"User-Agent": "test"}))
    await it.start()
    try:
        yield it
    finally:
        await it.stop()
        await it.http.aclose()


async def until(ready, seconds=5.0):
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


def run(work, seconds=40):
    asyncio.run(asyncio.wait_for(work, seconds))


async def add(c, h, tid, prompt, key=None):
    r = await asyncio.to_thread(append, c, h, tid, prompt, key)
    assert r.status_code == 201, r.text
    return r.json()["addition"]["id"]


async def seal_all(box):
    """What the serial resume loop does with the inbox; returns the ids in the order they were executed."""
    done = []

    async def resume(text, key, number):
        done.append(key)
        return dict(state="done", reply=f"r{number}", reason="")

    await box.drain(resume)
    return done


@pytest.mark.parametrize("stage", ["queued", "preparing", "running"])
def test_delivered_in_order_and_once_at_every_stage(rt, monkeypatch, stage):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]

    async def work():
        ids = []
        async with site(s, monkeypatch) as net:
            async def three():
                for n in range(3):
                    ids.append(await add(c, a, tid, f"step {n}"))
            if stage == "queued":
                await three()
            task = await asyncio.to_thread(claim, c, tid)
            if stage == "preparing":
                await three()
            watch = wapp.Watch(net.post)
            box = net.inbox(tid, task, watch)
            await until(lambda: watch.ok)
            started = time.monotonic()
            if stage == "running":
                polls = net.polls()
                await asyncio.sleep(2.5)
                assert net.polls() == polls             # nothing to fetch, nothing asked
                started = time.monotonic()
                await three()
            await until(lambda: len(box.known) == 3, 3)
            assert time.monotonic() - started < 3
            assert list(box.known) == ids
            assert await seal_all(box) == ids           # in order, each once
            assert not watch.inboxes and watch.task is None
            await until(lambda: not s.db.append_hub.waiters)
        assert [(i["id"], i["state"]) for i in status(c, a, tid)["additions"]] == [(i, "done") for i in ids]

    run(work())


def test_attachments_are_announced_and_fetched(rt2, monkeypatch):
    s, c = rt2.s, rt2.c
    v2.register(c)
    _, key = v2.new_key(c)
    tid = v2.submit(c, key)["id"]
    task = v2.lease(c, tid)

    async def work():
        async with site(s, monkeypatch) as net:
            net.http.headers.update(v2.WORKER)
            net.http.reports.headers.update(v2.WORKER)
            watch = wapp.Watch(net.post)
            box = net.inbox(tid, task, watch, v2.ONE.rpartition(":")[0], rt2.tmp_path)
            await until(lambda: watch.ok)
            file = await asyncio.to_thread(v2.upload, c, key)
            r = await asyncio.to_thread(lambda: c.post(f"/v1/tasks/{tid}/append", headers=key, json=dict(
                prompt="look", attachments=[file["id"]])))
            assert r.status_code == 201, r.text
            aid = r.json()["addition"]["id"]
            await until(lambda: aid in box.known, 3)
            assert [f[0] for f in box.manifests[aid]] == [file["id"]]
            box.end.set()
            box.wake.set()
            await box.receiver

    run(work())


def test_lost_announcement_is_found_by_the_recheck(rt, monkeypatch):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)
    assert 10 <= s.task_append.WATCH_RECHECK <= 15
    monkeypatch.setattr(s.task_append, "WATCH_RECHECK", 0.5)
    monkeypatch.setattr(s.db.append_hub, "notify", lambda tid=None: None)

    async def work():
        async with site(s, monkeypatch) as net:
            watch = wapp.Watch(net.post)
            box = net.inbox(tid, task, watch)
            await until(lambda: watch.ok and net.watches() >= 2)
            await asyncio.sleep(0.2)
            aid = await add(c, a, tid, "quiet")
            await until(lambda: aid in box.known, 3)
            assert await seal_all(box) == [aid]

    run(work())


def test_server_restart(rt, monkeypatch):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)
    monkeypatch.setattr(wapp, "WATCH_RETRY", 1)

    async def work():
        async with site(s, monkeypatch) as net:
            watch = wapp.Watch(net.post)
            box = net.inbox(tid, task, watch)
            await until(lambda: watch.ok and s.db.append_hub.waiters)
            started = time.monotonic()
            await net.stop()                    # a held request must not hold up the stop
            assert time.monotonic() - started < 1
            aid = await add(c, a, tid, "while it was down")
            old = s.db
            monkeypatch.setattr(s, "db", s.DB(old.path))    # nothing remembered in memory
            old.conn.close()
            await until(lambda: not watch.ok)
            await net.start()
            await until(lambda: aid in box.known, 8)
            await until(lambda: watch.ok, 8)
            second = await add(c, a, tid, "after it")
            await until(lambda: second in box.known, 3)
            assert await seal_all(box) == [aid, second]

    run(work())


def test_worker_loses_the_network_and_comes_back(rt, monkeypatch):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)
    monkeypatch.setattr(wapp, "WATCH_RETRY", 1)
    monkeypatch.setenv("AGENT_RUNTIME_DELIVERY_RETRY_SECONDS", "0")     # each poll gives up at once

    async def work():
        async with site(s, monkeypatch) as net:
            watch = wapp.Watch(net.post)
            box = net.inbox(tid, task, watch)
            await until(lambda: watch.ok and s.db.append_hub.waiters)
            net.down = True
            await net.http.reports.aclose()     # also what was being held
            net.http.reports = network.client(network.REPORT_LIMIT, net.http.headers)
            aid = await add(c, a, tid, "meanwhile")
            await until(lambda: not watch.ok)
            await asyncio.sleep(2.5)
            assert not box.receiver.done() and not box.known
            net.down = False
            await until(lambda: aid in box.known, 4)
            await until(lambda: watch.ok, 8)
            assert await seal_all(box) == [aid]

    run(work())


def test_old_worker_with_this_server_and_this_worker_with_an_old_server(rt, monkeypatch):
    s, c, now = rt
    _, a = new_key(c)

    async def work():
        async with site(s, monkeypatch) as net:
            for old in ("worker", "server"):
                net.old = old == "server"
                net.calls.clear()
                tid = (await asyncio.to_thread(submit, c, a))["id"]
                task = await asyncio.to_thread(claim, c, tid)
                watch = wapp.Watch(net.post) if net.old else None
                box = net.inbox(tid, task, watch)
                await asyncio.sleep(4.5)
                assert net.polls() == 3 + net.old           # every 2 s as always, and at once when refused
                assert net.watches() == int(net.old)        # and no hammering of what is not there
                aid = await add(c, a, tid, old)
                await until(lambda: aid in box.known, 3)
                assert await seal_all(box) == [aid]

    run(work())


def test_idle_orders_cost_one_request_and_no_write_transaction(rt, monkeypatch):
    s, c, now = rt
    _, a = new_key(c)
    s.db.run("UPDATE workers SET max_concurrency=40")
    tids = [submit(c, a)["id"] for _ in range(30)]
    tasks = {}
    with s.db.conn.transaction():
        for tid in tids:
            leased = now()
            s.db.run("""UPDATE tasks SET status='running',worker_id='one:w',attempt=1,leased_at=?,lease_expires_at=?
                        WHERE id=?""", leased, now(3600), tid)
            s.db.run("""INSERT OR REPLACE INTO task_append_state(task_id,enabled,lease_worker,lease_attempt,
                        lease_leased_at) VALUES(?,1,'one:w',1,?)""", tid, leased)
            tasks[tid] = dict(attempt=1, leased_at=leased)

    async def work():
        async with site(s, monkeypatch) as net:
            watch = wapp.Watch(net.post)
            boxes = {tid: net.inbox(tid, task, watch) for tid, task in tasks.items()}
            await until(lambda: watch.ok and len(watch.inboxes) == 30, 15)
            await asyncio.sleep(2.5)
            net.calls.clear()
            writes = []
            real = s.db.conn.transaction
            monkeypatch.setattr(s.db.conn, "transaction", lambda: writes.append(1) or real())
            await asyncio.sleep(5)
            assert len(net.calls) <= 1 and not writes
            for tid in tids[:3]:        # an older worker's idle poll
                r = await net.post(f"/w/tasks/{tid}/append", dict(worker_id="one:w", action="poll", **tasks[tid]))
                assert r.json() == {"open": True, "items": []}
            assert not writes
            aid = await add(c, a, tids[7], "only here")
            net.calls.clear()
            await until(lambda: aid in boxes[tids[7]].known, 3)
            assert net.polls() <= 1
            for box in boxes.values():
                box.end.set()
                box.wake.set()
            await asyncio.gather(*(b.receiver for b in boxes.values()))

    run(work(), 60)


def test_watch_only_names_the_callers_own_current_leases(rt):
    s, c, now = rt
    _, a = new_key(c)
    tid = submit(c, a)["id"]
    task = claim(c, tid)

    def ask(host="one", headers=WORKER, **change):
        lease = dict(id=tid, attempt=task["attempt"], leased_at=task["leased_at"]) | change
        return c.post(wapp.WATCH_PATH, headers=headers, json=dict(worker_id=host + ":w", tasks=[lease], wait=0))

    append(c, a, tid, "hello")
    assert ask().json() == {"tasks": []}                    # not opened yet: a poll would be refused
    open_channel(c, tid, task)
    assert ask().json() == {"tasks": [tid]}
    assert ask("two").json() == ask(attempt=9).json() == ask(leased_at="x").json() == {"tasks": []}
    assert ask(headers={}).status_code == 401
    assert status(c, a, tid)["additions"][0]["state"] == "pending"      # asking takes nothing
    items = wact(c, tid, task, action="poll").json()["items"]
    assert [i["prompt"] for i in items] == ["hello"] and ask().json() == {"tasks": []}
    assert wact(c, tid, task, action="poll").json()["items"] == items   # still answered again
    s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", now(-9999), tid)
    append(c, a, tid, "late")
    assert ask().json() == {"tasks": []}
