"""Integration boundaries shared by local projects and ordinary scheduler paths."""

import pytest
from test_local_project_turns import CAPS, first, finish, setup, submit, upload
from test_local_snapshot_api import SETTINGS, poll
from test_task_result_usage import ADMIN, TWO, WORKER, runtime  # noqa: F401


def test_legacy_poll_cannot_claim_or_replay_local_files(runtime, monkeypatch):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    task = submit(c, owner, first(c, owner))
    request = dict(worker_id=TWO, request_id="c" * 32)

    def take(**fields):
        result = c.post("/w/lease?wait=0", headers=WORKER, json=request | fields)
        assert result.is_success, result.text
        return result.json()["task"]

    assert take() is None
    original = take(features=CAPS)
    assert original["id"] == task["id"]
    with monkeypatch.context() as patch:
        patch.setattr(s, "attach_view", lambda *args: pytest.fail("must not sign a local file"))
        assert take() is None
        assert take(features=CAPS[1:]) is None
        assert take(features=["attachments"]) is None
    assert take(features=CAPS)["id"] == task["id"]


def test_disabled_after_first_turn_cannot_resume_or_switch_type(runtime, monkeypatch):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    original = submit(c, owner, first(c, owner))
    finish(c, poll(c, TWO, CAPS), TWO, "a", "x=2")
    bundle = s.db.one("SELECT id FROM attachments WHERE task_id=? AND role='output'", original["id"])
    ref = dict(task_id=original["id"], attachment_id=bundle["id"])
    copied = c.post("/v1/tasks", headers=owner,
                    json=dict(project="demo", prompt="reuse", output_refs=[ref]))
    assert copied.status_code == 404 and copied.json()["error_code"] == "OUTPUT_REF_UNAVAILABLE"
    draft = upload(c, owner, "b", "x=2", "demo")
    off = c.put(SETTINGS, headers=ADMIN, json=dict(enabled=False, projects=[]))
    assert off.is_success
    monkeypatch.setattr(s, "storage", lambda: pytest.fail("closed intake touched storage"))
    next_turn = dict(binding=original["binding"], version=original["version"], project="demo",
                     prompt="continue", idempotency_key="after-disable", attachment_id=draft)
    assert submit(c, owner, next_turn, 403)["error_code"] == "LOCAL_SNAPSHOT_DISABLED"
    switched = c.post(f"/v1/tasks/{original['id']}/switch-type", headers=owner, json={"task_type": "design"})
    assert switched.status_code == 400
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 1


def test_alerts_slow_orders_and_retry_directories_are_private(runtime):
    s, c, _ = runtime
    owner, peer = setup(s, c)
    task = submit(c, owner, first(c, owner))
    tid = task["id"]
    s.db.run("UPDATE tasks SET created_at=?,queued_at=NULL WHERE id=?", s.now(-30), tid)
    s.db.run("""INSERT INTO lease_watch SELECT id,created_at,created_at,'no_poll','waiting',2,1
                FROM tasks WHERE id=?""", tid)
    assert c.get("/v1/slots", headers=owner).json()["lease_attention"][0]["id"] == tid
    for headers in (peer, ADMIN):
        slots = c.get("/v1/slots", headers=headers)
        assert slots.is_success and tid not in slots.text and "first instruction" not in slots.text
    assert poll(c, TWO, CAPS)["id"] == tid
    top = [dict(name=tid + "-retry-2", bytes=17, modified=1)]
    s.storage_stats.record(s.db, "two", dict(status="ok", shared=0, projects={"demo": dict(bytes=17, top=top)}), s.now())
    for url in ("/v1/stats", "/v1/storage"):
        assert tid in c.get(url, headers=owner).text
        for headers in (peer, ADMIN):
            response = c.get(url, headers=headers)
            assert response.is_success and tid not in response.text
