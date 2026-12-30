"""PIN-RELEASE / prefer_worker / pin_strict. Synthetic sites and an in-memory DB only."""
import json

import pytest

from server import app as s, pin_release
from test_lease_admission import client, heartbeat, lease, occupy, register, submit, WORKER  # noqa: F401

REPO = "owner/sample"
SHA = "a" * 40


def same_os(client, wid, os_name="macos"):
    heartbeat(client, wid, machine={"os": os_name, "mem_avail_mb": 8000, "mem_total_mb": 16000,
                                    "disk_free_mb": 100000, "disk_total_mb": 200000})


def grant_repo():
    s.project_repositories.grant(s.db, "default", REPO, REPO)


def coding(client, **kw):
    grant_repo()
    return submit(client, task_type="coding", repo=REPO, **kw)


def offline(client, wid, age=180):
    s.db.run("UPDATE workers SET last_heartbeat_at=? WHERE id=?", s.now(-age), wid)


def stopped(client, tid, pin, stops, *, first_lease=True):
    s.db.run("""UPDATE tasks SET status='queued',worker_id=NULL,stops=?,queued_at=?,created_at=?,
                first_lease_at=? WHERE id=?""",
             json.dumps(stops), s.now(-130), s.now(-1000), s.now(-1000) if first_lease else None, tid)


def test_offline_releases_coding_order_to_same_os_machine(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first, "macos")
    same_os(client, second, "macos")
    offline(client, first, 130)
    tid = coding(client, pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), tid)
    assert lease(client, second) is None
    assert pin_release.check(s) == [tid]
    task = s.get_task(tid)
    assert task["pin_worker"] is None and task["pin_original"] == first
    assert task["pin_os"] == "macos"
    assert task["pin_release_note"] == f"指定机器 {3:d}# 已离线 2 分钟，已切换至任意机器"
    detail = client.get("/v1/tasks/" + tid).json()
    assert detail["pin_original_label"].startswith(f"{3:d}#")
    job = lease(client, second)
    assert job["id"] == tid


def test_full_machine_releases_after_two_minutes(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    s.op_set_slots("host3", "codex", 1)
    occupy(client, first)
    tid = coding(client, pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), tid)
    assert pin_release.check(s) == [tid]
    task = s.get_task(tid)
    assert task["pin_worker"] is None and task["pin_release_note"] == f"指定机器 {3:d}# 工位已满，等待 2 分钟后已切换至任意机器"
    assert lease(client, second)["id"] == tid


def test_strict_is_not_released(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    offline(client, first, 180)
    other = submit(client, task_type="other", pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), other)
    assert pin_release.check(s) == []
    assert s.get_task(other)["pin_worker"] == first
    strict_coding = coding(client, pin_worker=f"{3:d}#", pin_strict=True)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), strict_coding)
    assert pin_release.check(s) == []
    assert s.get_task(strict_coding)["pin_worker"] == first
    relaxed_other = submit(client, task_type="other", pin_worker=f"{3:d}#", pin_strict=False)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), relaxed_other)
    assert pin_release.check(s) == [relaxed_other]


def test_cross_os_is_not_released(client):
    first, linux = register(client, 3), register(client, 4)
    same_os(client, first, "macos")
    same_os(client, linux, "linux")
    offline(client, first, 180)
    tid = coding(client, pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), tid)
    assert pin_release.check(s) == []
    assert s.get_task(tid)["pin_worker"] == first
    mac = register(client, 5)
    same_os(client, mac, "macos")
    assert pin_release.check(s) == [tid]
    assert s.get_task(tid)["pin_os"] == "macos"
    assert lease(client, linux) is None
    assert lease(client, mac)["id"] == tid


def test_ran_with_published_checkpoint_releases_after_two_minutes_and_resumes(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    offline(client, first, 180)
    tid = coding(client, pin_worker=f"{3:d}#")
    stops = [{"reason": "QUOTA", "worker_id": first, "published": True, "commit_sha": SHA,
              "detail": "Codex 额度用尽，等待改派", "at": s.now(-200)}]
    stopped(client, tid, first, stops)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-110), tid)
    assert pin_release.check(s) == []
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), tid)
    assert pin_release.check(s) == [tid]
    job = lease(client, second)
    assert job["id"] == tid and job["base_ref"] == SHA
    assert job.get("published_checkpoint")


def test_ran_without_savepoint_waits_ten_minutes(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    offline(client, first, 700)
    tid = coding(client, pin_worker=f"{3:d}#")
    stops = [{"reason": "NO_PROGRESS", "worker_id": first, "at": s.now(-700)}]
    stopped(client, tid, first, stops)
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), tid)
    assert pin_release.check(s) == []
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-610), tid)
    assert pin_release.check(s) == [tid]
    assert lease(client, second)["id"] == tid


