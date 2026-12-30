"""Recovery hints on authenticated run detail. Isolated ASGI, synthetic leases and storage."""
import json
from types import SimpleNamespace

import pytest

from test_task_append import ADMIN, WORKER, claim, login, new_key, result, rt, status, submit  # noqa: F401


def report(c, task, action, **data):
    owner = dict(worker_id="one:w", attempt=task["attempt"], leased_at=task["leased_at"])
    r = c.post(f"/w/tasks/{task['id']}/{action}", headers=WORKER, json=owner | data)
    assert r.is_success, r.text


def test_same_display_name_rename_and_success(rt):
    s, c, _ = rt
    owner = login(s, c, "first@example.org")
    other = login(s, c, "second@example.org")
    admin = login(s, c, "admin@example.org", role="admin")
    for user in (owner, other, admin):
        assert c.post("/v1/me/profile", headers=user, json={"name": "Sam"}).is_success
    tid = submit(c, owner)["id"]
    task = claim(c, tid)
    report(c, task, "complete", status="succeeded", result={"final_text": "previous summary"})
    assert c.post("/v1/me/profile", headers=owner, json={"name": "Renamed"}).is_success
    detail = status(c, owner, tid)
    assert detail["submitter"] == "Sam" and detail["result"]["final_text"] == "previous summary"
    assert detail["recovery_scope"] == {"own": True, "input_count": 0, "prep_failed": False}
    for viewer in (other, admin, ADMIN):
        assert "recovery_scope" not in status(c, viewer, tid)
    assert "recovery_scope" not in s.op_status(tid)  # internal read, no authenticated principal
    assert c.get(f"/v1/tasks/{tid}").status_code == 401
    assert "recovery_scope" not in result(c, owner, tid)
    assert "recovery_scope" not in c.get("/v1/tasks", headers=owner).text


def test_site_instance_and_current_project_access(rt, monkeypatch):
    s, c, _ = rt
    email = "sender@example.org"
    owner = login(s, c, email)
    tid = submit(c, owner)["id"]
    assert status(c, owner, tid)["recovery_scope"]["own"] is True
    with monkeypatch.context() as patch:
        patch.setattr(s, "project", lambda: "another-site")
        assert c.get(f"/v1/tasks/{tid}", headers=owner).status_code == 401
    assert c.patch(f"/v1/members/{email}", headers=ADMIN, json={"projects": []}).is_success
    assert c.get(f"/v1/tasks/{tid}", headers=owner).status_code == 404
    assert c.delete(f"/v1/members/{email}", headers=ADMIN).is_success
    replacement = login(s, c, email)
    assert "recovery_scope" not in status(c, replacement, tid)


def test_dispatch_principal_and_legacy_task(rt):
    s, c, _ = rt
    owner = login(s, c, "sender@example.org")
    key = c.post("/v1/me/key", headers=owner, json={"project": "default"}).json()["key"]
    client = {"Authorization": "Bearer " + key}
    tid = submit(c, client)["id"]
    assert status(c, client, tid)["recovery_scope"]["own"] is True
    assert "recovery_scope" not in status(c, owner, tid)
    kid = s.get_task(tid)["client_key_id"]
    s.db.run("INSERT INTO dispatcher_scopes(client_id,updated_at,updated_by) VALUES(?,?,?)", kid, s.now(), "test")
    assert c.get(f"/v1/tasks/{tid}", headers=client).status_code == 403
    # Old rows with just a display name cannot be attributed to a member or the admin key.
    s.db.run("UPDATE tasks SET client_key_id=NULL, submitter_email=NULL, submitter_member_id=NULL WHERE id=?", tid)
    for viewer in (owner, ADMIN):
        assert "recovery_scope" not in status(c, viewer, tid)
    ticket = submit(c, owner, kind="inbox", target="desk")["id"]
    assert "recovery_scope" not in status(c, owner, ticket)


