"""Local Git only. Real claim/return/completion APIs on a temporary synthetic site."""
import asyncio
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from sources_util import subscriptions_first  # noqa: F401
from test_cont_quota_acceptance import ADMIN, BASE, PROJECT, REPO, WORKER, lease, register, rt, submit, task
from test_continuation_dispatch import chain

BASE_SHA, FIRST, SECOND = "a"*40, "b"*40, "c"*40
CHANGE = dict(base_commit=BASE_SHA, commit_sha=FIRST)
A, B = "one:w", "two:w"


def report(c, got, data, code="QUOTA", wid=B, legacy=False, expected=200, **proof):
    owner = {} if legacy else {k: got[k] for k in ("leased_at", "attempt")}
    r = c.post(f"/w/tasks/{got['id']}/complete", headers=WORKER, json=dict(
        worker_id=wid, status="failed", error_code=code, result=data, **(owner | proof)))
    assert r.status_code == expected, r.text
    if expected == 200:
        assert r.json()["status"] == "queued"


def moved(rt):
    s, c, key = rt
    root, _ = chain(rt)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    tid = submit(c, key, prompt="next", continue_from=root, push="custom/step")
    got = lease(c, B)
    assert got["id"] == tid and got["handoff"]
    s.apply_usage_report("one", {"claude_code": {"health": "ok"}})
    return got


@pytest.mark.parametrize("mode", ["quota", "late", "model", "legacy"])
def test_moved_then_limited(rt, mode):
    s, c, key = rt
    got = moved(rt)
    tid = got["id"]
    extra = {"late": {"quota_until": s.now(-100)},
             "model": {"model_limited": {"model": "opus", "resets_at": "6pm"}}}.get(mode, {})
    report(c, got, CHANGE | extra, code="AGENT_FAILED" if mode == "model" else "QUOTA", legacy=mode == "legacy")
    assert (got["adapter"] in s.blocked_adapters("two")) == (mode in ("quota", "legacy"))
    assert not lease(c, A) and not lease(c, "one:x")
    assert task(c, key, tid)["receipts"][-1]["to_worker"] == B
    retry = lease(c, B)
    assert retry["id"] == tid and retry["attempt"] == got["attempt"]
    assert retry["resume_commit"] == FIRST and retry["work_subdir"] == got["work_subdir"]
    assert not retry["native_session_id"] and retry["push"] == "custom/step"
    if mode in ("quota", "legacy"):
        assert retry["adapter"] != got["adapter"]
    assert s.get_task(tid)["base_ref"] == BASE


def test_multiple_requeues_and_lost_lease(rt):
    s, c, key = rt
    got = moved(rt)
    tid = got["id"]
    report(c, got, CHANGE, wid=A, expected=409)
    report(c, got, CHANGE, attempt=15, expected=409)
    assert not json.loads(s.get_task(tid)["stops"] or "[]")
    report(c, got, CHANGE)
    retry = lease(c, B)
    report(c, got, CHANGE | {"commit_sha": "d"*40}, expected=409)
    report(c, retry, dict(base_commit=FIRST, commit_sha=SECOND))
    assert not lease(c, A) and not lease(c, B)
    view = task(c, key, tid)
    assert view["queue_reason"] == "adapter_quota_exhausted" and "原机器" in view["queue_reason_text"]
    s.db.run("UPDATE workers SET status='offline' WHERE id=?", B)
    assert task(c, key, tid)["queue_reason"] == "worker_offline"
    register(c, "two", "w", ["claude_code", "codex"])
    s.db.run("UPDATE adapter_usage SET quota_until=? WHERE host='two'", s.now(-30))
    retry = lease(c, B)
    assert retry["resume_commit"] == SECOND
    report(c, retry, dict(base_commit=SECOND, commit_sha=SECOND))
    assert not lease(c, A)
    assert lease(c, B)["resume_commit"] == SECOND


@pytest.mark.parametrize("repo,data", [(REPO, {}), (REPO, dict(commit_sha=FIRST)),
    (REPO, CHANGE | {"commit_sha": BASE_SHA}), (REPO, CHANGE | {"base_commit": "0"*40}),
    (REPO, CHANGE | {"commit_sha": "bogus"}), (REPO, CHANGE | {"repo": "other/repo"}), (None, CHANGE)])
