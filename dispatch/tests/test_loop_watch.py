"""The server says which code held its event loop, by place only."""
import asyncio
import re
import threading
import time

from server import loop_watch


def holds(seconds, secret="sk-not-in-the-log"):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        pass


def test_a_standstill_is_named_once(monkeypatch):
    monkeypatch.setattr(loop_watch, "ROOT", __file__.rsplit("/tests/", 1)[0] + "/")
    lines = []

    async def main():
        watch = loop_watch.LoopWatch(lines.append, stall=0.2, tick=0.02, quiet=0.8).start()
        await asyncio.sleep(0.1)
        assert not lines
        holds(0.5)
        await asyncio.sleep(0.05)
        holds(0.3)                          # so soon after the first line: counted, not written
        await asyncio.sleep(0.9)
        holds(0.3)
        await asyncio.sleep(0.05)
        watch.stop()
        await asyncio.sleep(0.05)
        holds(0.3)                          # stopped: says nothing
        await asyncio.sleep(0.05)
    asyncio.run(main())
    assert len(lines) == 2 and "sk-" not in "".join(lines)
    seconds, place = re.fullmatch(r"LOOP_STALL seconds=([\d.]+) at=(.*)", lines[0]).groups()
    assert 0.45 <= float(seconds) < 2
    assert re.match(r"tests/test_loop_watch\.py:\d+:holds < tests/test_loop_watch\.py:\d+:main", place)
    assert " left_out=1 " in lines[1]


def test_a_calm_loop_says_nothing_and_leaves_no_thread():
    lines = []

    async def main():
        watch = loop_watch.LoopWatch(lines.append, stall=0.3, tick=0.02).start()
        for _ in range(20):
            await asyncio.sleep(0.02)
        watch.stop()
        await asyncio.sleep(0.1)
    asyncio.run(main())
    assert not lines and not [t for t in threading.enumerate() if t.name == "loop-watch"]