def test_expired_frozen_selection_excludes_append_and_unselected(rt, monkeypatch):
    s, c, _ = rt
    _, key = new_key(c)
    store = SimpleNamespace(presign=lambda *args: "https://example.invalid", head_size=lambda _: 3)
    monkeypatch.setattr(s, "storage", lambda: store)
    monkeypatch.setattr(s, "attachment_key", lambda *parts: "/".join(parts))
    assert c.post("/w/register", headers=WORKER, json=dict(host="one", name="w", adapters=["codex"],
                  features=["attachments", "task_append_v2", "prep"])).is_success

    def upload(name, draft=None):
        a = c.post("/v1/attachments", headers=key, json=dict(
            name=name, size=3, sha256="a" * 64, draft_id=draft)).json()
        assert c.post(f"/v1/attachments/{a['id']}/complete", headers=key).is_success
        return a

    initial = upload("removed-private.txt")
    upload("not-selected.txt", initial["task_id"])
    tid = submit(c, key, attachments=[initial["id"]])["id"]
    extra = upload("supplement.txt")
    added = submit(c, key, continue_from=tid, append_if_active=True, attachments=[extra["id"]])
    assert added["appended"] and added["id"] == tid
    task = claim(c, tid)
    report(c, task, "events", events=[
        dict(kind="prep", payload={"stage": "云空间取回", "error": "CLOUD_RESTORE_FAILED"}),
        dict(kind="prep_timing", payload={"steps_ms": {"云空间取回": 20}, "launched": False}),
    ])
    report(c, task, "complete", status="failed", error_code="CLOUD_RESTORE_FAILED")
    s.db.run("UPDATE attachments SET status='deleted', expires_at=?, deleted_at=? WHERE id=?",
             s.now(-60), s.now(), initial["id"])
    detail = status(c, key, tid)
    assert detail["attachments"] == [] and "removed-private.txt" not in json.dumps(detail)
    assert detail["additions"][0]["attachments"][0]["id"] == extra["id"]
    assert detail["recovery_scope"] == {"own": True, "input_count": 1, "prep_failed": True}
    assert "recovery_scope" not in status(c, ADMIN, tid)
    s.db.run("DELETE FROM attachments WHERE id=?", initial["id"])
    assert status(c, key, tid)["recovery_scope"]["input_count"] == 1
    # Without the frozen selection, the remaining file is not evidence of what was sent.
    s.db.run("DELETE FROM meta WHERE key=?", "wb-sel:" + tid)
    assert status(c, key, tid)["recovery_scope"]["input_count"] is None


def test_missing_submission_history_cannot_prove_zero(rt):
    s, c, _ = rt
    _, key = new_key(c)
    tid = submit(c, key)["id"]
    for value in (False, -1, "0", None):
        s.db.run("UPDATE events SET payload=? WHERE task_id=? AND kind='queued'",
                 json.dumps({"attachments": value}), tid)
        assert status(c, key, tid)["recovery_scope"]["input_count"] is None
    s.db.run("DELETE FROM events WHERE task_id=? AND kind='queued'", tid)
    assert status(c, key, tid)["recovery_scope"]["input_count"] is None
    assert s.chosen_inputs(tid) == set()  # lease behavior unchanged
    assert c.post(f"/v1/tasks/{tid}/cancel", headers=key).is_success
    for broken in ("null", "{}", "[false]", "["):
        s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", "wb-sel:" + tid, broken)
        assert status(c, key, tid)["recovery_scope"]["input_count"] is None


@pytest.mark.parametrize("case", [
    "before_launch", "old_worker", "missing_flag", "not_boolean", "unrelated_error",
    "launched", "started", "stdout", "commit", "push", "dirty", "done", "stale_timing",
    "native_session", "launch_step", "launch_clock", "artifact", "contradictory_timing",
])
def test_restore_failure_needs_system_evidence(rt, case):
    s, c, _ = rt
    _, key = new_key(c)
    tid = submit(c, key, prompt="云空间取回失败 CLOUD_RESTORE_FAILED")["id"]
    task = claim(c, tid)
    code = "AGENT_FAILED" if case == "unrelated_error" else "CLOUD_RESTORE_FAILED"
    events = [dict(kind="prep", payload={"stage": "云空间取回", "error": code})]
    if case in ("started", "stdout", "commit", "push"):
        events.append(dict(kind=case, payload={"text": "worked", "commit_sha": "a" * 40}))
    if case == "contradictory_timing":
        events.append(dict(kind="prep_timing", payload={"launched": True, "steps_ms": {}}))
    if case != "old_worker":
        timing = {"launched": case == "launched", "steps_ms": {"云空间取回": 20}, "total_ms": 20}
        if case == "missing_flag":
            timing.pop("launched")
        if case == "not_boolean":
            timing["launched"] = 0
        if case == "launch_step":
            timing["steps_ms"]["启动执行器"] = 1
        events.append(dict(kind="prep_timing", payload=timing))
    report(c, task, "events", events=events)
    if case == "launch_clock":
        s.db.run("INSERT INTO stall_watch(task_id, attempt, leased_at, launch_at) VALUES(?,?,?,?)",
                 tid, task["attempt"], task["leased_at"], s.now())
    if case == "artifact":
        s.db.run("UPDATE tasks SET last_artifact_at=? WHERE id=?", s.now(), tid)
    if case == "stale_timing":
        s.unlease(tid, "one:w")
        task = claim(c, tid)
    report(c, task, "complete", status="failed", error_code=code,
           error_msg="云空间取回失败：等待前序归档整份发布超时（CLOUD_SNAPSHOT_PENDING）",
           result={"dirty_checkout": True} if case == "dirty" else None,
           native_session_id="synthetic-session" if case == "native_session" else None,
           agent_done_ago_s=1 if case == "done" else None)
    detail = status(c, key, tid)
    assert detail["started_at"]  # set at lease time, even when the executor never ran
    assert detail["recovery_scope"] == {"own": True, "input_count": 0, "prep_failed": case == "before_launch"}
