"""Staged cleanup on fake volumes and an isolated Operations database."""
import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from common import config, disk_goal
from server import app as server
from worker import cleanup, deep_cleanup, main
from cleanup_cards import cards

GB = disk_goal.GB


def disk(free, total=200):
    return SimpleNamespace(free=free * GB, total=total * GB, used=(total-free) * GB)


def scan():
    return dict(id="a"*32, auto_freed=[], measured=[], needs_confirm=[
        dict(path="/home/test/Downloads/file", bytes=2*GB, mtime=100, action="备份后删除"),
        dict(path="/home/test/Downloads", bytes=9*GB, mtime=100, action="核对后删除"),
        dict(path="/", kind="本地快照", action="手动处理")])


@pytest.mark.parametrize("values,level", [([8, 30], 1), ([8, 20, 31], 2),
                                          ([8, 19, 29, 30], 3), ([8, 9, 10, 12], None)])
def test_stop_after_measured_target(tmp_path, monkeypatch, values, level):
    w = main.Worker.__new__(main.Worker)
    calls = []
    readings = iter(map(disk, values))
    monkeypatch.setattr(main.shutil, "disk_usage", lambda p: next(readings))

    async def first(*args):
        calls.append(1)
        return 0, []

    async def second(*args):
        calls.append(2)
        return []

    async def third(*args):
        calls.append(3)
        return scan()

    w.regular_sweep, w.extended_sweep, w.deep_sweep = first, second, third
    asyncio.run(w.sweep(cleanup.Policy(tmp_path)))
    report = w.cleanup_report
    assert report["target_bytes"] == 30*GB and disk_goal.target(100*GB) == 20*GB
    assert report["goal_met"] == (level is not None) and report["reached_level"] == level
    assert calls == list(range(1, len(values)))
    assert [s["freed_bytes"] for s in report["stages"]] == [(b-a)*GB for a, b in zip(values, values[1:])]
    if level is None:
        assert report["estimated_free_bytes"] == 21*GB
        assert report["deep"]["needs_confirm"][0]["bytes"] == 9*GB


def test_emergency_retry_window_and_exit_after_review(monkeypatch):
    w = main.Worker.__new__(main.Worker)
    w.last_cleanup_at = 1
    w.cleanup_requested = asyncio.Event()
    w.cleanup_report = {"goal_met": False, "below_red_line": True}
    monkeypatch.setattr(time, "monotonic", lambda: 300)
    w.check_disk(3072, 204800)
    assert not w.cleanup_requested.is_set()
    monkeypatch.setattr(time, "monotonic", lambda: 301)
    w.check_disk(3072, 204800)
    assert w.cleanup_requested.is_set() and w.cleanup_interval() == 300
    w.cleanup_requested.clear()
    w.review_paused = True
    w.check_disk(10239, 204800)  # still below five percent, even after manual review
    assert w.cleanup_requested.is_set()
    w.cleanup_requested.clear()
    w.check_disk(10240, 204800)
    assert not w.review_paused and not w.cleanup_requested.is_set()
    assert w.cleanup_interval() == main.CLEANUP_SECONDS
    w.cleanup_report["below_red_line"] = False
    w.last_cleanup_at = time.monotonic() - main.CLEANUP_GAP
    w.check_disk(2047, 204800)
    assert w.cleanup_requested.is_set()


def receipt():
    return dict(at=100, free_bytes=12*GB, total_bytes=200*GB, removed=1, freed_bytes=3*GB,
                stages=[dict(level=i, freed_bytes=GB, free_bytes=(9+i)*GB) for i in (1, 2, 3)], deep=scan())