def test_ran_with_delivery_branch_releases_after_two_minutes(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    offline(client, first, 180)
    tid = coding(client, pin_worker=f"{3:d}#", push=True)
    result = {"push": {"pushed": True, "branch": "ar/" + tid, "commit_sha": SHA}, "commit_sha": SHA}
    stops = [{"reason": "NO_PROGRESS", "worker_id": first, "at": s.now(-200)}]
    stopped(client, tid, first, stops)
    s.db.run("UPDATE tasks SET result=?,queued_at=? WHERE id=?", json.dumps(result), s.now(-130), tid)
    assert pin_release.check(s) == [tid]


def test_release_writes_timeline_and_receipt_and_taken_message(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    offline(client, first, 130)
    tid = coding(client, pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-130), tid)
    assert pin_release.check(s) == [tid]
    detail = client.get("/v1/tasks/" + tid).json()
    assert detail["pin_worker"] is None and detail["pin_original"] == first
    receipts = [r for r in detail.get("receipts", []) if r["type"] == "pin_released"]
    assert receipts and receipts[0]["message"] == f"指定机器 {3:d}# 已离线 2 分钟，已切换至任意机器"
    events = client.get(f"/v1/tasks/{tid}/events/recent").json()["events"]
    assert any(e["kind"] == "pin_released" and f"指定机器 {3:d}# 已离线 2 分钟，已切换至任意机器"
               in e["payload"].get("message", "") for e in events)
    assert lease(client, second)["id"] == tid
    events = client.get(f"/v1/tasks/{tid}/events/recent").json()["events"]
    assert any(e["kind"] == "pin_taken" and f"指定机器 {3:d}# 已离线 2 分钟，已切换至任意机器，已由 {4:d}# 接收"
               in e["payload"].get("message", "") for e in events)


def test_prefer_worker_takes_first(client):
    first, second = register(client, 3), register(client, 4)
    tid = submit(client, prefer_worker=f"{3:d}#")
    assert s.get_task(tid)["prefer_worker"] == first
    assert lease(client, second) is None
    assert lease(client, first)["id"] == tid


def test_prefer_worker_gives_up_after_three_seconds(client):
    first, second = register(client, 3), register(client, 4)
    s.op_set_slots("host3", "codex", 1)
    occupy(client, first)
    tid = submit(client, prefer_worker=f"{3:d}#")
    assert lease(client, second) is None
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-4), tid)
    assert lease(client, second)["id"] == tid


def test_prefer_worker_offline_gives_up_after_three_seconds(client):
    first, second = register(client, 3), register(client, 4)
    offline(client, first, 200)
    tid = submit(client, prefer_worker=f"{3:d}#")
    assert lease(client, second) is None
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-4), tid)
    assert lease(client, second)["id"] == tid


def test_prefer_worker_cannot_combine_with_pin_worker(client):
    register(client, 3)
    r = client.post("/v1/tasks", json={"prompt": "x", "pin_worker": f"{3:d}#", "prefer_worker": f"{3:d}#"})
    assert r.status_code == 400 and r.json()["error_code"] == "PIN_PREFER_CONFLICT"


def test_dispatch_rules_explain_pin_worker_and_prefer_worker(client):
    rules = client.get("/v1/dispatch-rules").json()["rules"]
    assert "pin_worker 只用于必须在那台机器上做的事" in rules and "prefer_worker" in rules


def test_first_patrol_releases_already_queued_orders(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    offline(client, first, 180)
    tid = coding(client, pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=?,created_at=? WHERE id=?", s.now(-130), s.now(-130), tid)
    assert tid in [row["id"] for row in pin_release.candidates(s)]
    assert pin_release.check(s) == [tid]
    assert lease(client, second)["id"] == tid


def test_queue_release_texts_follow_the_situation(client):
    first, second = register(client, 3), register(client, 4)
    same_os(client, first)
    same_os(client, second)
    offline(client, first, 180)
    coding_tid = coding(client, pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-11), coding_tid)
    row = client.get("/v1/tasks/" + coding_tid).json()
    assert row["pin_release"] == f"{3:d}# 离线，可切换至任意机器"
    assert row["pin_release_en"] == f"{3:d}# is offline — click to allow any machine"
    # full
    online = register(client, 5)
    same_os(client, online)
    s.op_set_slots("host5", "codex", 1)
    occupy(client, online)
    full_tid = coding(client, pin_worker="5#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-11), full_tid)
    row = client.get("/v1/tasks/" + full_tid).json()
    assert row["pin_release"] == "5# 工位已满，可切换至任意机器"
    assert row["pin_release_en"] == "5# is full — click to allow any machine"
    # strict
    strict_tid = submit(client, task_type="other", pin_worker=f"{3:d}#")
    s.db.run("UPDATE tasks SET queued_at=? WHERE id=?", s.now(-11), strict_tid)
    row = client.get("/v1/tasks/" + strict_tid).json()
    assert row["pin_release"] == f"任务依赖 {3:d}# 上的文件或软件，仅可在 {3:d}# 运行。"
    assert row["pin_release_en"] == f"This order needs files or software on {3:d}#; it can only run on {3:d}#"
