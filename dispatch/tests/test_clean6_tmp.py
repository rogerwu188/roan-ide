"""an earlier change scratch rules. All deletion tests use private pytest roots."""
import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from worker import homecache as hc, resguard
from worker.main import Worker

NOW = 1800000000
OLD = NOW - 6 * 3600


def scratch(base, name):
    p = base / name
    (p / "sub").mkdir(parents=True)
    (p / "sub/file").write_text("data")
    for child in (p / "sub/file", p / "sub", p):
        os.utime(child, (OLD, OLD))
    return p


def test_exact_temp_names_and_roots(tmp_path, monkeypatch):
    for name in ("roan-dc-2012.UdqvOzVH", "roan-mactrial-1", "roan-sampleproject-review-016", "roan-uv-cache-016",
                 "uv-cache-roan-d04-21-review-20261221-1149", "ar-onboard", "ar-anything", "t123-scratch",
                 "t01-src", "t_work-venv", "pytest-of-me"):
        assert hc.worker_tmp_name(name, "me")
    for name in ("xroan-dc", "UV-cache-test", "uv-cache", "art", "tt-src2", "src", "pytest-of-other"):
        assert not hc.worker_tmp_name(name, "me")
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path)
    monkeypatch.setenv("TMPDIR", str(alias))
    assert hc.tmp_bases() == [Path("/tmp").resolve(), tmp_path.resolve()]
    monkeypatch.setenv("TMPDIR", "/tmp/")
    assert hc.tmp_bases() == [Path("/tmp").resolve()]


def test_six_hours_owner_busy_and_symlink(tmp_path, monkeypatch):
    stale = scratch(tmp_path, "roan-dc")
    fresh = scratch(tmp_path, "uv-cache-review")
    os.utime(fresh / "sub/file", (OLD + 1, OLD + 1))
    active = scratch(tmp_path, "ar-busy")
    task = scratch(tmp_path, "t_123-src")
    linked = tmp_path / "roan-link"
    linked.symlink_to(fresh)
    plain = tmp_path / "ar-file"
    plain.touch()
    with monkeypatch.context() as m:
        m.setattr(os, "getuid", lambda: stale.stat().st_uid + 1)
        assert hc.clean_tmp(bases=[tmp_path], snapshot=set(), now=NOW) == []
    rows = []
    steps = hc.clean_tmp([active / "sub", tmp_path / "work/t_123"], bases=[tmp_path], snapshot=set(),
                         measured=rows, now=NOW)
    assert [s["path"] for s in steps] == [str(stale)] and not stale.exists()
    assert all(p.exists() for p in (fresh, active, task, linked, plain))
    assert {r["status"] for r in rows} == {"已清理", "使用中", "6 小时内有改动"}


def test_open_file_and_cwd(tmp_path, monkeypatch):
    p = scratch(tmp_path, "roan-dc")
    with (p / "sub/file").open():
        assert not hc.clean_tmp(bases=[tmp_path], now=NOW)
    with monkeypatch.context() as m:
        m.chdir(p / "sub")
        assert not hc.clean_tmp(bases=[tmp_path], now=NOW)
    assert p.exists()


@pytest.mark.parametrize("name", [".git", "outputs", ".claude", ".codex"])
def test_scratch_name_does_not_authorize_nested_data(tmp_path, name):
    p = scratch(tmp_path, "ar-stale")
    data = p / "sub" / name / "draft"
    data.parent.mkdir()
    data.write_text("not delivered")
    for item in (data, data.parent, p / "sub", p):
        os.utime(item, (OLD, OLD))
    assert not hc.clean_tmp(bases=[tmp_path], snapshot=set(), now=NOW)
    assert data.exists()


def test_recheck_before_delete_and_failed_walk(tmp_path, monkeypatch):
    p = scratch(tmp_path, "ar-test")
    snapshots = iter([set(), {str(p / "sub/file")}])
    monkeypatch.setattr(hc, "in_use_snapshot", lambda: next(snapshots))
    assert not hc.clean_tmp(bases=[tmp_path], now=NOW)
    assert not hc.worker_tmp(hc.Guard(set()), time.monotonic() - 1, bases=[tmp_path], now=NOW)
    assert hc.clean_tmp(bases=[tmp_path], snapshot=hc.UNKNOWN, now=NOW)[0]["removed"] == 0
    assert p.exists()


