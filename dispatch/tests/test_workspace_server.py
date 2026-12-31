"""ROAN IDE local projects, scheduler side: submission, who may see what, dispatch, results and continuation."""
import hashlib

import httpx
import pytest
from test_task_result_usage import ADMIN, ONE, TWO, WORKER, runtime  # noqa: F401
from workspace_kit import (FEATURES, HEAD, NEW, complete, field, key, lease_of, poll, register, report, send, setup,
                           submit, upload, view)


def test_support_says_why_and_the_limit(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c, capable=False)
    r = c.get("/v1/me/workspace?project=demo", headers=owner).json()
    assert (r["version"], r["available"], r["reason"]) == (1, False, "WORKSPACE_UNSUPPORTED") and "工位" in r["reason_text"]
    assert r["max_bytes"] == s.attach_settings()["max_bytes"]
    register(c)
    assert c.get("/v1/me/workspace?project=demo", headers=owner).json()["available"] is True


def test_too_large_names_both_sizes(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    limit = s.attach_settings()["max_bytes"]
    r = c.post("/v1/attachments", headers=owner, json=dict(name="w.bundle", size=limit * 2, sha256="a" * 64,
                                                           mime="application/x-git-bundle"))
    told = r.json()
    assert r.status_code == 413 and told["error_code"] == "TOO_LARGE" and told["max_bytes"] == limit
    assert told["size"] == limit * 2 and str(s.attach_settings()["max_mb"]) in told["error_msg"]


def test_project_repository_is_not_applied(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c, default_repo="owner/repo", default_base_ref="release", default_push=True)
    aid = upload(c, owner)["id"]
    tid = submit(c, owner, field(aid))["id"]
    t = s.db.one("SELECT * FROM tasks WHERE id=?", tid)
    assert t["task_type"] == "coding" and not t["repo"] and not t["push"] and not t["base_ref"]
    task = poll(c)
    assert task["id"] == tid and not task.get("repo") and not task.get("attachments")
    assert "workspace_spec" not in task and "workspace_result" not in task
    w = task["workspace"]
    assert w["base"] == HEAD and w["branch"] == "main" and w["repo"] is None
    assert [(f["id"], f["ref"], f["commit"]) for f in w["files"]] == [(aid, "refs/roan/workspace", HEAD)]
    assert w["files"][0]["url"].startswith("http")


@pytest.mark.parametrize("change", [{"head": "abc"}, {"head": "A" * 40}, {"branch": "../x"}, {"branch": "-x"},
                                    {"attachment_id": "../../etc"}, {"extra": 1}, {"repo": 5}])
def test_bad_fields(runtime, change):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    aid = upload(c, owner)["id"]
    assert submit(c, owner, field(aid) | change, 400)["error_code"] == "BAD_WORKSPACE"
    assert s.db.one("SELECT COUNT(*) n FROM tasks")["n"] == 0


@pytest.mark.parametrize("extra", [{"repo": "o/r"}, {"push": True}, {"base_ref": "main"}, {"session_key": "k"},
                                   {"output_refs": [{"task_id": "t_" + "0" * 16, "attachment_id": "a_" + "0" * 16}]}, {"task_type": "design"},
                                   {"checkout_only": ["src"]}])
def test_conflicting_fields(runtime, extra):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    assert submit(c, owner, field(upload(c, owner)["id"]), 400, **extra)["error_code"] == "BAD_WORKSPACE"


def test_not_together_with_a_local_snapshot(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    submit(c, owner, field(upload(c, owner)["id"]), 400, local_snapshot=True)


def test_repo_with_a_password_is_refused(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    r = submit(c, owner, field(upload(c, owner)["id"], repo="https://u:ghp_secret@github.com/o/r"), 400)
    assert "ghp_secret" not in str(r)


def test_only_the_uploader_can_use_or_see_it(runtime):
    s, c, _ = runtime
    owner, peer = setup(s, c)
    aid = upload(c, owner)["id"]
    r = c.post("/v1/tasks", headers=peer, json=dict(prompt="x", project="demo", workspace=field(aid)))
    assert r.status_code in (400, 403, 404), r.text
    tid = submit(c, owner, field(aid))["id"]
    # one bundle, one task
    assert c.post("/v1/tasks", headers=owner, json=dict(prompt="x", project="demo", workspace=field(aid))).is_error
    task = poll(c)
    out = send(c, task)
    report(c, task, "delivered", attachment_id=out, head=NEW, files=2, insertions=3, deletions=1)
    assert view(c, owner, tid)["workspace"]["state"] is None        # still running
    complete(c, task)
    seen = view(c, owner, tid)
    w = seen["workspace"]
    assert (w["state"], w["attachment_id"], w["base"], w["head"]) == ("delivered", out, HEAD, NEW)
    assert (w["files"], w["insertions"], w["deletions"], w["error"]) == (2, 3, 1, None)
    assert out not in str(seen.get("outputs")) and aid not in str(seen.get("attachments"))
    r = c.get(w["download_path"], headers=owner, follow_redirects=False)
    assert r.status_code < 400, r.text
    for other in (peer, ADMIN):
        assert c.get(w["download_path"], headers=other, follow_redirects=False).status_code == 404
        hidden = c.get(f"/v1/tasks/{tid}", headers=other)
        assert out not in hidden.text and aid not in hidden.text


def test_idempotency_key_names_one_project_state(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    a = upload(c, owner)["id"]
    first = submit(c, owner, field(a), idempotency_key="k1")
    assert submit(c, owner, field(a), idempotency_key="k1")["id"] == first["id"]
    b = upload(c, owner)["id"]
    assert submit(c, owner, field(b), 409, idempotency_key="k1")["error_code"] == "IDEMPOTENCY_KEY_TAKEN"


def test_old_workers_never_get_it(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c, capable=False)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    assert poll(c, ONE, ["attachments"]) is None and poll(c, TWO, ["attachments"]) is None
    waiting = view(c, owner, tid)
    assert waiting["queue_reason"] == "workspace_unsupported" and "本地项目" in waiting["queue_reason_text"]
    register(c)
    assert poll(c, ONE, ["attachments"]) is None
    assert poll(c)["id"] == tid


def test_a_lost_lease_answer_is_given_again_with_links(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    first = poll(c, request_id="c" * 32)
    assert first["id"] == tid
    kept = " ".join(str(dict(r)) for r in s.db.all("SELECT * FROM lease_replies"))
    assert "Signature" not in kept and "http" not in kept.split("workspace", 1)[1][:400]
    assert poll(c, features=["attachments"], request_id="c" * 32) is None
    assert poll(c, request_id="c" * 32)["workspace"]["files"][0]["url"].startswith("http")


def test_reports_are_checked(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    task = poll(c)
    out = send(c, task)
    good = dict(attachment_id=out, head=NEW)
    report(c, task, "delivered", expect=409, attachment_id="a_" + "0" * 16, head=NEW)
    report(c, task, "delivered", expect=400, attachment_id=out, head=HEAD)
    stale = dict(task, attempt=task["attempt"] + 1)
    report(c, stale, "delivered", expect=409, **good)
    assert send(c, task) == out         # same bytes, same file
    report(c, task, "delivered", **good)
    complete(c, task, "failed", error_code="TIMEOUT", error_msg="x")
    report(c, task, "delivered", **good)
    report(c, task, "unchanged", expect=409)
    seen = view(c, owner, tid)
    assert seen["status"] == "failed" and seen["workspace"]["state"] == "delivered"


def test_a_turn_that_ends_without_a_report_has_failed(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    complete(c, poll(c), "failed", error_code="WORKSPACE_INVALID", error_msg="本地项目文件损坏")
    w = view(c, owner, tid)["workspace"]
    assert w["state"] == "failed" and w["error"] and w["attachment_id"] is None and w["base"] == HEAD


def test_cancelled_turn_can_still_report_then_the_next_one_starts(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    task = poll(c)
    assert c.post(f"/v1/tasks/{tid}/cancel", headers=owner).is_success
    assert view(c, owner, tid)["workspace"]["state"] is None
    child = submit(c, owner, continue_from=tid)["id"]
    assert poll(c) is None
    out = send(c, task)
    report(c, task, "delivered", attachment_id=out, head=NEW)
    assert view(c, owner, tid)["workspace"]["state"] == "delivered"
    nxt = poll(c)
    assert nxt["id"] == child and nxt["workspace"]["base"] == NEW


def test_cancelled_before_start_is_unchanged(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    assert c.post(f"/v1/tasks/{tid}/cancel", headers=owner).is_success
    assert view(c, owner, tid)["workspace"]["state"] == "unchanged"


def test_continue_without_and_with_a_new_workspace(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    a = upload(c, owner)["id"]
    first = submit(c, owner, field(a))["id"]
    task = poll(c)
    out = send(c, task)
    report(c, task, "delivered", attachment_id=out, head=NEW)
    complete(c, task)
    second = submit(c, owner, continue_from=first)["id"]
    task = poll(c)
    assert task["id"] == second and not task.get("repo")
    assert task["workspace"]["base"] == NEW
    assert [(f["id"], f["commit"], f["ref"]) for f in task["workspace"]["files"]] == [
        (a, HEAD, "refs/roan/workspace"), (out, NEW, "refs/roan/result")]
    report(c, task, "unchanged")
    complete(c, task)
    w = view(c, owner, second)["workspace"]
    assert (w["state"], w["base"], w["head"], w["attachment_id"]) == ("unchanged", NEW, NEW, None)
    b = upload(c, owner, b"newer")["id"]
    third = submit(c, owner, field(b, "3" * 40, "dev"), continue_from=second)["id"]
    task = poll(c)
    assert task["id"] == third and task["session_key"] and task["workspace"]["base"] == "3" * 40
    assert [f["id"] for f in task["workspace"]["files"]] == [b] and task["workspace"]["branch"] == "dev"


def test_expired_project_files(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    a = upload(c, owner)["id"]
    first = submit(c, owner, field(a))["id"]
    task = poll(c)
    report(c, task, "unchanged")
    complete(c, task)
    s.db.run("UPDATE attachments SET expires_at=? WHERE id=?", s.now(-5), a)
    second = submit(c, owner, continue_from=first)["id"]
    assert poll(c) is None
    t = view(c, owner, second)
    assert t["status"] == "failed" and t["error_code"] == "WORKSPACE_EXPIRED" and t["workspace"]["state"] == "failed"


def test_retry_goes_on_from_what_came_back(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    task = poll(c)
    out = send(c, task)
    report(c, task, "delivered", attachment_id=out, head=NEW)
    s.db.run("UPDATE tasks SET status='queued',worker_id=NULL,leased_at=NULL WHERE id=?", tid)
    again = poll(c)
    assert again["id"] == tid and again["workspace"]["base"] == HEAD
    assert again["workspace"]["partial"]["id"] == out and again["workspace"]["partial"]["commit"] == NEW


def test_append_keeps_the_workspace_and_a_new_one_is_a_new_turn(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    poll(c)
    before = s.db.one("SELECT workspace_spec FROM tasks WHERE id=?", tid)["workspace_spec"]
    submit(c, owner, continue_from=tid, append_if_active=True, prompt="再加一关")
    assert s.db.one("SELECT workspace_spec FROM tasks WHERE id=?", tid)["workspace_spec"] == before
    r = submit(c, owner, field(upload(c, owner)["id"]), continue_from=tid, append_if_active=True, prompt="换了代码")
    assert r["id"] != tid and r["workspace"]["base"] == HEAD
    assert "workspace_v1" not in s.db.one("SELECT prompt FROM tasks WHERE id=?", tid)["prompt"]


def test_switch_type_is_refused(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    r = c.post(f"/v1/tasks/{tid}/switch-type", headers=owner, json={"task_type": "design"})
    assert r.status_code == 400 and r.json()["error_code"] == "BAD_WORKSPACE"


def test_deleting_the_task_deletes_both_bundles(runtime):
    s, c, _ = runtime
    owner, _ = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    task = poll(c)
    report(c, task, "delivered", attachment_id=send(c, task), head=NEW)
    complete(c, task)
    r = c.delete(f"/v1/tasks/{tid}", headers=ADMIN)
    if r.status_code == 405:
        pytest.skip("no delete route")
    assert r.is_success, r.text
    left = s.db.all("SELECT * FROM attachments WHERE task_id=? AND status='ready' AND expires_at>?", tid, s.now())
    assert not left


def test_files_rescued_at_cleanup_stay_private(runtime):
    s, c, fake = runtime
    owner, peer = setup(s, c)
    tid = submit(c, owner, field(upload(c, owner)["id"]))["id"]
    task = poll(c)
    report(c, task, "failed", error="改动没能带回。")
    complete(c, task)
    data = b"left over"
    body = dict(worker_id=TWO, name=f"未推送改动-{tid}.bundle", size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                mime="application/octet-stream")
    r = c.post(f"/w/tasks/{tid}/rescue", headers=WORKER, json=body)
    assert r.is_success, r.text
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data, headers=a["upload"]["headers"]).is_success
    r = c.post(f"/w/tasks/{tid}/rescue/{a['id']}/complete", headers=WORKER, json=dict(worker_id=TWO))
    assert r.is_success and r.json()["status"] == "ready", r.text
    assert c.post(f"/w/tasks/{tid}/rescue", headers=WORKER, json=body).json()["id"] == a["id"]     # kept once
    assert "未推送改动" not in c.get(f"/v1/tasks/{tid}", headers=peer).text
    assert not view(c, owner, tid).get("outputs")
