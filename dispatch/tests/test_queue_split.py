"""QUEUE-SPLIT: only orders really waiting for a slot count in 排队; orders waiting for their own previous order
(still running) are separate; a previous order that ended without delivering code is actionable, with two ways out
(rerun the previous order, or start from the latest code). Synthetic SQLite and workers only."""
import pytest

from test_cont_quota_acceptance import BASE, REPO, WORKER, lease, rt, submit, task  # noqa: F401
from test_code_delivery import W, finish

A, B, C = (x * 40 for x in "abc")


def slots(c, headers):
    r = c.get("/v1/slots", headers=headers)
    assert r.is_success, r.text
    return r.json()


def coding_root(c, key, **extra):
    args = dict(repo=REPO, base_ref=BASE, push=True, task_type="coding", prompt="first")
    args.update(extra)
    return submit(c, key, **args)


def fail_parent(c, root):
    r = c.post(f"/w/tasks/{root}/complete", headers=WORKER, json=dict(
        worker_id=W, status="failed", error_code="AGENT_FAILED", result={"final_text": "synthetic failure"}))
    assert r.is_success, r.text


def test_waiting_previous_is_not_counted_then_blocked_when_parent_ends(rt):
    s, c, key = rt
    admin = {"Authorization": "Bearer admin-cq-synthetic"}
    root = coding_root(c, key)
    assert lease(c, W)["id"] == root
    child = submit(c, key, continue_from=root, task_type="coding", prompt="second", require_parent_delivery=True)
    # Previous order still running: waiting for one's own previous order, not 排队.
    data = slots(c, admin)
    assert (data["queued"], data["waiting_previous"], data["blocked_previous"]) == (0, 1, 0)
    assert data["queue_reasons"] == [] and data["longest_wait_s"] is None and data["long_wait"] is False
    wait = data["waiting_previous_tasks"][0]
    assert (wait["id"], wait["predecessor_id"]) == (child, root) and wait["predecessor_status"] in ("leased", "running")
    assert wait["predecessor_worker_label"] and wait["predecessor_elapsed_s"] >= 0
    assert wait["message"] and wait["message_en"]
    assert data["blocked_previous_tasks"] == []
    proj = next(p for p in data["projects"] if p["name"] == "synth-cq")
    assert (proj["queued"], proj["waiting_previous"], proj["blocked_previous"]) == (0, 1, 0)
    assert proj["longest_wait_s"] is None
    # Same numbers for a scoped caller.
    scoped = slots(c, key)
    assert scoped["scoped"] and (scoped["queued"], scoped["waiting_previous"], scoped["blocked_previous"]) == (0, 1, 0)
    # The parent ends without delivering code: now it is actionable.
    fail_parent(c, root)
    data = slots(c, admin)
    assert (data["queued"], data["waiting_previous"], data["blocked_previous"]) == (0, 0, 1)
    b = data["blocked_previous_tasks"][0]
    assert (b["id"], b["predecessor_id"], b["predecessor_status"]) == (child, root, "failed")
    assert b["message"] == f"前序任务 {root} 未交付代码，无法继续"
    assert root in b["message_en"] and "delivered no code" in b["message_en"]
    assert data["queue_reasons"] == [] and data["longest_wait_s"] is None


@pytest.mark.parametrize("ending", ["failed", "cancelled", "push_failed"])
def test_any_ended_previous_without_delivery_is_blocked(rt, ending):
    s, c, key = rt
    admin = {"Authorization": "Bearer admin-cq-synthetic"}
    root = coding_root(c, key)
    assert lease(c, W)["id"] == root
    child = submit(c, key, continue_from=root, task_type="coding", prompt="second", require_parent_delivery=True)
    if ending == "failed":
        fail_parent(c, root)
    elif ending == "cancelled":
        assert c.post(f"/v1/tasks/{root}/cancel", headers=admin).is_success
    else:
        assert finish(c, root, A, B, push={"pushed": False}).is_success
    assert task(c, key, root)["status"] == ("cancelled" if ending == "cancelled" else "failed")
    data = slots(c, admin)
    assert (data["queued"], data["waiting_previous"], data["blocked_previous"]) == (0, 0, 1)
    b = data["blocked_previous_tasks"][0]
    assert b["id"] == child and b["predecessor_id"] == root
    assert b["message"] == f"前序任务 {root} 未交付代码，无法继续"
    # Still not leaseable until the submitter picks one of the two actions.
    assert not lease(c, "two:w")


