"""Deterministic pressure, real directory entries and no connection to a running worker."""
import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from worker import clean_policy, cleanup, evict, kept, main, pace, storage, task_preserve

GB = 1 << 30


class Clock:
    time = staticmethod(time.time)
    now = 1000.

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS", "30")
    fake = Clock()
    for module in (pace, clean_policy, evict):
        monkeypatch.setattr(module, "time", fake)
    return fake


def name(i):
    return f"t_{i:016x}"


def facts(**kw):
    return dict(dict(status="succeeded", finished_age_s=4 * 86400, outputs="none", session_busy=False), **kw)


def worker(root, known):
    w = main.Worker.__new__(main.Worker)
    w.work_root, w.worker_id = root, "test"
    w.busy_dirs, w.cleaning, w.running = {name(999)}, {}, {name(999): object()}
    w.cleanup_id = w.cleanup_running = None
    w.busy_paths = lambda: [root / name(999)]

    async def post(route, body):
        if route == "/w/tasks/status":
            data = {"tasks": {tid: known[tid] for tid in body["ids"] if tid in known}}
        elif route == "/w/tasks/cleanup":
            data = dict(eligible=body["ids"], confirmed={}, held={})
        else:
            assert route == "/w/sessions/expire"
            data = dict(expired=[], active=[])
        return SimpleNamespace(status_code=200, json=lambda: data, raise_for_status=lambda: None)
    w.post = post
    return w


