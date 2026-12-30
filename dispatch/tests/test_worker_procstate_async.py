"""2026-12-24 audit, category 2/7: recording and forgetting a task's agent used to run ps and fsync the state
file on the event loop. They now run in a thread, so a busy disk cannot stall heartbeats or renewals."""
import asyncio
import time

import pytest

from worker import main, procstate


@pytest.fixture
def worker_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("AGENT_RUNTIME_MAX_CONCURRENCY", "2")
    monkeypatch.setattr(main, "available", lambda _: [])
    monkeypatch.setattr(main, "resolve_programs", lambda: {})
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: None)
    monkeypatch.setattr(main.upgrade, "git_state", lambda: None)
    return tmp_path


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


def test_record_and_forget_do_not_block_the_event_loop(worker_env, monkeypatch):
    # On the current worker the caller moves record/forget to threads. Exercise that caller.
    import threading
    from test_worker_run_task_offloop import make_order, TID
    state = procstate.ProcState(worker_env / "agents.json")
    w, _, _, done = make_order(worker_env, monkeypatch, state)
    loop_thread = threading.get_ident()
    calls = []

    def slow(name):
        calls.append((name, threading.get_ident()))
        time.sleep(0.3)

    def remove(tid):
        assert tid in state.load()
        slow("remove")
        procstate.ProcState.remove(state, tid)

    monkeypatch.setattr(procstate, "proc_start", lambda pid: slow("start"))
    monkeypatch.setattr(state, "remove", remove)

    async def run():
        elapsed, ticks = await _ticks_while(w.run_task(dict(id=TID, prompt="test", adapter="codex")))
        assert elapsed >= 0.5 and ticks >= 10
        assert [name for name, _ in calls] == ["start", "remove"]
        assert all(thread != loop_thread for _, thread in calls)
        assert done and state.load() == {}

    asyncio.run(run())


def test_reap_leftovers_reads_state_and_ps_off_the_event_loop(worker_env, monkeypatch):
    import subprocess
    import sys
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        monkeypatch.setattr(procstate, "proc_start", lambda pid: (time.sleep(0.2), "start")[1])
        state = procstate.ProcState(worker_env / "agents.json")
        state.add("t_old", proc.pid, str(worker_env / "t_old"))
        logs = []

        async def run():
            elapsed, ticks = await _ticks_while(
                procstate.reap_leftovers(state, worker_env, logs.append, grace=0.5))
            assert ticks >= 5
            assert proc.wait(timeout=5) is not None

        asyncio.run(run())
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_concurrent_add_and_remove_keep_every_row(tmp_path, monkeypatch):
    """record/forget run in threads now: add and remove must not share a temp file or write from the same
    stale snapshot (a row lost there is an agent that is not reaped after a kill -9)."""
    import os
    import threading
    state = procstate.ProcState(tmp_path / "agents.json")
    monkeypatch.setattr(procstate, "proc_start", lambda pid: None)
    real_fsync = os.fsync

    def slow_fsync(fd):          # widen the window between writing the temp file and renaming it
        time.sleep(0.03)
        return real_fsync(fd)

    monkeypatch.setattr(procstate.os, "fsync", slow_fsync)
    n = 8
    errors = []

    def run(method, names):
        start = threading.Barrier(len(names))

        def one(name):
            start.wait()
            try:
                getattr(state, method)(name, 1000, str(tmp_path / name)) if method == "add" else state.remove(name)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=one, args=(name,)) for name in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    names = [f"t_{i}" for i in range(n)]
    run("add", names)
    assert errors == []
    assert sorted(state.load()) == names
    run("remove", names)
    assert errors == [] and state.load() == {}


def test_claim_keeps_its_flock_and_add_remove_still_work(tmp_path, monkeypatch):
    """claim() stores the flock file in _lock; the write lock must be a different attribute, or the first
    add() closes the worker's claim file (releasing the flock) and the next one fails."""
    monkeypatch.setattr(procstate, "proc_start", lambda pid: None)
    state = procstate.ProcState(tmp_path / "agents.json")
    state.claim()
    try:
        state.add("t_a", 1000, str(tmp_path / "t_a"))
        state.add("t_b", 1001, str(tmp_path / "t_b"))
        state.remove("t_a")
        assert sorted(state.load()) == ["t_b"]
        assert not state._lock.closed
    finally:
        state._lock.close()
