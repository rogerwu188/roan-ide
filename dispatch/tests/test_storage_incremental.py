"""Checkpointed an earlier change measurements, using only a temporary work root."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import stat
from types import SimpleNamespace

import pytest

from server import storage
from worker import storage as scanner
from test_case_28_storage import Database, put


@pytest.fixture
def rounds(tmp_path, monkeypatch):
    # Time passes at each budget check, independently of filesystem speed and asyncio's clock.
    state = tmp_path / "local/storage.json"
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(scanner, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: next(clock.ticks)))

    def run(budget=float("inf"), busy=(), shared=(), apparent=True):
        clock.ticks = iter(range(10_000))
        clock.now += 1
        return scanner.scan(tmp_path, shared, apparent, deadline=budget, busy=busy, state_path=state)

    run.state, run.clock = state, clock
    return run


def test_resume_large_task_and_many_directories(tmp_path, rounds):
    for i in range(12):
        for j in range(20):
            put(tmp_path / f"projects/red/t{i}/repo/sub{j // 5}/f{j}", 3)
    first = rounds(34, {"t9"})
    assert 0 < first["done"] < first["total"] == 12
    assert first["projects"]["red"]["top"][0]["name"] == "t9"
    assert stat.S_IMODE(rounds.state.stat().st_mode) == 0o600
    checkpoint = json.loads(rounds.state.read_text())
    assert len(checkpoint["pending"]) == len(checkpoint["results"]) == 1
    assert all(d["at"] for d in checkpoint["results"].values())
    last = first["projects"]["red"]["bytes"]
    for _ in range(60):
        report = rounds(11, {"t9"})  # too short to complete even one whole task
        assert report["status"] == "ok"
        assert report["projects"]["red"]["bytes"] >= last
        last = report["projects"]["red"]["bytes"]
        if report["done"] == report["total"]:
            break
    assert report["done"] == 12 and last == 720
    assert not json.loads(rounds.state.read_text())["pending"]
    assert list(rounds.state.parent.iterdir()) == [rounds.state]


def test_cache_age_count_mtime_and_mode(tmp_path, rounds):
    task = tmp_path / "projects/red/task"
    put(task / "sub/f", 15)
    assert rounds()["projects"]["red"]["bytes"] == 15
    put(task / "sub/f", 19)
    rounds.clock.now += 86000
    assert rounds()["projects"]["red"]["bytes"] == 15
    rounds.clock.now += 400    # reusing did not extend the age of the actual measurement
    assert rounds()["projects"]["red"]["bytes"] == 19
    info = task.stat()
    put(task / "new", 8)
    os.utime(task, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert rounds()["projects"]["red"]["bytes"] == 27
    put(task / "new", 11)
    os.utime(task, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
    assert rounds()["projects"]["red"]["bytes"] == 30
    assert rounds(apparent=False) == scanner.scan(tmp_path, [])


def test_oldest_checked_first(tmp_path, rounds):
    for name in "abc":
        put(tmp_path / f"projects/red/{name}/f", 10)
    rounds()
    for name in "abc":
        put(tmp_path / f"projects/red/{name}/new", 2)
    for n in range(3):
        report = rounds(4)
        assert report["projects"]["red"]["bytes"] == 30 + 2 * (n + 1)


def test_links_across_rounds_and_deleted_owner(tmp_path, rounds):
    tasks = tmp_path / "projects/red"
    shared = tmp_path / ".mirrors"
    src = tasks / "a/f"
    put(src, 11)
    put(tasks / "b/g", 7)
    shared.mkdir()
    for link in (tasks / "a/dup", tasks / "b/dup", shared / "dup"):
        link.hardlink_to(src)
    (tasks / "b/s").symlink_to(tasks / "a", target_is_directory=True)
    (tasks / "b/s2").symlink_to(src)
    report = rounds(4, {"a"}, [shared])
    assert report["done"] == 1
    report = rounds(shared=[shared])
    assert report["projects"]["red"]["bytes"] == 18 and report["shared"] == 0
    shutil.rmtree(tasks / "a")
    report = rounds(shared=[shared])
    assert report["projects"]["red"]["bytes"] == 18 and report["shared"] == 0
    assert [d["name"] for d in report["projects"]["red"]["top"]] == ["b"]
    assert str(tasks / "a") not in rounds.state.read_text()
    shutil.rmtree(tasks / "b")
    assert rounds(shared=[shared])["shared"] == 11


def test_unreadable_directories_and_disappearing_task(tmp_path, rounds, monkeypatch):
    base = tmp_path / "projects"
    for path in ("red/good/ok", "red/good/bad", "red/gone", "red/private", "blue/session"):
        put(base / path / "data", 9)
    original = os.scandir

    def denied(path):
        if not isinstance(path, int):
            if Path(path) in (base / "red/private", base / "blue"):
                raise PermissionError
            if Path(path) == base / "red/good/bad":
                raise OSError("I/O error")
        return original(path)

    original_walk = scanner._walk

    def remove(*args):
        finished = original_walk(*args)
        if (base / "red/gone").exists():
            shutil.rmtree(base / "red/gone")
        return finished

    with monkeypatch.context() as m:
        m.setattr(scanner.os, "scandir", denied)
        m.setattr(scanner, "_walk", remove)
        report = rounds()
    assert report["status"] == "ok" and report["skipped"] == 3
    assert report["projects"]["red"]["bytes"] == 9
    assert "gone" not in json.dumps(report) and "gone" not in rounds.state.read_text()
    retry = rounds()
    assert retry["skipped"] == 0 and retry["projects"]["red"]["bytes"] == 27


def test_interrupted_write_preserves_previous_checkpoint(tmp_path, rounds, monkeypatch):
    put(tmp_path / "projects/red/task/data", 9)
    rounds()
    data = rounds.state.read_bytes()

    def fail(source, target):
        assert Path(source).parent == target.parent
        assert stat.S_IMODE(Path(source).stat().st_mode) == 0o600
        raise OSError("disk full")

    monkeypatch.setattr(scanner.os, "replace", fail)
    with pytest.raises(OSError):
        rounds()
    assert rounds.state.read_bytes() == data
    assert list(rounds.state.parent.iterdir()) == [rounds.state]


def test_watchdog_keeps_last_complete_checkpoint(tmp_path, monkeypatch):
    sleeper = tmp_path / "slow.py"
    sample = dict(status="ok", projects={}, shared=15, done=1, total=2, skipped=0)
    sleeper.write_text(f"import time\nprint({json.dumps(sample)!r}, flush=True)\ntime.sleep(10)")
    monkeypatch.setattr(scanner, "__file__", str(sleeper))
    assert asyncio.run(scanner.measure(tmp_path, .5)) == sample


def test_old_and_new_reports_scope_and_progress():
    db = Database()
    old = dict(status="ok", projects={"red": dict(bytes=8, top=[])}, shared=1)
    new = dict(old, done=4, total=7, skipped=2)
    today = "2026-12-24"
    storage.record(db, "old", old, today)
    storage.record(db, "old", {"status": "timeout"}, today)
    storage.record(db, "new", new, today)
    storage.record(db, "private", dict(new, projects={"blue": dict(bytes=99, top=[])}), today)
    storage.record(db, "unknown", {"status": "error"}, today)
    machine = lambda host: {"title": host}
    all_rows = storage.summary(db, today, None, machine)
    assert all_rows["scanning"] == 2 and all_rows["progress"] == {"done": 8, "total": 14}
    public = all_rows["projects"][-1]["machines"]
    assert public[0]["progress"]["skipped"] == 2
    assert public[-1]["at"] is public[-1]["bytes"] is None
    view = storage.summary(db, today, ["red"], machine)
    assert view["scanning"] == 1 and "private" not in json.dumps(view) and "progress" not in view
    row, = view["projects"]
    assert row["bytes"] == 28 and [m["machine"]["title"] for m in row["machines"]] == ["new", "old"]
    assert row["machines"][1]["at"] == today
    storage.record(db, "new", dict(new, done=10), "2026-12-25")  # invalid, keeps last good
    failed = storage.summary(db, today, ["red"], machine)
    assert failed["scanning"] == 1
    assert failed["projects"][0]["machines"][0] == row["machines"][0] | {"status": "error"}
    storage.record(db, "new", dict(new, done=7), today)
    assert storage.summary(db, today, ["red"], machine)["scanning"] == 0


def test_deleted_partial_project_and_symlink_replacement(tmp_path, rounds):
    first = tmp_path / "projects/red/first"
    second = tmp_path / "projects/blue/second"
    for i in range(10):
        put(first / f"f{i}", 2)
    put(second / "ok", 3)
    report = rounds(6, {"first"})
    assert report["done"] == 0 and report["projects"]["red"]["bytes"] > 0
    shutil.rmtree(first.parent)
    first.parent.symlink_to(second.parent, target_is_directory=True)
    report = rounds()
    assert set(report["projects"]) == {"blue"} and report["done"] == report["total"] == 1
    assert not json.loads(rounds.state.read_bytes())["pending"]


def test_checkpoint_and_restart_in_an_allocated_tree(tmp_path, rounds):
    task = tmp_path / "projects/red/task"
    for i in range(12):
        put(task / f"sub/file-{i}", i + 5)
    (task / "link").hardlink_to(task / "sub/file-11")
    (task / "dir-link").symlink_to(task / "sub", target_is_directory=True)
    expected = scanner.tree_bytes(task, set())
    rounds.clock.ticks = iter(range(1000))
    captured = []

    # Simulate a hard shutdown immediately after the first checkpoint reaches the parent.
    class Shutdown(Exception):
        pass

    def stop(report):
        captured.append(report)
        raise Shutdown

    with pytest.raises(Shutdown):
        scanner.scan(tmp_path, [], state_path=rounds.state, deadline=21, checkpoint=stop)
    assert captured[0]["done"] == 0 and captured[0]["projects"]["red"]["bytes"] > 0
    assert json.loads(rounds.state.read_text())["pending"]
    assert rounds(apparent=False)["projects"]["red"]["bytes"] == expected