@pytest.fixture
def idle_proc(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    (proc / "self/fd").mkdir(parents=True)
    monkeypatch.setattr(clean_policy, "PROC", proc)


def test_busy_round_prioritises_ten_expired_over_fifty_remembered(tmp_path, monkeypatch, clock):
    """At 25 s per size walk and 5 s per yield the old code stopped after 4 walks and 0 removals."""
    root = tmp_path.resolve()
    known = {name(i): facts() for i in range(60)}
    w = worker(root, known)
    policy = cleanup.Policy(root)
    policy.quick, policy.deadline = True, clock.now + 900
    policy.memory = kept.Kept(root)
    for i, tid in enumerate(known):
        p = root / tid
        p.mkdir()
        (p / "draft").touch()
        if i < 50:
            told = ["none", None, None]
            policy.memory.add("evict", p, told, policy.memory.look(p, told), "unverifiable", "checked")
        else:
            async def remove(p=p):
                pace.checkpoint(p.name)
                clock.advance(4)
                (p / "draft").unlink()
                p.rmdir()
                cleanup.expired(policy, p, "salvaged", 256 << 20)
                return True
            policy.later[p] = remove
    walks = []

    def slow(p):
        walks.append(p)
        clock.advance(25)
        pace.checkpoint()
        return GB

    monkeypatch.setattr(cleanup, "dir_bytes", slow)
    monkeypatch.setattr(cleanup, "disk_room", lambda p: (8 * GB, 100 * GB))
    monkeypatch.setattr(evict, "home_repos", lambda *args: [])
    monkeypatch.setattr(cleanup, "mirrors", lambda *args: 0)
    monkeypatch.setattr(cleanup, "dedupe_mirrors", lambda *args: dict(removed=0, freed_bytes=0))
    gate = pace.Pace(busy=lambda: True, sleep=clock.advance)
    gate.naps, gate.pressed = 5, lambda: True
    token = pace.CURRENT.set(gate)
    try:
        asyncio.run(evict.run(w, policy, root))
    finally:
        pace.CURRENT.reset(token)
    assert not walks and policy.memory.skipped == 50
    assert policy.eviction["second_pass"] == dict(due=10, removed=10, kept=0, not_reached=0)
    assert policy.finished["freed_bytes"] == 10 * (256 << 20)
    assert clock.now - gate.started == 90 and gate.paused == 50
    assert all((root / name(i)).exists() == (i < 50) for i in range(60))
    assert policy.finished["kept_by_reason"]["unverifiable"] == {"n": 50, "unmeasured": 50}
    assert "未测" in cleanup.finished_text(policy.finished)
    assert all(row["bytes"] is None for row in policy.eviction["kept"])
    rescue = next(r for r in pace.report(policy)["cleanup_steps"] if r["step"] == "rescue")
    assert rescue["processed"] == rescue["removed"] == 10 and rescue["work_s"] == 40


def test_three_rounds_resume_noncontiguous_misses(tmp_path, monkeypatch, clock, idle_proc):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    ids = [name(i) for i in (2, 5, 8, 11, 14, 17)]
    known = {tid: facts() for tid in ids}
    for tid in ids:
        (root / tid).mkdir()
        (root / tid / "draft").touch()
    seen = []
    monkeypatch.setenv("HOME", str(root.parent))
    monkeypatch.setattr(pace.Pace, "pressed", lambda self: False)
    monkeypatch.setattr(cleanup, "disk_room", lambda p: (50 * GB, 100 * GB))
    monkeypatch.setattr(cleanup, "candidates", lambda _: [root / n for n in reversed(ids)])
    monkeypatch.setattr(main.Worker, "repo_remote", lambda *a: None)

    def slow(plan):
        seen.append(plan.path.name)
        clock.advance(31)
        raise cleanup.Keep("running")
    monkeypatch.setattr(task_preserve.Plan, "collect", slow)
    for i in range(3):
        w = worker(root, known)
        asyncio.run(w._cleanup_once(quick=True))
        assert not w.cleanup_failed, w.cleanup_report
        cursor = json.loads((root / ".state/cleanup-cursor.json").read_text())["quick"]
        assert len(cursor["pending"]) == 4
        steps = w.cleanup_report["cleanup_steps"]
        if i == 0:
            assert [s["step"] for s in steps[:2]] == ["leftovers", "delete"]
        assert next(s for s in steps if s["step"] == "delete")["not_reached"] == cursor["pending"]
        assert w.cleanup_go_on
        assert len(seen) == (i + 1) * 2
    assert set(seen) == set(ids)


def test_timeout_before_last_status_batch_resumes_across_sweep_modes(tmp_path, monkeypatch, idle_proc):
    from worker import cloud_cleanup
    root = tmp_path.resolve()
    paths = [root / name(i) for i in range(253)]
    for p in paths:
        p.mkdir()
    w = worker(root, {})
    w.cleanup_policy = policy = cleanup.Policy(root)
    policy.task_round = True
    policy.cursor = pace.Cursor(root, "full")
    monkeypatch.setattr(cleanup, "candidates", lambda _: paths)

    async def interrupted(policy, batch):
        if len(batch) < 250:
            raise pace.TimeUp()
        return {"tasks": {p.name: facts(status="queued") for p in batch}}

    w.task_status = interrupted
    with pytest.raises(pace.TimeUp):
        asyncio.run(w.cleanup_tasks())
    assert list(policy.missed) == [p.name for p in paths[250:]]
    policy.cursor.row["pending"] = list(policy.missed)
    policy.cursor.save(False)
    policy.cursor = pace.Cursor(root, "quick")
    (paths[1] / "new").write_bytes(b"x" * 5000)
    (paths[-1] / "bigger").write_bytes(b"x" * 1000)
    policy.started_full = True
    assert cloud_cleanup.release_order(w, policy, [paths[1], *reversed(paths[250:])]) == paths[250:] + [paths[1]]


def test_explicit_orphan_is_unvisited_not_running_when_clock_expires(tmp_path):
    root = tmp_path.resolve()
    path = root / name(2)
    path.mkdir()
    w = worker(root, {})
    w.cleanup_policy = policy = cleanup.Policy(root)
    policy.status = {path.name: task_preserve.orphan()}
    policy.timed_out = True
    asyncio.run(w.cleanup_finished([path, path], None))
    assert policy.missed == {path.name: "delete"}
    assert policy.finished["kept_reasons"] == {"not_reached": 1}


def test_wall_work_and_emergency_boundaries(monkeypatch, clock):
    free = [8 * GB, 100 * GB]
    gate = pace.Pace(busy=lambda: True, free=lambda: tuple(free), sleep=clock.advance)
    gate.pressed = lambda: True
    assert gate.remaining() == 120
    gate.look()
    assert gate.paused == 30 and gate.remaining() == 120
    clock.advance(40)
    assert gate.remaining() == 80
    clock.advance(80)
    assert gate.over()
    free[0] = 3 * GB
    clock.advance(3)
    assert gate.critical() and not gate.limited()
    gate.look()
    assert gate.paused == 45
    free[:] = 9 * GB, 200 * GB
    clock.advance(3)
    assert gate.critical()
    free[0] = 10 * GB
    clock.advance(3)
    assert not gate.critical() and gate.remaining() == 120
    assert not pace.critical_room(5 * GB, 80 * GB)
    assert pace.critical_room(5 * GB - 1, 80 * GB)
    # Simulate a sleeper that returns late. A pause cannot extend the wall limit.
    gate.sleep = lambda _: clock.advance(301)
    with pytest.raises(pace.TimeUp):
        gate.look()


def test_half_of_busy_work_reserved_during_a_slow_walk(tmp_path, clock):
    gate = pace.Pace(busy=lambda: True, sleep=clock.advance)
    gate.pressed = lambda: True
    policy = cleanup.Policy(tmp_path)
    policy.deadline = clock.now + 900
    token = pace.CURRENT.set(gate)
    try:
        with pace.window(policy, .5, first=True):
            assert gate.remaining() == 60
            for _ in range(5):
                gate.look()
            assert gate.paused == 90 and gate.remaining() == 60
            clock.advance(60)
            with pytest.raises(pace.TimeUp):
                gate.tick(pace.FILES)
        with pace.window(policy):
            assert gate.remaining() == 60
            assert not policy.overdue()
    finally:
        pace.CURRENT.reset(token)


def test_storage_legacy_disk_fallback_and_invalidation(tmp_path):
    d = tmp_path / name(1)
    d.mkdir()
    (d / "file").write_bytes(b"bytes")
    os.link(d / "file", d / "link")
    state = tmp_path / ".state/storage.json"
    storage.scan(tmp_path, [], state_path=state)
    sizes = kept.Sizes(tmp_path)
    size = sizes.get(d)
    assert size == (d.lstat().st_blocks + (d / "file").lstat().st_blocks) * 512
    sizes.save()
    state.unlink()
    assert kept.Sizes(tmp_path).get(d) == size
    os.utime(d, (1, 1))
    assert kept.Sizes(tmp_path).get(d) is None
    state.write_text('{"results": {"bad": false}}')
    assert kept.Sizes(tmp_path).get(d) is None
    (state.parent / "cleanup-cursor.json").write_text('{"quick":{"at":"b","steps":["x"],"tries":{}}}')
    assert pace.Cursor(tmp_path, "quick").row["at"] == "b"


def test_real_filesystem_round_never_visits_running_or_queued(tmp_path, monkeypatch, idle_proc):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    monkeypatch.setattr(pace.Pace, "pressed", lambda self: False)
    monkeypatch.setattr(cleanup, "disk_room", lambda p: (3 * GB, 100 * GB))
    known = {name(1): facts(), name(2): facts(session_busy=True), name(3): facts(status="running"),
             name(4): facts(session_latest=True, session_busy=True), name(999): facts()}
    for tid in known:
        (root / tid).mkdir()
        (root / tid / "draft.tmp").write_bytes(b"a" * ((16 << 20) if tid == name(1) else 8))
    w = worker(root, known)
    seen = []
    original = task_preserve.Plan.collect

    def check(plan):
        seen.append(plan.path.name)
        assert plan.path.name == name(1)
        return original(plan)

    monkeypatch.setattr(task_preserve.Plan, "collect", check)
    asyncio.run(w._cleanup_once(quick=True))
    assert not w.cleanup_failed, w.cleanup_report
    assert seen == [name(1)] and not (root / name(1)).exists()
    assert w.cleanup_report["finished_dirs"]["freed_bytes"] >= 16 << 20
    from worker import cleanup_audit
    records = cleanup_audit.pending(w)
    removed, = [r for r in records if r["action"] == "deleted"]
    assert removed["path"] == str(root / name(1)) and removed["bytes"] >= 16 << 20
    assert removed["run"] == w.cleanup_report["audit_run"]
    assert sum(r["action"] == "kept" for r in records) == len(known) - 1
    assert {Path(r["path"]).name for r in records if r["action"] == "kept"} == set(known) - {name(1)}
    for tid in list(known)[1:]:
        assert (root / tid / "draft.tmp").read_bytes() == b"a" * 8


def test_whole_busy_sweep_skips_remembered_trees(tmp_path, monkeypatch, clock, idle_proc):
    root = tmp_path.resolve() / "work"
    root.mkdir()
    monkeypatch.setenv("HOME", str(root.parent))
    known = {name(i): facts() for i in range(60)}
    w = worker(root, known)
    memory = kept.Kept(root)
    for i, tid in enumerate(known):
        p = root / tid
        p.mkdir()
        (p / "draft").touch()
        if i < 50:
            plan = task_preserve.Plan(w, cleanup.Policy(root), p, known[tid], None)
            told = [*plan.proof_key(), plan.early]
            memory.add("cloud", p, told, memory.look(p, told), "unsafe_repo")
    memory.save()
    visited = []
    real = task_preserve.Plan.collect

    def removing(plan):
        visited.append(plan.path.name)
        clock.advance(4)
        return real(plan)

    def slow(path):
        clock.advance(25)
        pytest.fail(f"walk for size: {path.name}")

    class Pressed(pace.Pace):
        def __init__(self, **kw):
            super().__init__(**kw, sleep=clock.advance)
            self.naps = 5

        def pressed(self):
            return True

    monkeypatch.setattr(pace, "Pace", Pressed)
    monkeypatch.setattr(cleanup, "disk_room", lambda p: (8 * GB, 100 * GB))
    monkeypatch.setattr(task_preserve.Plan, "collect", removing)
    monkeypatch.setattr(cleanup, "dir_bytes", slow)
    monkeypatch.setattr(evict, "home_repos", lambda *args: [])
    monkeypatch.setattr(main.Worker, "repo_remote", lambda *a: None)
    asyncio.run(w._cleanup_once(quick=True))
    assert not w.cleanup_failed, w.cleanup_report
    assert set(visited) == {name(i) for i in range(50, 60)}
    assert sum((root / n).exists() for n in known) == 50
    step = next(s for s in w.cleanup_report["cleanup_steps"] if s["step"] == "delete")
    assert step["step"] == "delete" and step["processed"] == 60 and step["removed"] == 10
    assert step["paused_s"] == 50 and step["work_s"] == 40 and step["not_reached"] == []
    assert w.cleanup_report["removed"] == 10


def test_emergency_full_round_and_resume_across_round_types(tmp_path, clock):
    gate = pace.Pace(busy=lambda: True, free=lambda: (3 * GB, 100 * GB), sleep=clock.advance)
    gate.begin_round(evict.round_seconds())
    assert gate.remaining() == 900
    gate.pressed = lambda: True
    gate.look()
    assert gate.remaining() == 900 and gate.paused == 15
    clock.advance(900)
    assert gate.over()
    cursor = pace.Cursor(tmp_path, "quick")
    cursor.row["pending"] = [name(1), "projects/app/" + name(3)]
    cursor.cut(name(1))
    cursor.save(False)
    assert pace.Cursor(tmp_path, "full").order([name(1), name(2), "projects/app/" + name(3)]) == [
        "projects/app/" + name(3), name(1), name(2)]


def test_additive_report_and_unknown_size(tmp_path):
    from server import app
    policy = cleanup.Policy(tmp_path)
    with pace.phase(policy, "delete") as step:
        step["processed"] += 2
        policy.missed["projects/sample/" + name(3)] = "delete"
    policy.output_events.append(dict(task=name(5), action="expired", reason="补传未成功，已保留 3 天"))
    extra = pace.report(policy)
    assert app.cleanup_progress({}) == {}
    assert app.cleanup_progress(extra) == extra
    summary = dict(kept=1, removed=0, freed_bytes=0, kept_reasons={"retention": 1},
                   kept_by_reason={"retention": dict(n=1, unmeasured=1)}, unmeasured=[name(3)])
    clean = app.cleanup_finished(summary)
    assert "未测" in app.cleanup_finished_text(clean) and "kept_bytes" not in clean
