"""2026-12-24 follow-up, clue 1: a blocking call on the event loop (sync disk read, big JSON, subprocess) freezes
heartbeats and renewals together without any log line. The loop watchdog writes the main thread's stack after
5 s (at most once a minute), logs how long the stall was when the loop ticks again, and the heartbeat reports the
worst stall of the last hour as loop_stall_max_s."""
import asyncio
import time
from types import SimpleNamespace

from worker import loop_watchdog


def _watchdog(logs, **kw):
    return loop_watchdog.LoopWatchdog(logs.append, **kw)


def test_stall_writes_the_main_thread_stack_and_recovery_duration():
    logs = []

    async def run():
        wd = _watchdog(logs, stall_seconds=0.15, check_seconds=0.03, stack_every=10.0, hour=60.0,
                       tick_seconds=0.02).start()
        try:
            await asyncio.sleep(0.05)
            block_the_loop()          # the sync call that must show up in the stack
            await asyncio.sleep(0.15)
            return wd.max_stall()
        finally:
            wd.stop()

    def block_the_loop():
        time.sleep(0.4)

    longest = asyncio.run(run())
    stalled = [m for m in logs if "event loop stalled" in m]
    resumed = [m for m in logs if "event loop resumed after" in m]
    assert stalled, logs
    assert "block_the_loop" in stalled[0] and "test_stall_writes_the_main_thread_stack_and_recovery_duration" in stalled[0]
    assert resumed, logs
    seconds = float(resumed[0].split("after ")[1].rstrip("s"))
    assert 0.3 <= seconds < 1.5
    assert 0.3 <= longest < 1.5


def test_the_stack_is_written_at_most_once_per_minute():
    logs = []

    async def run():
        wd = _watchdog(logs, stall_seconds=0.1, check_seconds=0.02, stack_every=5.0, hour=60.0,
                       tick_seconds=0.02).start()
        try:
            await asyncio.sleep(0.05)
            time.sleep(0.3)
            await asyncio.sleep(0.1)
            time.sleep(0.3)
            await asyncio.sleep(0.1)
            time.sleep(0.3)
            await asyncio.sleep(0.15)
        finally:
            wd.stop()

    asyncio.run(run())
    assert len([m for m in logs if "event loop stalled" in m]) == 1
    assert len([m for m in logs if "event loop resumed after" in m]) == 3


def test_max_stall_covers_only_the_last_hour():
    logs = []

    async def run():
        wd = _watchdog(logs, stall_seconds=0.1, check_seconds=0.02, stack_every=10.0, hour=0.3,
                       tick_seconds=0.02).start()
        try:
            await asyncio.sleep(0.05)
            time.sleep(0.25)
            await asyncio.sleep(0.15)
            first = wd.max_stall()
            await asyncio.sleep(0.4)      # the loop keeps ticking: the old stall ages out of the window
            second = wd.max_stall()
            return first, second
        finally:
            wd.stop()

    first, second = asyncio.run(run())
    assert first >= 0.2
    assert second == 0.0


def test_heartbeat_carries_the_loop_stall_max_s():
    from worker import main
    w = main.Worker.__new__(main.Worker)
    w.worker_id = "w"
    w.http = SimpleNamespace(rebuilds=0)
    w.read_volume = None
    w.cleanup_report = None
    w.storage_report = None
    w.space_report = None
    w.retrying = {}
    w.running = {}
    w.max_concurrency = 1
    w.beat = SimpleNamespace(max_stall=lambda: 12.345, success=lambda response: None)
    sent = []

    async def post(path, body, **kw):
        sent.append((path, body))
        return SimpleNamespace(status_code=200, content=b"", json=lambda: {})

    w.post = post

    async def machine_report():
        return {"machine": {"disk_free_mb": 100000, "disk_total_mb": 200000}}

    w.machine_report = machine_report
    w.check_disk = lambda *a: None
    w.guard_report = lambda: {}
    w.lease_state_report = lambda: {}
    w.runtime_report = lambda: {}
    w.onboard_report = lambda: {}

    async def run():
        await main.Worker._heartbeat(w, {"worker_id": "w"})

    asyncio.run(run())
    assert sent and sent[-1][1].get("loop_stall_max_s") == 12.35


def test_one_tick_records_the_gap_and_holds_new_leases(monkeypatch):
    from worker import beat_manager
    logs, holds = [], []

    async def run():
        worker = SimpleNamespace(worker_id=None, control=None, admission_changed=asyncio.Event(),
                                 stop_polling=lambda: holds.append(True))
        monkeypatch.setattr(beat_manager, "TICK", 0.02)
        manager = beat_manager.Beat(worker, logs.append)
        manager.start()
        try:
            timer = manager._handle
            manager.last_tick -= beat_manager.PAUSE + 1
            await asyncio.sleep(0.08)
            assert manager._handle is not timer
            assert manager.paused and worker.admission_changed.is_set()
            assert len(holds) == 1 and manager.max_stall() >= beat_manager.PAUSE
            assert len([m for m in logs if "resumed after" in m]) == 1
        finally:
            manager.stop()
        assert manager._handle is None

    asyncio.run(run())