def test_no_actual_change_keeps_free_choice(rt, repo, data):
    s, c, key = rt
    tid = submit(c, key, prompt="plain", repo=repo)
    got = lease(c, B)
    report(c, got, data, legacy=True)
    retry = lease(c, A)
    assert retry["id"] == tid and not retry.get("resume_commit")


@pytest.mark.parametrize("evidence", ["none", "wrong", "error", "verified"])
def test_push_requires_current_task_branch_and_lease_event(rt, evidence):
    s, c, key = rt
    got = moved(rt)
    tid = got["id"]
    push = dict(branch="unrelated" if evidence == "wrong" else got["push"], pushed=True, commit_sha=FIRST)
    if evidence == "error":
        push["error"] = "denied"
    if evidence != "none":
        r = c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
            worker_id=B, events=[dict(kind="push", payload=push)]))
        assert r.is_success
    report(c, got, CHANGE | {"push": push})
    if evidence == "verified":
        retry = lease(c, A)
        assert retry["id"] == tid and retry["base_ref"] == FIRST and not retry.get("resume_commit")
        report(c, retry, dict(base_commit=FIRST, commit_sha=FIRST), wid=A)
        assert lease(c, B)["base_ref"] == FIRST
    else:
        assert not lease(c, A)
        assert lease(c, B)["resume_commit"] == FIRST


@pytest.mark.parametrize("mode,mirror_ok", [
    pytest.param("quota", True, id="True"), pytest.param("quota", False, id="False"),
    ("provider", True), ("provider", False), ("dirty_only", True), ("deliver", True), ("committed", True),
])
def test_worker_limit_keeps_checkout_when_publication_unavailable(rt, tmp_path, monkeypatch, mode, mirror_ok):
    from worker import main as worker
    s, c, key = rt
    source, mirror = tmp_path / "src", tmp_path / "mirror"
    def git(*args):
        return subprocess.check_output(["git", *map(str, args)], text=True).strip()
    git("init", "-q", source)
    git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "base")
    git("clone", "-q", "--bare", source, mirror)
    base = worker.prep.head(source)
    deliver = mode == "deliver"
    tid = submit(c, key, repo=REPO, base_ref=base, push=deliver, prompt="test")
    monkeypatch.setattr(worker.prep, "ensure_mirror", lambda *_: (mirror, str(source)))
    monkeypatch.setattr(worker.deps, "ensure", lambda *_: None)
    if not mirror_ok:
        monkeypatch.setattr(worker.prep, "checkpoint", Mock(side_effect=OSError("synthetic")))
    seen, pushes = [], []

    def fake_push(repo, url, branch, start, **kw):
        pushes.append((start, worker.prep.head(repo)))
        assert deliver
        if len(seen) == 1:
            assert kw["checkpoint_sha"] != pushes[-1][1]
            return dict(pushed=False, branch=branch, error="PUSH_FAILED")
        return dict(pushed=True, branch=branch, commit_sha=pushes[-1][1])

    monkeypatch.setattr(worker.prep, "push", fake_push)
    monkeypatch.setattr(worker.prep, "rescue", lambda *_: pytest.fail("unexpected rescue"))

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, **kw):
            repo = Path(cwd) / "repo"
            seen.append((repo, worker.prep.head(repo)))
            if len(seen) == 1:
                if mode != "dirty_only":
                    git("-C", repo, "commit", "--allow-empty", "-m", "partial")
                if mode != "committed":
                    (repo / "draft").write_text("uncommitted")
            elif mode != "committed":
                assert (repo / "draft").read_text() == "uncommitted"
                if deliver:
                    git("-C", repo, "add", "draft")
                    git("-C", repo, "commit", "-m", "finish")

        async def result(self):
            if mode != "quota" and len(seen) == 1:
                return dict(ok=False, exit_code=1, final_text="API Error: 529 Overloaded")
            return dict(ok=len(seen) == 2, exit_code=1 if len(seen) == 1 else 0, quota_limited=len(seen) == 1)

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    for name in ("claude_code", "codex"):
        monkeypatch.setitem(worker.ADAPTERS, name, Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id=B, live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=["claude_code", "codex"], procs=Mock(), post=post)
    asyncio.run(w.run_task(lease(c, B)))
    repo = seen[0][0]
    sha = worker.prep.head(repo)
    assert sha and (sha == base) == (mode == "dirty_only")
    if mode != "committed":
        assert (repo / "draft").read_text() == "uncommitted"
    if mirror_ok and mode != "dirty_only":
        assert git("-C", mirror, "rev-parse", "refs/runtime/retry/" + tid) == sha
        if mode == "committed":
            repo.parent.rename(tmp_path / "saved-checkout")
    assert not lease(c, A)
    retry = lease(c, B)
    assert retry["resume_commit"] == sha and bool(retry.get("push")) == deliver and len(pushes) == int(deliver)
    if mode != "committed":
        assert retry["dirty_checkout"] and retry["dirty_only"] == (mode == "dirty_only")
    asyncio.run(w.run_task(retry))
    assert s.get_task(tid)["status"] == "succeeded" and seen == [(repo, base), (repo, sha)]
    if deliver:
        assert len(pushes) == 2 and pushes[1][0] is None and pushes[1][1] != sha
    if not mirror_ok:
        assert (repo / "draft").read_text() == "uncommitted"


