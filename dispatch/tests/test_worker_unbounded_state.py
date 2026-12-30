"""2026-12-24 audit, category 6: two per-task structures that only grew across weeks:
guard_archived remembered every archived evidence directory for ever, and usage_backfill.bind left one small
file per metered task in .ar-meta/usage with nothing that ever removed them."""
import asyncio
import os
import time
from pathlib import Path

import pytest

from worker import main, resguard, usage_backfill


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


def test_guard_archived_is_bounded(worker_env, monkeypatch):
    monkeypatch.setattr(main, "GUARD_ARCHIVED_MAX", 8)
    monkeypatch.setattr(resguard, "archive_evidence", lambda *a, **k: None)
    w = main.Worker()

    async def run():
        for i in range(30):
            d = worker_env / f"t_{i:016x}"
            d.mkdir()
            await w.guard_archive(d)

    asyncio.run(run())
    assert len(w.guard_archived) == 8


def test_usage_bindings_are_pruned_after_a_week(worker_env):
    folder = worker_env / ".ar-meta" / "usage"
    folder.mkdir(parents=True)
    old = folder / ("a" * 64)
    new = folder / ("b" * 64)
    old.write_text("sess-1")
    new.write_text("sess-2")
    week_ago = time.time() - 8 * 86400
    os.utime(old, (week_ago, week_ago))
    assert usage_backfill.prune(worker_env) == 1
    assert not old.exists() and new.exists()
    assert usage_backfill.prune(worker_env) == 0


def test_bind_then_prune_round_trip(worker_env):
    usage_backfill.bind(worker_env, "t_" + "1" * 16, "lease-1", "claude_code", "sess-abc")
    folder = worker_env / ".ar-meta" / "usage"
    assert len(list(folder.iterdir())) == 1
    assert usage_backfill.prune(worker_env, max_age=0) == 1


def test_prune_only_owns_usage_bindings(worker_env):
    other = worker_env / "other"
    other.mkdir()
    name = "c" * 64
    (other / name).write_text("kept")
    meta = worker_env / ".ar-meta"
    (other / "usage").mkdir()
    (other / "usage" / name).write_text("kept")
    meta.symlink_to(other, target_is_directory=True)
    assert usage_backfill.prune(worker_env, max_age=0) == 0
    meta.unlink()
    folder = meta / "usage"
    folder.mkdir(parents=True)
    (folder / name).symlink_to(other / name)
    (folder / "unrelated").write_text("kept")
    assert usage_backfill.prune(worker_env, max_age=0) == 0
    assert (folder / "unrelated").is_file() and (folder / name).is_symlink()
    assert (other / "usage" / name).is_file()
