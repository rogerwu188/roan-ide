"""2026-12-24 audit, category 7: filesystem calls in cleanup paths (disk_usage, session directory scans,
rmtree of outputs) must not run on the event loop: a stalled external volume would freeze heartbeats."""
import asyncio
import time
from collections import namedtuple
from types import SimpleNamespace

import httpx
import pytest

from worker import cleanup, main


@pytest.fixture
def worker_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("AGENT_RUNTIME_MAX_CONCURRENCY", "2")
    monkeypatch.setattr(main, "available", lambda _: [])
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    monkeypatch.setattr(main.upgrade, "git_state", lambda: None)
    (tmp_path / "work").mkdir()
    return tmp_path / "work"


async def _ticks_while(coro):
    ticks = []
    stop = False

    async def ticker():
        while not stop:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)

    task = asyncio.create_task(ticker())
    started = time.monotonic()
    await coro
    elapsed = time.monotonic() - started
    stop = True
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return elapsed, len(ticks)


def test_round_room_reads_the_disk_off_the_event_loop(worker_env, monkeypatch):
    monkeypatch.setattr(cleanup, "disk_room", lambda root: (time.sleep(0.3), (1 << 30, 2 << 30))[1])
    w = main.Worker()

    async def run():
        elapsed, ticks = await _ticks_while(w.round_room())
        assert elapsed >= 0.25 and ticks >= 5

    asyncio.run(run())


def test_guard_cleanup_disk_usage_off_the_event_loop(worker_env, monkeypatch):
    usage = namedtuple("usage", "total used free")(2 << 30, 1 << 30, 1 << 30)

    def slow_usage(path):
        time.sleep(0.25)
        return usage

    monkeypatch.setattr(main.shutil, "disk_usage", slow_usage)
    w = main.Worker()

    async def residue(_running):
        return {}

    async def nothing():
        return None

    monkeypatch.setattr(w, "guard_residue", residue)
    monkeypatch.setattr(w, "cleanup_once", nothing)

    async def run():
        elapsed, ticks = await _ticks_while(w.guard_cleanup(["LOW_DISK"]))
        assert elapsed >= 0.4 and ticks >= 8     # both readings happened off the loop

    asyncio.run(run())


def test_cleanup_sessions_scans_off_the_event_loop(worker_env, monkeypatch):
    for i in range(5):
        (worker_env / f"s_{i:016x}").mkdir()
    real_stat = type(worker_env).stat

    def slow_stat(self, *a, **k):
        if self.name.startswith("s_"):
            time.sleep(0.1)
        return real_stat(self, *a, **k)

    monkeypatch.setattr(type(worker_env), "stat", slow_stat)
    w = main.Worker()
    w.worker_id = "w"

    async def post(path, body):
        return httpx.Response(200, json={"expired": [], "active": []},
                              request=httpx.Request("POST", "http://127.0.0.1/w/sessions/expire"))

    async def no_remove(*a, **k):
        return False

    monkeypatch.setattr(w, "post", post)
    monkeypatch.setattr(w, "remove_idle", no_remove)

    async def run():
        elapsed, ticks = await _ticks_while(w.cleanup_sessions())
        assert elapsed >= 0.4 and ticks >= 8

    asyncio.run(run())


def test_space_check_uses_the_cached_disk_sample(worker_env, monkeypatch):
    w = main.Worker()
    w._disk_sample = (50, 1000)   # 50 MiB free of 1000 MiB: below the 20 GiB target
    w.last_cleanup_at, w.last_quick_at = float("-inf"), float("-inf")
    calls = []

    def forbidden(*a, **k):
        calls.append(a)
        raise AssertionError("disk read on the event loop")

    monkeypatch.setattr(main.shutil, "disk_usage", forbidden)
    monkeypatch.setattr(main, "disk_free_mb", forbidden)
    w.space_check(ended=True)
    assert calls == [] and w.cleanup_requested.is_set()
