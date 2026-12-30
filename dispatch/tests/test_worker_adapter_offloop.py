"""2026-12-24 audit, category 7: the adapters' per-task files (claude_code's .claude-settings.json write, codex's
last-file read/unlink) were read and written on the work disk on the event loop. On a stalled volume that freezes
heartbeats; command() and final_result() now run in worker threads."""
import asyncio
import time
from types import SimpleNamespace

from adapters.base import CliAdapter


class SlowAdapter(CliAdapter):
    name = "slow"

    def command(self, workdir, resume):
        time.sleep(0.3)
        return ["true"]

    def final_result(self):
        time.sleep(0.3)
        return {"ok": True, "exit_code": 0}


def test_submit_and_result_run_the_adapters_file_work_off_the_event_loop(monkeypatch):
    async def spawn(*args, **kwargs):
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_eof()
        stderr.feed_eof()

        async def drain():
            return None

        async def wait():
            proc.returncode = 0
            return 0

        proc = SimpleNamespace(stdout=stdout, stderr=stderr, returncode=None, pid=4194303,
                               stdin=SimpleNamespace(write=lambda _: None, drain=drain, close=lambda: None),
                               wait=wait)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(CliAdapter, "_signal_group", lambda self, sig: False)

    async def run():
        gaps = []
        stop = False

        async def ticker():
            last = time.monotonic()
            while not stop:
                await asyncio.sleep(0.02)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        async def emit(kind, payload):
            return None

        t = asyncio.create_task(ticker())
        adapter = SlowAdapter(emit)
        await adapter.submit("hi", "/tmp")
        await adapter.result()
        stop = True
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        return gaps

    gaps = asyncio.run(run())
    assert gaps and max(gaps) < 0.2, f"event loop frozen for {max(gaps):.2f}s by adapter file work"
