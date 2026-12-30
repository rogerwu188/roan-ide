"""Temporary SQLite and synthetic worker protocol, no live services."""
import json

import pytest

from test_cont_quota_acceptance import BASE, REPO, WORKER, lease, rt, submit, task

A, B, C = (x * 40 for x in "abc")
W = "one:w"


def finish(c, tid, base, head, **extra):
    result = dict(base_commit=base, commit_sha=head,
                  push=dict(branch="ar/" + tid, pushed=True, commit_sha=head))
    result.update(extra)
    return c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=W, status="succeeded", result=result, native_session_id="synthetic"))


def test_chain(rt):
    s, c, key = rt
    root = submit(c, key, repo=REPO, base_ref=BASE, push=True, task_type="coding", prompt="1")
    assert lease(c, W)["id"] == root
    assert finish(c, root, A, B).is_success
    assert task(c, key, root)["status"] == "succeeded"
    child = submit(c, key, continue_from=root, task_type="coding", prompt="2")
    assert B in lease(c, W)["inherited_commits"]
    assert finish(c, child, A, B).is_success
    assert task(c, key, child)["error_code"] == "DELIVERY_NO_CHANGES"
    assert finish(c, child, A, C).status_code == 409
    opts = dict(continue_from=child, task_type="coding", prompt="3", idempotency_key="unique")
    last = submit(c, key, **opts)
    assert submit(c, key, **opts) == last
    assert task(c, key, last)["queue_reason"] == "awaiting_lease"
    got = lease(c, "two:w")
    assert got["id"] == last and got["base_ref"] == B and got["require_changes"]
    assert not got["native_session_id"] and "未交付代码" in got["prompt"]


@pytest.mark.parametrize("options,extra,code", [
    ({}, {"push": {"pushed": False}}, "DELIVERY_PUSH_FAILED"),
    ({}, {"push": None}, "DELIVERY_EVIDENCE_MISSING"),
    ({}, {"code_changed": False}, "DELIVERY_NO_CHANGES"),
    ({"require_changes": False}, {"push": None}, None),
    ({"task_type": "other"}, {"push": None}, None),
    ({"task_type": None}, {"push": None}, None),
])
def test_policy(rt, options, extra, code):
    s, c, key = rt
    args = dict(repo=REPO, base_ref=BASE, push=True, task_type="coding", prompt="review") | options
    tid = submit(c, key, **args)
    assert lease(c, W)["id"] == tid
    assert finish(c, tid, A, B, **extra).is_success
    row = task(c, key, tid)
    assert row["status"] == ("failed" if code else "succeeded")
    assert row.get("error_code") == code


def checkpoint(s, c, tid):
    got = lease(c, W)
    assert got["id"] == tid
    branch = "ar/" + "-".join(got["work_subdir"].split("/")[1:])
    assert branch == f"ar/{got['project']}-{tid}"
    proof = dict(pushed=True, commit_sha=B, branch=branch)
    events = [dict(kind="started", payload=dict(repo={"commit": A}, branch=branch)),
              dict(kind="push", payload=proof)]
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=W, events=events)).is_success
    stop = dict(reason="QUOTA", detail="synthetic", published=True, worker_id=W, commit_sha=B)
    s.code_delivery.record_checkpoint(s.db, s.get_task(tid), stop,
                                      dict(code_changed=True, base_commit=A, commit_sha=B, push=proof))
    s.db.run("UPDATE tasks SET stops=?, status='queued', worker_id=NULL WHERE id=?", json.dumps([stop]), tid)
    return branch


def test_recovered(rt):
    s, c, key = rt
    tid = submit(c, key, repo=REPO, base_ref=BASE, push=True, task_type="coding", prompt="1")
    branch = checkpoint(s, c, tid)
    assert lease(c, W)["base_ref"] == B
    assert finish(c, tid, B, B, push={"pushed": False, "branch": branch, "reason": "no new commits"}).is_success
    assert task(c, key, tid)["status"] == "succeeded"
    assert s.continuation.published(s, s.get_task(tid)) == {"branch": branch, "commit_sha": B}