def test_repeated_provider_failures_keep_first_commit_and_latest_edits(rt):
    s, c, key = rt
    tid = submit(c, key, repo=REPO, base_ref=BASE_SHA, push=True, task_type="coding", prompt="test")
    got = lease(c, B)
    assert got["id"] == tid
    branch = "ar/" + "-".join(got["work_subdir"].split("/")[1:])
    start = dict(kind="started", payload=dict(repo={"commit": BASE_SHA}, branch=branch))
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(worker_id=B, events=[start])).is_success
    report(c, got, CHANGE | dict(code_changed=True, final_text="API Error: 401"), code="AGENT_FAILED")
    retry = lease(c, B)
    assert retry["resume_commit"] == FIRST
    report(c, retry, dict(base_commit=FIRST, commit_sha=FIRST, dirty_checkout=True,
                          final_text="API Error: 503"), code="AGENT_FAILED")
    s.apply_usage_report("two", {got["adapter"]: {"health": "ok", "probed_at": s.now()}})
    again = lease(c, B)
    assert again["resume_commit"] == FIRST and again["dirty_checkout"] and not again["dirty_only"]
    proof = dict(branch=branch, pushed=True, commit_sha=FIRST)
    assert c.post(f"/w/tasks/{tid}/complete", headers=WORKER, json=dict(
        worker_id=B, status="succeeded", result=dict(base_commit=FIRST, commit_sha=FIRST, push=proof))).is_success
    assert task(c, key, tid)["status"] == "succeeded"


def test_automatic_followup_moves_without_native_session_on_provider_failure(rt):
    s, c, key = rt
    root, sha = chain(rt)
    tid = submit(c, key, prompt="next", continue_from=root)
    got = lease(c, A)
    assert got["id"] == tid and got["native_session_id"] == "native-private"
    report(c, got, {"final_text": "API Error: 529 Overloaded"}, code="AGENT_FAILED", wid=A)
    assert not lease(c, A)
    retry = lease(c, B)
    assert retry["id"] == tid and retry["base_ref"] == sha and not retry["native_session_id"]
    assert sha in retry["prompt"] and "native-private" not in str(retry)


def test_provider_after_verified_push_uses_published_base(rt):
    s, c, key = rt
    got = moved(rt)
    tid = got["id"]
    push = dict(branch=got["push"], pushed=True, commit_sha=FIRST)
    assert c.post(f"/w/tasks/{tid}/events", headers=WORKER, json=dict(
        worker_id=B, events=[dict(kind="push", payload=push)])).is_success
    report(c, got, CHANGE | {"push": push, "error": {"status": 503}}, code="AGENT_FAILED")
    retry = lease(c, A)
    assert retry["base_ref"] == FIRST and "resume_commit" not in retry
    assert retry["push"] == got["push"] and not retry["native_session_id"]


