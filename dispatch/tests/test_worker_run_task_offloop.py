"""2026-12-24 audit, category 7: run_task's preparation did a handful of synchronous directory calls
(mkdir / exists / is_dir / unlink / lstat) on the work disk on the event loop. The work disk can be an
external volume that stalls; a syscall stuck there freezes heartbeats and renewals. They run in threads now."""
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from worker import main

TID = f"t_{1:016x}"


def make_order(tmp_path, monkeypatch, procs=None):
    work = tmp_path / "work"
    work.mkdir()
    seen, done = [], []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()
            self.proc = SimpleNamespace(pid=12345, returncode=0) if procs else None

        async def submit(self, prompt, cwd, **kwargs):
            seen.append(Path(cwd))

        async def result(self):
            return {"ok": True}

    async def post(path, body):
        if path.endswith("/complete"):
            done.append(body)
        return SimpleNamespace(status_code=200)

    monkeypatch.setitem(main.ADAPTERS, "codex", Agent)
    monkeypatch.setattr(main, "own_secrets", set)
    monkeypatch.setattr(main.runtime, "task_env", dict)
    monkeypatch.setattr(main.deps, "ensure", lambda *args: None)
    worker = main.Worker.__new__(main.Worker)
    worker.__dict__.update(work_root=work, worker_id="lab", live_adapters={}, stopping=False,
                           busy_dirs=set(), retrying={}, adapters=["codex"], procs=procs or Mock(), post=post,
                           tracker=None, task_residue=lambda *args: None)
    return worker, work, seen, done


def test_run_task_preparation_does_not_block_the_event_loop(tmp_path, monkeypatch):
    worker, work, seen, done = make_order(tmp_path, monkeypatch)
    real_mkdir = Path.mkdir
    calls = []

    def slow_mkdir(self, *a, **k):
        if str(self).startswith(str(work)):
            calls.append(str(self))
            time.sleep(0.3)          # a stalled volume: the syscall does not return quickly
        return real_mkdir(self, *a, **k)

    monkeypatch.setattr(Path, "mkdir", slow_mkdir)

    async def run():
        ticks, stop = [], False

        async def ticker():
            while not stop:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.02)

        t = asyncio.create_task(ticker())
        await asyncio.sleep(0.05)          # let the ticker take its first ticks before the task starts
        await worker.run_task(dict(id=TID, prompt="test", adapter="codex"))
        stop = True
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        return ticks

    ticks = asyncio.run(run())
    assert calls, "the task directory was never made"
    assert seen and done, "the task did not run to its end"
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert gaps and max(gaps) < 0.2, f"event loop frozen for {max(gaps):.2f}s by a directory call"
