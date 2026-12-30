"""A failed cleanup (heartbeat cleanup.notes, code CLEANUP_FAILED) as list_workers, tickets and the admin card show it."""
import json
import shutil
import subprocess

import pytest

from common import disk_goal
from server import app as server
from cleanup_cards import cards

GB = disk_goal.GB
NOTE = {"code": "CLEANUP_FAILED", "detail": "清理失败：cleanup_tasks（TypeError）"}


def report(**extra):
    return dict(at=100, free_bytes=30 * GB, removed=0, freed_bytes=0, reasons={"unknown": 1}, notes=[NOTE], **extra)


def test_machine_view_and_ticket(tmp_path, monkeypatch):
    db = server.DB(str(tmp_path / "x.db"))
    monkeypatch.setattr(server, "db", db)
    db.ensure_inbox("default", "Operations")
    try:
        task, _ = server.create_task(server.TaskIn(kind="inbox", target="Operations", created_by="t", project="default",
                                                   title="t", prompt="p"))
        db.run("INSERT INTO disk_cleanup_requests VALUES('r','machine',?)", json.dumps([task["id"]]))
        server.note_cleanup("machine", report(request_id="r"), None)
        assert server.machine_view("machine")["cleanup"]["notes"] == [NOTE]
        prompt = db.one("SELECT prompt FROM tasks WHERE id=?", task["id"])["prompt"]
        assert "CLEANUP_FAILED 清理失败：cleanup_tasks（TypeError）" in prompt
        assert not db.one("SELECT 1 FROM disk_cleanup_requests WHERE id='r'")
    finally:
        db.conn.close()


@pytest.mark.parametrize("details", [True, False])
def test_card(details):
    if not shutil.which("node") or subprocess.run(["node", "-e", "null?.x"], capture_output=True).returncode:
        pytest.skip("the admin card test requires Node.js 14 or newer")
    failed, plain = cards([report(), {**report(), "notes": [{"code": "dirty", "detail": "x"}]}], details)
    assert failed["tone"] == "bad" and failed["summary"].startswith("清理失败 ")
    assert "清理失败" not in plain["summary"] and plain["tone"] != "bad"
    for raw in ("CLEANUP_FAILED", "cleanup_tasks", "TypeError"):
        assert raw not in failed["summary"] + failed["details"]
    if details:
        assert "清理任务目录：数据类型错误" in failed["details"]
        assert "CLEANUP_FAILED\n" + NOTE["detail"] in failed["tips"]
    else:
        assert not failed["details"]