def legacy_chain(rt):
    s, c, key = rt
    tid = submit(c, key, repo=REPO, base_ref=BASE, push=True, task_type="coding", prompt="1")
    assert lease(c, W)["id"] == tid
    events = [dict(kind="started", payload={"repo": {"commit": A}}),
              dict(kind="push", payload=dict(branch="ar/" + tid, pushed=True, commit_sha=B))]
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=W, events=events)).is_success
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=W, status="succeeded", result={"commit_sha": B})).is_success
    assert task(c, key, tid)["status"] == "succeeded"
    child = submit(c, key, continue_from=tid, task_type="coding", prompt="2")
    assert lease(c, W)["id"] == child
    assert finish(c, child, B, A).is_success
    assert task(c, key, child)["error_code"] == "DELIVERY_NO_CHANGES"
    # Simulate an older server that recorded success for a turn that only pushed the original base.
    s.db.run("UPDATE tasks SET status='succeeded',require_changes=NULL WHERE id=?", child)
    last = submit(c, key, continue_from=child, task_type="coding", prompt="3")
    assert task(c, key, last)["queue_reason"] == "awaiting_lease"
    got = lease(c, W)
    assert got["id"] == last and got["start_from"] == {"task": tid, "commit": B}
    assert s.get_task(child)["status"] == "succeeded"
    return child, last


def test_legacy_events_and_historical_parent(rt):
    legacy_chain(rt)


def test_only_merging_inputs(tmp_path, monkeypatch, rt):
    import subprocess
    from worker import prep

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("AGENT_RUNTIME_ENV_FILE", str(tmp_path / "none"))

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=tmp_path, text=True).strip()

    git("init", "-q", "-b", "base")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("switch", "-qc", "parent")
    (tmp_path / "parent").write_text("parent")
    git("add", "parent")
    git("commit", "-qm", "parent")
    parent = git("rev-parse", "HEAD")
    git("switch", "-q", "base")
    git("merge", "--no-ff", "-qm", "merge", "parent")
    merge = git("rev-parse", "HEAD")
    assert prep.code_changed(tmp_path, base, merge, [parent]) is False
    assert prep.code_changed(tmp_path, base, base, []) is False
    # The very same merge is a delivery when its side branch is new to the task.
    changed = prep.code_changed(tmp_path, base, merge, [])
    assert changed is True
    s, c, key = rt
    tid = submit(c, key, repo=REPO, base_ref=BASE, push=True, task_type="coding", prompt="merge")
    assert lease(c, W)["id"] == tid
    assert finish(c, tid, base, merge, code_changed=changed).is_success
    assert task(c, key, tid)["status"] == "succeeded"
    (tmp_path / "child").write_text("child")
    git("add", "child")
    git("commit", "-qm", "child")
    assert prep.code_changed(tmp_path, base, git("rev-parse", "HEAD"), [parent]) is True


@pytest.mark.parametrize("base,head,reason", [
    (A, A, "DELIVERY_NO_CHANGES"),
    (None, B, "DELIVERY_EVIDENCE_MISSING"),
    (A, B, "DELIVERY_PUSH_FAILED"),
])
def test_legacy_branch_receipt(rt, base, head, reason):
    s, c, key = rt
    tid = submit(c, key, repo=REPO, push=True, task_type="coding", prompt="1")
    assert lease(c, W)["id"] == tid
    branch = "ar/wrong" if reason == "DELIVERY_PUSH_FAILED" else "ar/" + tid
    proof = dict(branch=branch, pushed=True, commit_sha=head)
    assert finish(c, tid, base, head, push=proof).is_success
    row = task(c, key, tid)
    assert row["status"] == "failed" and row["error_code"] == reason
    assert s.receipts.history(s.db, tid)[-1]["error_code"] == reason


