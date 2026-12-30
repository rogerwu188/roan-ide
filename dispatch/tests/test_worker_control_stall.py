"""2026-12-24 audit, category 4/7: a stalled work volume or a saturated default thread pool must not stop
heartbeats. The readings a heartbeat needs run in the control pool with a timeout; space_check and the memory
edge loop never call disk_usage on the event loop."""
import asyncio
import threading
import time

import pytest

from common import machine
from worker import threads, main


@pytest.fixture
def worker_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_MAX_CONCURRENCY", "2")
    monkeypatch.setattr(main, "available", lambda _: [])
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    monkeypatch.setattr(main.upgrade, "git_state", lambda: None)
    return tmp_path


def test_heartbeat_reading_survives_a_saturated_default_pool(worker_env, monkeypatch):
    monkeypatch.setattr(machine, "read_identity", lambda: {"os": "linux", "name": "n", "model": None})
    monkeypatch.setattr(machine, "cpu_ticks", lambda: None)
    monkeypatch.setattr(machine, "read_resources", lambda path: {
        "mem_avail_mb": 11, "mem_total_mb": 22, "disk_free_mb": 33, "disk_total_mb": 44})
    w = main.Worker()

    async def run():
        loop = asyncio.get_running_loop()
        gate = threading.Event()
        blockers = [loop.run_in_executor(None, gate.wait, 10) for _ in range(48)]
        await asyncio.sleep(0.05)   # let the default executor's threads all block
        started = time.monotonic()
        report = await asyncio.wait_for(w.machine_report(), 1.5)
        assert time.monotonic() - started < 1.0
        assert report["machine"]["mem_avail_mb"] == 11
        gate.set()
        await asyncio.gather(*blockers)

    asyncio.run(run())


def test_heartbeat_reading_times_out_instead_of_waiting_for_a_stalled_disk(worker_env, monkeypatch):
    monkeypatch.setattr(threads, "READING_S", 0.2)
    release = threading.Event()
    calls = []

    def stuck(path):
        calls.append(path)
        release.wait(10)
        return {"mem_avail_mb": 5, "mem_total_mb": 9, "disk_free_mb": 7, "disk_total_mb": 8}

    monkeypatch.setattr(machine, "read_identity", lambda: {"os": "linux", "name": "n", "model": None})
    monkeypatch.setattr(machine, "cpu_ticks", lambda: None)
    monkeypatch.setattr(machine, "read_resources", stuck)
    w = main.Worker()
    try:
        started = time.monotonic()
        report = asyncio.run(w.machine_report())
        assert time.monotonic() - started < 2
        assert "machine" in report and report["machine"].get("disk_free_mb") is None
        # the second beat does not queue forever behind the stuck call either
        started = time.monotonic()
        asyncio.run(w.machine_report())
        assert time.monotonic() - started < 2
        assert calls
    finally:
        release.set()


def test_space_check_never_calls_disk_usage_on_the_event_loop(worker_env, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("disk_usage on the event loop")
    monkeypatch.setattr(main.shutil, "disk_usage", boom)
    w = main.Worker()
    w._disk_sample = None
    w.space_check()                       # no reading yet: nothing to do, no blocking call
    assert not w.cleanup_requested.is_set()
    w._disk_sample = (10, 1000)           # 10 MB free of 1000 MB: below the target
    w.space_check()
    assert w.cleanup_requested.is_set() and w.space_due


def test_memory_edge_loop_reads_memory_only(worker_env, monkeypatch):
    monkeypatch.setattr(machine, "read_memory", lambda: {"mem_avail_mb": 512, "mem_total_mb": 4096})

    def boom(*a, **k):
        raise AssertionError("read_resources / disk_usage on the event loop")
    monkeypatch.setattr(machine, "read_resources", boom)
    monkeypatch.setattr(main.shutil, "disk_usage", boom)
    w = main.Worker()

    async def run():
        task = asyncio.create_task(w.memory_edge_loop())
        await asyncio.sleep(0.6)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert w.admission_changed.is_set()