def test_start_from_latest_detaches_and_leases_from_default_base(rt):
    s, c, key = rt
    admin = {"Authorization": "Bearer admin-cq-synthetic"}
    s.db.run("UPDATE projects SET default_base_ref=? WHERE name=?", "main", "synth-cq")
    root = coding_root(c, key)
    assert lease(c, W)["id"] == root
    child = submit(c, key, continue_from=root, task_type="coding", prompt="second", require_parent_delivery=True)
    # While the previous order is still running there is nothing to detach.
    r = c.post(f"/v1/tasks/{child}/start-from-latest", headers=key)
    assert r.status_code == 409 and r.json()["error_code"] == "PREVIOUS_RUNNING"
    fail_parent(c, root)
    r = c.post(f"/v1/tasks/{child}/start-from-latest", headers=key)
    assert r.is_success, r.text
    out = r.json()
    assert out["id"] == child and out["started_from_latest"] is True
    assert out["continued_from"] is None and out["require_parent_delivery"] == 0
    assert out["base_ref"] == "main" and out["session_key"] is None
    assert out["queue_reason"] not in ("parent_not_delivered", "session_busy")
    assert c.get(f"/v1/tasks/{child}", headers=key).json()["queue_reason"] == out["queue_reason"]
    data = slots(c, admin)
    assert (data["queued"], data["waiting_previous"], data["blocked_previous"]) == (1, 0, 0)
    assert data["queue_reasons"][0]["queue_reason"] in ("awaiting_lease", "slots_full")
    got = lease(c, "two:w")
    assert got["id"] == child and got["base_ref"] == "main"
    events = c.get(f"/v1/tasks/{child}/events/recent", headers=admin).json()["events"]
    assert any(e.get("kind") == "start_from_latest" for e in events)


def test_start_from_latest_requires_blocked_queued_order(rt):
    s, c, key = rt
    root = coding_root(c, key)
    assert lease(c, W)["id"] == root
    plain = submit(c, key, prompt="plain", repo=REPO, base_ref=BASE, task_type="coding")
    r = c.post(f"/v1/tasks/{plain}/start-from-latest", headers=key)
    assert r.status_code == 409 and r.json()["error_code"] == "NOT_BLOCKED"


def test_rerun_previous_creates_a_fresh_order(rt):
    s, c, key = rt
    root = coding_root(c, key, title="上一张", prompt="do the first part")
    assert lease(c, W)["id"] == root
    child = submit(c, key, continue_from=root, task_type="coding", prompt="second", require_parent_delivery=True)
    fail_parent(c, root)
    r = c.post(f"/v1/tasks/{child}/rerun-previous", headers=key)
    assert r.status_code == 201, r.text
    out = r.json()
    new = out["id"]
    assert new != root and new != child and out["rerun_of"] == root and out["created"] is True
    assert out["prompt"] == "do the first part" and out["title"] == "上一张"
    assert out["repo"] == REPO and out["base_ref"] == BASE and out["push"] == "1"
    assert out["continued_from"] is None and out["require_parent_delivery"] in (None, 0)
    # A second click while the rerun is open returns the same order.
    again = c.post(f"/v1/tasks/{child}/rerun-previous", headers=key)
    assert again.status_code == 200 and again.json()["id"] == new and again.json()["created"] is False
    got = lease(c, "two:w")
    assert got["id"] == new and got["base_ref"] == BASE
    data = slots(c, {"Authorization": "Bearer admin-cq-synthetic"})
    # The blocked child is still actionable; the rerun is running.
    assert data["blocked_previous"] == 1
    assert data["blocked_previous_tasks"][0]["id"] == child


def test_rerun_previous_requires_an_ended_previous(rt):
    s, c, key = rt
    root = coding_root(c, key)
    assert lease(c, W)["id"] == root
    child = submit(c, key, continue_from=root, task_type="coding", prompt="second", require_parent_delivery=True)
    r = c.post(f"/v1/tasks/{child}/rerun-previous", headers=key)
    assert r.status_code == 409 and r.json()["error_code"] == "PREVIOUS_RUNNING"
