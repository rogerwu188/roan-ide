"""Only local fake CLIs and disposable FIFOs. No real executor or credentials."""
import asyncio
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from adapters.base import CliAdapter
from worker import main, probe, probe_process, read_probe, startup


def station():
    w = main.Worker.__new__(main.Worker)
    w.adapters = ["codex"]
    w.live_adapters = {}
    w.worker_id = None
    return w


def launch(age, *, output=False, name="codex"):
    return SimpleNamespace(name=name, proc=SimpleNamespace(returncode=None), output_seen=output,
                           started_monotonic=time.monotonic() - age)


def test_local_timeout_streak_and_silence(monkeypatch):
    w = station()
    w.live_adapters = {"other": launch(500, name="claude_code"), "early": launch(179), "active": launch(500, output=True)}
    timeout = {"health": "timeout"}
    startup.observe(w, "codex", timeout, False)
    assert not w.startup_blocked
    startup.observe(w, "codex", timeout, True)
    startup.observe(w, "codex", timeout, False)
    assert not w.startup_blocked
    startup.observe(w, "codex", timeout, False)
    assert w.startup_blocked == {"codex"}
    startup.observe(w, "codex", {"health": "error"}, False)
    assert w.startup_blocked == {"codex"}
    startup.observe(w, "codex", {"health": "ok"}, False)
    assert not w.startup_blocked
    w.live_adapters["silent"] = launch(180)
    monkeypatch.setattr(startup, "pressure", lambda _: False)
    check = AsyncMock(return_value=timeout)
    monkeypatch.setattr(probe, "probe", check)
    async def polling():
        w.lease_poll = asyncio.get_running_loop().create_future()
        result = await w.probe_once()
        assert w.lease_poll.cancelled()
        return result["codex"]

    result = asyncio.run(polling())
    assert result["startup_silent_s"] >= 180 and check.await_count == 1
    assert w.startup_blocked == {"codex"}
    check.return_value = {"health": "ok"}
    asyncio.run(w.probe_once())
    assert not w.startup_blocked and w.live_adapters["silent"].proc.returncode is None


def test_busy_and_memory_pressure(monkeypatch):
    w = station()
    monkeypatch.setattr(os, "getloadavg", lambda: (2, 0, 0))
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    assert startup.pressure(w)
    monkeypatch.setattr(os, "getloadavg", lambda: (0, 0, 0))
    monkeypatch.setattr(startup.mempressure, "read_level", lambda: {"level": "tight"})
    assert startup.pressure(w)
    w.live_adapters["old"] = launch(600)
    for _ in range(3):
        r = startup.observe(w, "codex", {"health": "timeout"}, startup.pressure(w))
        assert r["resource_pressure"] and not w.startup_blocked


def test_partial_output_is_immediate():
    async def run():
        a = CliAdapter(None)
        stream = asyncio.StreamReader()
        lines = a._lines(stream)
        first = asyncio.create_task(anext(lines))
        stream.feed_data(b"x")
        await asyncio.sleep(0)
        assert a.output_seen and not first.done()
        stream.feed_data(b"y\nab\n")
        stream.feed_eof()
        assert await first == b"xy\n" and await anext(lines) == b"ab\n"
    asyncio.run(run())


@pytest.mark.parametrize("partial", [False, True])
def test_blocking_cli_deadline_and_recovery(tmp_path, monkeypatch, partial):
    exe = tmp_path / "fake-codex"
    exe.write_text(f"#!{sys.executable}\n" + """
import os, sys, time
sys.stdin.read()
if os.getenv("SLOW"):
    if os.getenv("PARTIAL"):
        os.write(2, b"x")
    time.sleep(60)
else:
    print('{"type":"turn.completed"}')
""")
    exe.chmod(0o700)
    monkeypatch.setenv("AGENT_RUNTIME_CODEX_BIN", str(exe))
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("SLOW", "1")
    if partial:
        monkeypatch.setenv("PARTIAL", "1")
    monkeypatch.setattr(probe, "PROBE_TIMEOUT", 3)
    start = time.monotonic()
    r = asyncio.run(probe.probe("codex"))
    assert time.monotonic() - start < 6
    assert r["health"] == ("error" if partial else "timeout")
    assert "codex" not in probe_process._groups
    monkeypatch.delenv("SLOW")
    assert asyncio.run(probe.probe("codex"))["health"] == "ok"