def test_receipt_per_directory(tmp_path, monkeypatch):
    from server import app
    base = tmp_path / "tmp"
    paths = [scratch(base, "roan-1"), scratch(base, "uv-cache-a-very-long-directory-name-1234567890")]
    free = iter([100, 200, 200, 360])
    with monkeypatch.context() as m:
        m.setattr(hc.shutil, "disk_usage", lambda path: SimpleNamespace(free=next(free)))
        steps = hc.clean_tmp(bases=[base], now=NOW, snapshot=set())
    assert [(s["path"], s["freed_bytes"]) for s in steps] == [(str(paths[0]), 100), (str(paths[1]), 160)]
    db = app.DB(str(tmp_path / "machine.db"))
    monkeypatch.setattr(app, "db", db)
    try:
        measured = [dict(path=steps[1]["path"], bytes=160, status="已清理")]
        receipt = dict(at=NOW, removed=2, freed_bytes=260, free_bytes=360, cache_steps=steps[:1],
                       deep={"measured": measured, "auto_freed": steps[1:]})
        app.note_cleanup("host", receipt, None)
        saved = json.loads(db.one("SELECT report FROM machine_cleanup WHERE host='host'")["report"])
        assert saved == receipt
    finally:
        db.conn.close()


def test_task_tmp_lifetime(tmp_path):
    worker = Worker.__new__(Worker)
    worker.work_root = tmp_path / "work"
    workdir = worker.work_root / "t_123"
    render = resguard.make_render_dir(workdir)
    env = resguard.task_tmp_env(render)
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"]
    tmp = Path(env["TMPDIR"])
    assert tmp.is_relative_to(render)
    (tmp / "roan-dc").mkdir()
    Path(env["UV_CACHE_DIR"]).mkdir()
    (workdir / "outputs").mkdir()
    worker.task_residue("t_123", workdir)
    assert not tmp.exists() and not render.exists() and (workdir / "outputs").exists()


def test_task_tmp_rejects_link(tmp_path):
    link = resguard.render_dir(tmp_path)
    link.symlink_to(tmp_path)
    with pytest.raises(OSError):
        resguard.make_render_dir(tmp_path)


def test_regular_and_deep_sweep(tmp_path, monkeypatch):
    from worker import cleanup
    worker = Worker.__new__(Worker)
    worker.work_root = tmp_path / "work"
    worker.work_root.mkdir()
    worker.busy_dirs = {"s_session"}
    worker.running = {"t_active": None}
    base = tmp_path / "tmp"
    first = scratch(base, "roan-first")
    second = scratch(base, "ar-second")
    running = scratch(base, "t_active-src")
    for p in (first, second, running):
        for item in (p, p / "sub", p / "sub/file"):
            os.utime(item, (1, 1))

    async def skip():
        return []

    worker.cleanup_tasks = worker.cleanup_sessions = skip
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")
    monkeypatch.setattr(hc, "tmp_bases", lambda: [base])
    from worker import deep_cleanup
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(hc.shutil, "disk_usage", lambda _: SimpleNamespace(free=1, total=100, used=99))
    monkeypatch.setattr(deep_cleanup, "investigate", lambda *a: {"measured": [], "needs_confirm": []})
    monkeypatch.setattr(hc, "measure", lambda *args: [])
    for fn in ("local_files", "caches", "mirrors", "own_sessions", "evidence_archives"):
        monkeypatch.setattr(cleanup, fn, lambda *args: 0)
    monkeypatch.setattr(cleanup.project_cleanup, "projects", lambda *args: None)
    # The second tree is released between the regular and the low-disk pass.
    snapshots = iter([{str(second)}, {str(second)}, set(), set()])
    monkeypatch.setattr(hc, "in_use_snapshot", lambda: next(snapshots))
    asyncio.run(worker.sweep(cleanup.Policy(worker.work_root)))
    report = worker.cleanup_report
    assert report["removed"] == 2 and running.exists()
    assert report["cache_steps"][0]["path"] == str(first)
    assert report["deep"]["auto_freed"][0]["path"] == str(second)
    assert not first.exists() and not second.exists()