def test_expired_lease_cannot_write_limit_checkpoint(rt):
    s, c, key = rt
    got = moved(rt)
    s.db.run("UPDATE tasks SET lease_expires_at=? WHERE id=?", s.now(-1), got["id"])
    report(c, got, CHANGE, expected=409)
    assert not s.continuation.checkpoint(s._json_list(s.get_task(got["id"])["stops"]))
    assert not s.blocked_adapters("two")


def test_prior_lease_push_cannot_release_new_local_head(rt):
    s, c, key = rt
    got = moved(rt)
    push = dict(branch=got["push"], pushed=True, commit_sha=FIRST)
    r = c.post(f"/w/tasks/{got['id']}/events", headers=WORKER, json=dict(
        worker_id=B, events=[dict(kind="push", payload=push)]))
    assert r.is_success
    report(c, got, dict(quota_until=s.now(-100)))
    retry = lease(c, A)
    report(c, retry, CHANGE | {"push": push}, wid=A)
    assert not lease(c, B)
    s.db.run("UPDATE adapter_usage SET quota_until=? WHERE host='one'", s.now(-1))
    assert lease(c, A)["resume_commit"] == FIRST


def test_repo_denial_after_retry_preserves_pin_and_checkpoint(rt):
    s, c, key = rt
    tid = submit(c, key, prompt="pinned", repo=REPO, pin_worker=B)
    report(c, lease(c, B), CHANGE)
    retry = lease(c, B)
    report(c, retry, {}, code="REPO_AUTH")
    assert not lease(c, A) and not lease(c, B)
    assert s.get_task(tid)["pin_worker"] == B
    assert task(c, key, tid)["queue_reason"] == "no_matching_executor"
    s.db.run("UPDATE repo_denials SET expires_at=?", s.now(-1))
    assert lease(c, B)["resume_commit"] == FIRST


def test_prequeued_turn_can_resume_after_limit(rt):
    s, c, key = rt
    root = submit(c, key, prompt="root", repo=REPO)
    tid = submit(c, key, prompt="child", continue_from=root)
    assert c.post(f"/v1/tasks/{root}/cancel", headers=key).is_success
    got = lease(c, B)
    assert got["id"] == tid
    report(c, got, CHANGE)
    assert task(c, key, tid)["queue_reason"] == "awaiting_lease"
    assert not lease(c, A) and lease(c, B)["resume_commit"] == FIRST


@pytest.mark.parametrize("fixed", [False, True], ids=["named", "locked"])
def test_explicit_executor_waits_for_holder_quota_reset(rt, subscriptions_first, fixed):
    s, c, key = rt
    if fixed:
        key = ADMIN
    tid = submit(c, key, prompt="explicit", repo=REPO, adapter="claude_code",
                 **({"source": "admin", "project": PROJECT} if fixed else {}))
    got = lease(c, B)
    until = s.now(3600)
    report(c, got, CHANGE | dict(quota_until=until, quota_reset_reported=True))
    assert not lease(c, A)
    if subscriptions_first and not fixed:
        retry = lease(c, B)
        assert (retry["id"], retry["adapter"], retry["resume_commit"]) == (tid, "codex", FIRST)
        assert retry["attempt"] == got["attempt"] and not retry["native_session_id"]
        return
    assert not lease(c, A) and not lease(c, B)
    assert task(c, key, tid)["queue_reason"] == "adapter_quota_exhausted"
    reason = s.waiting_reason(s.get_task(tid), s.online_executors())
    assert reason["reason"] == "adapter_quota_exhausted" and reason["resets_at"] == until
    assert task(c, ADMIN, tid)["resets_at"] == until
    slots = c.get("/v1/slots", headers=ADMIN).json()
    assert any(g["detail"] == "handoff_checkpoint" and g["queue_reason"] == "adapter_quota_exhausted"
               for g in slots["queue_reasons"])
    s.db.run("UPDATE adapter_usage SET quota_until=? WHERE host='two'", s.now(-1))
    retry = lease(c, B)
    assert retry["adapter"] == "claude_code" and retry["resume_commit"] == FIRST