@pytest.mark.parametrize("source", ["work", "symlink", "config", "config_link"])
def test_blocking_open_one_reader_and_recovery(tmp_path, monkeypatch, source):
    home = tmp_path / "home"
    codex = home / ".codex"
    codex.mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    volume = tmp_path / "Volumes" / "ExtData"
    volume.mkdir(parents=True)
    if source == "work":
        work = volume
    elif source == "symlink":
        (home / ".cache").symlink_to(volume, target_is_directory=True)
    else:
        path = volume
        if source == "config_link":
            path = home / "market"
            path.symlink_to(volume, target_is_directory=True)
        (codex / "config.toml").write_text(f'[marketplaces.demo]\nsource_path = "{path}"\n')
    fifo = volume / "marketplace.json"
    os.mkfifo(fifo)
    assert fifo.stat().st_size == 0
    monkeypatch.setenv("HOME", str(home))
    for key in ("CODEX_HOME", "XDG_CACHE_HOME", "UV_CACHE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(read_probe, "READ_TIMEOUT", 1)
    monkeypatch.setattr(read_probe, "_silent", 0)
    before = set(tmp_path.rglob("*"))

    async def run():
        one = asyncio.create_task(read_probe.check(work))
        await asyncio.sleep(0.1)
        assert await read_probe.check(work) is None     # one reader at a time
        assert await one is None                        # once late: the machine may only be busy
        assert await read_probe.check(work) == "ExtData"
        assert "disk" not in probe_process._groups

    asyncio.run(run())
    assert fifo.is_fifo() and set(tmp_path.rglob("*")) == before
    fifo.unlink()
    fifo.write_bytes(b"{}")
    assert asyncio.run(read_probe.check(work)) == "" and read_probe._silent == 0
    assert fifo.read_bytes() == b"{}"


def test_unreaped_probe_never_accumulates(monkeypatch):
    pending = SimpleNamespace(pid=123, returncode=None)
    monkeypatch.setitem(probe_process._groups, "codex", pending)
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    for _ in range(4):
        assert asyncio.run(probe.probe("codex")) is None
    pending.returncode = -9
    monkeypatch.setattr(probe_process, "_alive", lambda group: True)
    assert asyncio.run(probe.probe("codex")) is None
    spawn.assert_not_called()


def test_active_generation_probes_even_with_peer_orders(monkeypatch, tmp_path):
    w = station()
    w.work_root = tmp_path
    w.control = SimpleNamespace(active=True, yielding=False, peer_ids={"old"})
    w.probe_once = AsyncMock()
    monkeypatch.setattr(read_probe, "check", AsyncMock(return_value="ExtData"))

    async def run():
        task = asyncio.create_task(w.probe_loop())
        try:
            await asyncio.sleep(0.05)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())
    assert w.read_volume == "ExtData"
    w.probe_once.assert_awaited_once_with(["codex"])
    w.control.active = False
    asyncio.run(run())
    assert read_probe.check.await_count == w.probe_once.await_count == 1


def test_wait_after_output_reports_idle_without_counting_a_silent_launch(monkeypatch):
    w = station()
    w.running = {"other": object()}
    monkeypatch.setattr(probe_process, "run", AsyncMock(
        side_effect=lambda *args: {"health": "timeout", "output_seen": True}))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(startup, "pressure", lambda _: False)

    async def check():
        result = (await w.probe_once())["codex"]
        assert result["health_reason"] == probe.WAIT_TIMEOUT
        assert not w.startup_blocked and not w.startup_timeouts["codex"]
        return result["probe_idle"]

    assert not asyncio.run(check())
    assert probe_process.run.await_count == 1
    w.running.clear()
    assert asyncio.run(check())
    monkeypatch.setattr(startup, "pressure", lambda _: True)
    assert not asyncio.run(check())


def test_recheck_wakes_only_the_idle_executor(monkeypatch, tmp_path):
    w = station()
    w.work_root = tmp_path
    w.running = {"other": object()}
    monkeypatch.setattr(main, "PROBE_SECONDS", 90)
    monkeypatch.setattr(read_probe, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(startup, "pressure", lambda _: False)

    async def run():
        checked = asyncio.Event()
        w.probe_once = AsyncMock(side_effect=lambda names: checked.set())
        loop = asyncio.create_task(w.probe_loop())
        try:
            await asyncio.wait_for(checked.wait(), 2)
            checked.clear()
            wake = w.probe_wakes["codex"]
            w.note_recheck({"upgrade_recheck": ["claude_code"]})
            assert not wake.is_set()
            w.note_recheck({"upgrade_recheck": ["codex"]})
            while wake.is_set():
                await asyncio.sleep(0)
            assert not checked.is_set()
            w.running.clear()
            w.note_recheck({"upgrade_recheck": ["codex"]})
            await asyncio.wait_for(checked.wait(), 2)
            assert w.probe_once.await_count == 2
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 5))