@pytest.mark.parametrize("free,alert", [(GB, True), (2*GB-1, True), (2*GB, False), (12*GB, False), (30*GB, False)])
def test_receipt_red_line_and_goal_are_independent(tmp_path, monkeypatch, free, alert):
    assert disk_goal.RED_LINE == config.DISK_DEFAULT_GIB * GB == 2 * GB
    db = server.DB(str(tmp_path / "boundary.db"))
    monkeypatch.setattr(server, "db", db)
    db.ensure_inbox("default", "Operations")
    try:
        report = receipt()
        report.update(free_bytes=free, below_red_line=not alert, goal_met=True)
        report["stages"][-1]["free_bytes"] = free
        for _ in range(2):
            server.note_cleanup("machine", report, {"disk_free_mb": free // 2**20})
        view = server.machine_view("machine")["cleanup"]
        assert view["below_red_line"] is alert
        assert view["goal_met"] is (free >= 30*GB)
        assert view["target_bytes"] == 30*GB and len(view["deep"]["needs_confirm"]) == 3
        tickets = db.all("SELECT prompt FROM tasks WHERE target='Operations'")
        assert len(tickets) == int(alert)
        if alert:
            assert "磁盘未达标" in tickets[0]["prompt"]
    finally:
        db.conn.close()


def test_card_distinguishes_red_line_from_remaining_work():
    if not shutil.which("node") or subprocess.run(["node", "--version"], capture_output=True).returncode:
        pytest.skip("the admin card test requires a working Node.js runtime")
    reports = []
    for free in (1, 2, 12, 30):
        report = receipt()
        disk_goal.update(report, 200*GB, free*GB)
        reports.append(report)
    low, edge, partial, met = cards(reports)
    assert low["tone"] == "bad" and "需要手动清理" in low["summary"]
    for card, free in ((edge, 2), (partial, 12)):
        assert card["tone"] == "warn"
        assert card["summary"] == f"需要手动清理 释放 3 GB 剩余 {free} GB 目标 30 GB 上次清理 00:01"
        assert "待确认删除 3 项" in card["details"]
    assert "已达标" in met["summary"] and met["tone"] == "ok"


def test_confirm_remeasures_and_finishes(tmp_path, monkeypatch):
    w = main.Worker.__new__(main.Worker)
    w.work_root = tmp_path / "work"
    w.cleanup_report = receipt()
    w.busy_dirs = set()
    p = tmp_path / "Downloads"
    p.mkdir()
    w.cleanup_report["deep"]["needs_confirm"] = [dict(path=str(p), identity=deep_cleanup.identity(p))]
    monkeypatch.setattr(main.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(main.homecache, "in_use_snapshot", set)
    volumes = iter([disk(12), disk(31), disk(31)])
    monkeypatch.setattr(main.shutil, "disk_usage", lambda _: next(volumes))
    asyncio.run(w.confirmed_cleanup(dict(id="a"*32, request_id="one", path=str(p))))
    report = w.cleanup_report
    assert report["goal_met"] and report["free_bytes"] == 31*GB and report["review_done"]
    assert not p.exists() and report["confirmed"]["freed_bytes"] == 19*GB


def test_ops_dedup_new_scan_and_confirmation(tmp_path, monkeypatch):
    db = server.DB(str(tmp_path / "goals.db"))
    monkeypatch.setattr(server, "db", db)
    db.ensure_inbox("default", "Operations")
    try:
        def tickets():
            return db.all("SELECT * FROM tasks WHERE kind='inbox' AND target='Operations' AND status='queued'")
        report = receipt()
        report.update(free_bytes=GB)
        server.note_cleanup("machine", report, {"disk_free_mb": 1024})
        first, = tickets()
        assert "磁盘未达标" in first["prompt"] and "10.00 GB" in first["prompt"]
        assert first["prompt"].index("9.00 GB") < first["prompt"].index("2.00 GB ·")
        server.disk_notice("machine", 1000, {("default", "Operations")})
        report.update(at=101, free_bytes=GB*3//2)
        server.note_cleanup("machine", report, {"disk_free_mb": 1536})
        latest, = tickets()
        assert latest["id"] == first["id"] and "1.50 GB" in latest["prompt"]
        path = "/home/test/Downloads"
        body = server.DeleteIn(id="a"*32, path=path, confirm=path)
        request = asyncio.run(server.delete_candidate("machine", body, {"role":"admin"}))
        report.update(free_bytes=12*GB, confirmed=dict(request, path=path, status="已删除", freed_bytes=10*GB))
        server.deletion_command("machine", report)
        saved = json.loads(db.one("SELECT report FROM machine_cleanup WHERE host='machine'")["report"])
        assert not saved["goal_met"] and not saved["below_red_line"] and saved["free_bytes"] == 12*GB
        assert not tickets() and len(saved["deep"]["needs_confirm"]) == 1
    finally:
        db.conn.close()


def test_readonly_command_ack_never_deletes_or_drops_other_items(tmp_path, monkeypatch):
    w = main.Worker.__new__(main.Worker)
    w.work_root = tmp_path / "work"
    w.cleanup_report = receipt()
    w.busy_dirs = set()
    monkeypatch.setattr(main.shutil, "disk_usage", lambda _: disk(12))
    command = dict(id="a"*32, request_id="snapshot", path="/", reviewed=True)
    asyncio.run(w.confirmed_cleanup(command))
    assert w.cleanup_report["confirmed"]["status"] == "已核对"
    assert len(w.cleanup_report["deep"]["needs_confirm"]) == 2
    assert not w.cleanup_report["goal_met"]
    assert not getattr(w, "review_paused", False)


def test_admin_finishes_last_command_below_goal(tmp_path, monkeypatch):
    db = server.DB(str(tmp_path / "review.db"))
    monkeypatch.setattr(server, "db", db)
    db.ensure_inbox("default", "Operations")
    try:
        w = main.Worker.__new__(main.Worker)
        w.work_root, w.busy_dirs = tmp_path, set()
        w.cleanup_report = report = receipt()
        report["deep"]["needs_confirm"] = [dict(path="/", kind="本地快照", count=2)]
        server.note_cleanup("machine", report, None)
        body = server.DeleteIn(id="a"*32, path="/", confirm="/", reviewed=True)
        asyncio.run(server.delete_candidate("machine", body, {"role": "admin"}))
        command = server.deletion_command("machine", report)["deep_delete"]
        assert command["reviewed"]
        monkeypatch.setattr(main.shutil, "disk_usage", lambda _: disk(14))
        asyncio.run(w.confirmed_cleanup(command))
        server.deletion_command("machine", report)
        saved = json.loads(db.one("SELECT report FROM machine_cleanup WHERE host='machine'")["report"])
        assert saved["review_done"] and not saved["goal_met"] and saved["free_bytes"] == 14*GB
        assert not w.disk_retry_blocked()
        assert not db.one("SELECT id FROM tasks WHERE target='Operations' AND status='queued'")
    finally:
        db.conn.close()


# one retention period (cleanup.own_sessions defaults to retention.DAYS) on every machine, tight or not
@pytest.mark.parametrize("machine,tight,days", [(2, False, None), (2, True, None), (0, True, None), (None, True, None)])
def test_l1_preserves_disk2_and_disk3_when_goal_met(tmp_path, monkeypatch, machine, tight, days):
    worker = main.Worker.__new__(main.Worker)
    worker.work_root = tmp_path / "work"
    worker.work_root.mkdir()
    worker.busy_dirs = set()
    worker.guard_machine = machine
    worker.cleanup_tight = tight
    calls = []

    async def empty():
        return []

    worker.cleanup_tasks = worker.cleanup_sessions = empty
    monkeypatch.setattr(main.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(main.shutil, "disk_usage", lambda _: disk(50))
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")
    monkeypatch.setattr(cleanup.project_cleanup, "projects", lambda policy: None)
    for name in ("local_files", "caches"):
        monkeypatch.setattr(cleanup, name, lambda *args: 0)
    monkeypatch.setattr(cleanup, "mirrors", lambda root, policy: calls.append(root) or 1)
    monkeypatch.setattr(cleanup, "own_sessions", lambda home, root, policy, age, busy: calls.append((home, age)) or 2)
    monkeypatch.setattr(cleanup, "evidence_archives", lambda root, policy: 0)
    monkeypatch.setattr(main.homecache, "measure", lambda root, home: [{"name": "cache", "bytes": 42}])
    asyncio.run(worker.sweep(cleanup.Policy(worker.work_root)))
    assert calls == [worker.work_root, (tmp_path, days)]
    assert worker.cleanup_report["reached_level"] == 1
    assert worker.cleanup_report["removed"] == 3
    assert worker.cleanup_report["breakdown"][0]["bytes"] == 42


@pytest.mark.parametrize("reply,short", [({"machine_num": 0}, False), ({}, False), ({"machine_num": None}, False),
                                         ({"machine_num": True}, False), ({"machine_num": "2"}, False),
                                         ({"machine_num": -1}, False), ({"machine_num": 2}, True)])
def test_native_history_in_both_stages(tmp_path, monkeypatch, reply, short):
    w = main.Worker.__new__(main.Worker)
    w.work_root = tmp_path / "work"
    w.work_root.mkdir()
    w.guard_machine = 1  # Also test loss of a previously known identity.
    w.name = w.host = f"{0:d}#" if short else f"{2:d}#"
    w.local_concurrency = w.max_concurrency = 1
    w.note_slots(reply)
    w.busy_dirs = set()
    w.cleanup_tight = True
    w.cleanup_tasks = w.cleanup_sessions = lambda: asyncio.sleep(0, [])
    monkeypatch.setenv("AGENT_RUNTIME_HOME_CACHE_CLEAN", "0")
    monkeypatch.setattr(main.homecache, "tmp_bases", lambda: [tmp_path / "tmp"])
    monkeypatch.setattr(main.homecache, "in_use_snapshot", set)
    monkeypatch.setattr(main.shutil, "disk_usage", lambda _: disk(1))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cleanup.project_cleanup, "projects", lambda *_: None)
    for name in ("local_files", "caches", "mirrors"):
        monkeypatch.setattr(cleanup, name, lambda *_: 0)

    def old(rel, days, own=True):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        cwd = w.work_root / f"t_{1:016x}" if own else tmp_path / "code"
        p.write_text('{"type":"session_meta","payload":{"cwd":"%s"}}\n' % cwd)
        os.utime(p, (time.time() - days * 86400,) * 2)
        return p

    # an earlier change / C: the same on every machine (numbered or not, tight or not): this worker's own task sessions after
    # 3 days; the owner's sessions never, however old, in the regular and the extended sweep alike
    claude = old(".claude/projects/demo/chat.jsonl", 90, own=False)
    codex = old(".codex/sessions/chat.jsonl", 2)
    expired = old(".codex/sessions/expired.jsonl", 4)
    policy = cleanup.Policy(w.work_root)
    asyncio.run(w.regular_sweep(policy, tmp_path))
    assert claude.exists() and codex.exists() and not expired.exists()
    second = old(".codex/sessions/another.jsonl", 8)
    asyncio.run(w.extended_sweep(policy, tmp_path))
    assert claude.exists() and not second.exists() and codex.exists()
