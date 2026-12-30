f"""2026-12-24 follow-up, clue 1: cleanup rounds blocked the event loop for minutes ({2:d}#/{3:d}# unreachable 4-5 min while
cleanup ran): per-candidate directory checks (is_dir, session_slim.retained, evict.withheld_files) ran synchronously
on the loop. On a slow disk with thousands of candidate directories that is minutes of blocking syscalls. They now
run in worker threads; this test gives every such call 0.25 s and requires the loop to keep ticking."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from worker import cleanup, deep_cleanup, evict, homecache, main, session_slim


def _dirs(root, n=3):
    out = []
    for i in range(n):
        d = root / f"t_{i:016x}"
        (d / "outputs").mkdir(parents=True)
        out.append(d)
    return out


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


async def _max_gap_while(coro):
    ticks, stop = [], False

    async def ticker():
        while not stop:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)

    t = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    await coro
    end = time.monotonic()
    await asyncio.sleep(0.05)
    stop = True
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    if ticks:
        gaps.append(end - ticks[-1])      # a block that lasts until the coroutine returns
    return max(gaps) if gaps else 0.0


def _worker(work, post):
    w = main.Worker.__new__(main.Worker)
    w.__dict__.update(work_root=work, worker_id="w", busy_dirs=set(), cleaning={}, cleanup_policy=None,
                      cleanup_running=None, post=post)
    return w


def test_cleanup_tasks_keeps_candidate_walks_off_the_event_loop(worker_env, monkeypatch):
    _dirs(worker_env)
    slow = lambda *a, **k: (time.sleep(0.25), [])[1]
    monkeypatch.setattr(evict, "withheld_files", slow)
    monkeypatch.setattr(evict, "resume_only", lambda path: False)

    async def post(path, body, **kw):
        return SimpleNamespace(status_code=404, json=lambda: {})

    w = _worker(worker_env, post)
    gap = asyncio.run(_max_gap_while(w.cleanup_tasks()))
    assert gap < 0.2, f"event loop frozen {gap:.2f}s inside cleanup_tasks"


def test_extended_sweep_keeps_its_candidate_checks_off_the_event_loop(worker_env, monkeypatch):
    _dirs(worker_env)
    monkeypatch.setattr(session_slim, "retained", lambda path: (time.sleep(0.25), False)[1])
    monkeypatch.setattr(deep_cleanup, "sweep_local", lambda *a, **k: [])
    monkeypatch.setattr(homecache, "clean_tmp", lambda *a, **k: [])
    monkeypatch.setattr(homecache, "clean", lambda *a, **k: [])
    monkeypatch.setattr(main, "session_slim", session_slim)

    async def post(path, body, **kw):
        if path.endswith("/sessions/expire"):
            return SimpleNamespace(status_code=200, json=lambda: {"active": []})
        return SimpleNamespace(status_code=200, json=lambda: {"tasks": {}})

    w = _worker(worker_env, post)
    policy = cleanup.Policy(worker_env, set())
    gap = asyncio.run(_max_gap_while(w.extended_sweep(policy, worker_env.parent / "home")))
    assert gap < 0.2, f"event loop frozen {gap:.2f}s inside extended_sweep"


def test_pycache_sweep_keeps_its_candidate_checks_off_the_event_loop(worker_env, monkeypatch):
    _dirs(worker_env)
    monkeypatch.setattr(session_slim, "retained", lambda path: (time.sleep(0.25), False)[1])
    monkeypatch.setattr(deep_cleanup, "sweep_pycache", lambda *a, **k: None)

    async def post(path, body, **kw):
        return SimpleNamespace(status_code=200, json=lambda: {"tasks": {}})

    w = _worker(worker_env, post)
    policy = cleanup.Policy(worker_env, set())
    gap = asyncio.run(_max_gap_while(w.pycache_sweep(policy)))
    assert gap < 0.2, f"event loop frozen {gap:.2f}s inside pycache_sweep"


def test_evict_collect_keeps_its_candidate_walks_off_the_event_loop(worker_env, monkeypatch):
    _dirs(worker_env)
    monkeypatch.setattr(evict, "withheld_files", lambda path: (time.sleep(0.25), [])[1])
    monkeypatch.setattr(evict, "only_record", lambda path: False)

    async def post(path, body, **kw):
        return SimpleNamespace(status_code=200, json=lambda: {"tasks": {}}, raise_for_status=lambda: None)

    w = _worker(worker_env, post)
    policy = cleanup.Policy(worker_env, set())
    gap = asyncio.run(_max_gap_while(evict.collect(w, policy)))
    assert gap < 0.2, f"event loop frozen {gap:.2f}s inside evict.collect"