def test_repair_chain(rt):
    s, c, key = rt
    root = submit(c, key, prompt="1", repo=REPO, push=True, task_type="coding")
    assert lease(c, W)["id"] == root
    assert finish(c, root, A, A).is_success
    assert task(c, key, root)["status"] == "failed"
    parent = root
    for index, (start, end, expected) in enumerate([
            (B, C, "DELIVERY_EVIDENCE_MISSING"), (A, A, "DELIVERY_NO_CHANGES"),
            (A, B, "DELIVERY_PUSH_FAILED"), (A, C, None)]):
        args = dict(continue_from=parent, prompt="fix", base_ref=A, require_parent_delivery=False,
                    idempotency_key=f"repair-{index}")
        tid = submit(c, key, **args)
        assert submit(c, key, **args) == tid
        got = lease(c, W)
        assert got["id"] == tid and got["base_ref"] == A and got["require_changes"]
        branch = f"ar/{got['project']}-{tid}"
        assert finish(c, tid, start, end, branch=branch,
                      push=dict(pushed=index != 2, branch=branch, commit_sha=end)).is_success
        row = task(c, key, tid)
        assert row.get("error_code") == expected
        assert row["status"] == ("failed" if expected else "succeeded")
        parent = tid
    review = submit(c, key, prompt="review", continue_from=parent, require_changes=False,
                    require_parent_delivery=True)
    assert lease(c, W)["id"] == review
    assert finish(c, review, C, C, push=None).is_success
    assert task(c, key, review)["status"] == "succeeded"
    follow = submit(c, key, prompt="review", continue_from=review)
    assert "require_changes" not in lease(c, W)
    assert finish(c, follow, C, C, push=None).is_success
    assert task(c, key, follow)["status"] == "succeeded"


@pytest.mark.parametrize("bad", ["legacy", "branch", "base", "missing_push", "conflict", "malformed", "events"])
def test_bad_checkpoint(rt, bad):
    s, c, key = rt
    tid = submit(c, key, repo=REPO, push=True, task_type="coding", prompt="1")
    branch = checkpoint(s, c, tid)
    cp = json.loads(s.get_task(tid)["stops"])[0]
    if bad == "legacy":
        cp.pop("code_changed")
        cp.pop("published_branch")
    if bad == "branch":
        cp["published_branch"] = "ar/wrong"
    if bad == "base":
        cp["base_commit"] = C
    if bad == "missing_push":
        s.db.run("DELETE FROM events WHERE task_id=? AND kind='push'", tid)
    s.db.run("UPDATE tasks SET stops=? WHERE id=?", json.dumps([cp]), tid)
    assert lease(c, W)["base_ref"] == B
    proof = dict(pushed=False, branch=branch, reason="no new commits")
    if bad == "events":
        s.db.event(tid, "push", {"pushed": False, "error": "PUSH_FAILED", "branch": branch})
        s.db.event(tid, "push", proof)
    if bad == "conflict":
        proof["branch"] = "ar/wrong"
    assert finish(c, tid, B, B, push=[] if bad == "malformed" else proof).is_success
    assert task(c, key, tid)["status"] == "failed"


def test_cancelled_repair(rt):
    s, c, key = rt
    root = submit(c, key, prompt="1", repo=REPO, push=True, task_type="coding")
    s.db.run("UPDATE tasks SET status='cancelled',finished_at=? WHERE id=?", s.now(), root)
    repair = submit(c, key, prompt="fix", continue_from=root, base_ref=A)
    assert lease(c, W)["id"] == repair
    assert finish(c, repair, A, B).is_success
    assert task(c, key, repair)["status"] == "succeeded"


def test_interrupted_delivery_handoff(rt):
    s, c, key = rt
    tid = submit(c, key, prompt="1", repo=REPO, push=True, task_type="coding")
    got = lease(c, W)
    branch = "ar/" + "-".join(got["work_subdir"].split("/")[1:])
    proof = dict(pushed=True, commit_sha=B, branch=branch)
    events = [dict(kind="started", payload=dict(repo={"commit": A}, branch=branch)),
              dict(kind="push", payload=proof)]
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=W, events=events)).is_success
    result = dict(branch=branch, base_commit=A, commit_sha=B, push=proof, code_changed=True)
    response = c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=W, status="failed", error_code="AGENT_SIGTERM", result=result))
    assert response.json()["status"] == "queued"
    retry = lease(c, "two:w")
    assert retry["id"] == tid and retry["base_ref"] == B
    noop = dict(branch=branch, pushed=False, reason="no new commits")
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id="two:w", status="succeeded", result=dict(branch=branch, commit_sha=B,
        base_commit=B, code_changed=False, push=noop))).is_success
    assert task(c, key, tid)["status"] == "succeeded"
    child = submit(c, key, prompt="2", continue_from=tid, require_parent_delivery=True)
    turn = lease(c, "two:w")
    assert turn["id"] == child and B in turn["inherited_commits"] and branch in turn["prompt"]


def test_legacy_policy_and_required_review(rt):
    s, c, key = rt
    tid = submit(c, key, prompt="1", repo=REPO, push=True, task_type="coding")
    s.db.run("UPDATE tasks SET require_changes=NULL,require_parent_delivery=NULL WHERE id=?", tid)
    assert "require_changes" not in lease(c, W)
    assert finish(c, tid, A, A, push=None).is_success
    assert task(c, key, tid)["status"] == "succeeded"
    child = submit(c, key, prompt="2", continue_from=tid, require_parent_delivery=True,
                   require_changes=False, push=False, base_ref=B)
    assert task(c, key, child)["queue_reason"] == "parent_not_delivered"
    assert not lease(c, W)
    assert task(c, key, tid)["status"] == "succeeded"


def test_repair_requires_explicit_base_and_serializes(rt):
    s, c, key = rt
    root = submit(c, key, prompt="1", repo=REPO, push=True, base_ref=A, task_type="coding")
    assert lease(c, W)["id"] == root
    args = dict(continue_from=root, prompt="2", require_parent_delivery=False)
    for bad in (None, BASE, "0"*40, A[:12]):
        response = c.post("/v1/tasks", headers=key, json=dict(args, base_ref=bad))
        assert response.status_code == 400 and "RECOVERY_BASE_REQUIRED" in response.text
    child = submit(c, key, **args, base_ref=B)
    assert not lease(c, "two:w")
    assert s.get_task(root)["status"] == "leased"
    assert finish(c, root, A, A).is_success
    assert lease(c, W)["id"] == child
    assert finish(c, child, B, C).is_success
    assert task(c, key, child)["status"] == "succeeded"


@pytest.mark.parametrize("replay", ["rebase", "cherry-pick"])
def test_replayed_parent_differs_from_actual_base(tmp_path, monkeypatch, rt, replay):
    """The new commit has the parent's tree, but differs from this turn's checkout."""
    import subprocess
    from worker import prep

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=tmp_path, text=True).strip()

    git("init", "-q", "-b", "release")
    git("commit", "--allow-empty", "-qm", "start")
    start = prep.head(tmp_path)
    git("switch", "-qc", "parent")
    (tmp_path / "fix").write_text("fix")
    git("add", "fix")
    git("commit", "-qm", "parent fix")
    parent = prep.head(tmp_path)
    git("switch", "-q", "release")
    git("commit", "--allow-empty", "-qm", "new baseline")
    base = prep.head(tmp_path)
    if replay == "rebase":
        git("rebase", "-q", "release", "parent")
    else:
        git("cherry-pick", parent)
    head = prep.head(tmp_path)
    assert head != parent and git("diff", parent, head) == ""

    _, c, key = rt
    root = submit(c, key, repo=REPO, base_ref=start, push=True, task_type="coding", prompt="fix")
    assert lease(c, W)["id"] == root
    assert finish(c, root, start, parent, code_changed=True).is_success
    child = submit(c, key, continue_from=root, base_ref=base, prompt="replay")
    turn = lease(c, W)
    assert turn["base_ref"] == base and parent in turn["inherited_commits"]
    changed = prep.code_changed(tmp_path, base, head, turn["inherited_commits"])
    assert finish(c, child, base, head, code_changed=changed).is_success
    result = task(c, key, child)
    assert result["status"] == "succeeded", result.get("error_code")
    assert changed is True

    git("commit", "--allow-empty", "-qm", "empty")
    assert prep.code_changed(tmp_path, head, prep.head(tmp_path), []) is False
    git("revert", "--no-edit", head)
    assert prep.code_changed(tmp_path, base, prep.head(tmp_path), [parent]) is False
