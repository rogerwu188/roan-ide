"""Regression tests for continuation review. All actors and jobs belong to a temporary site."""
import pytest

from server.task_rules import RUN_INSTRUCTION
from sources_util import subscriptions_first  # noqa: F401
from test_cont_quota_acceptance import ADMIN, BASE, PROJECT, REPO, WORKER, lease, register, rt, submit, succeed, task
from test_continuation_dispatch import chain


def complete(c, tid, wid="one:w", **body):
    r = c.post(f"/w/tasks/{tid}/complete", headers=WORKER,
               json={"worker_id": wid, "status": "succeeded", **body})
    assert r.is_success, r.text
    return r.json()


def interrupted(rt, published):
    s, c, key = rt
    root, _ = chain(rt)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    tid = submit(c, key, prompt="continue", continue_from=root, base_ref="my-base", push="fix/current")
    got = lease(c, "two:w")
    assert got["id"] == tid and got["push"] == "fix/current" and not got["native_session_id"]
    result = dict(commit_sha="e"*40, base_commit="a"*40)
    if published:
        result["push"] = dict(pushed=True, commit_sha="e"*40, branch="fix/current")
    assert complete(c, tid, "two:w", status="failed", error_code="AGENT_SIGTERM", result=result,
                    native_session_id="private-two")["status"] == "queued"
    return tid, got["work_subdir"]


def test_holder_only_offline_and_unlease(rt, monkeypatch):
    s, c, key = rt
    tid, directory = interrupted(rt, False)
    follower = submit(c, key, prompt="next", continue_from=tid, priority=0, when_busy="wait")
    s.db.run("UPDATE workers SET status='offline' WHERE id='two:w'")
    s.apply_usage_report("one", {"claude_code": {"health": "ok"}})
    assert lease(c, "one:w") is None and lease(c, "one:x") is None
    v = task(c, key, tid)
    assert v["queue_reason"] == "worker_offline" and "原机器" in v["queue_reason_text"]
    assert v["receipts"][-1]["to_worker"] == "two:w"
    assert task(c, key, follower)["queue_reason"] == "session_busy"
    slots = c.get("/v1/slots", headers=ADMIN).json()
    assert any(g["detail"] == "handoff_checkpoint" and g["queue_reason"] == "worker_offline"
               for g in slots["queue_reasons"])
    register(c, "two", "w", ["claude_code", "codex"])
    s.db.run("INSERT INTO repo_denials VALUES(?,?,?)", "two:w", REPO, s.now(90))
    assert lease(c, "two:w") is None
    s.db.run("DELETE FROM repo_denials")
    with monkeypatch.context() as patch:
        patch.setattr(s.continuation, "context", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            lease(c, "two:w")
    assert s.get_task(tid)["status"] == "queued"
    for n in range(2):
        assert lease(c, "one:w") is None
        got = lease(c, "two:w")
        assert got["id"] == tid and got["work_subdir"] == directory
        assert got["resume_commit"] == "e"*40 and got["base_ref"] == "my-base"
        assert got["native_session_id"] is None and got["push"] == "fix/current"
        assert not lease(c, "one:x")
        if n == 0:
            s.unlease(tid, "two:w")
    assert s.receipts.history(s.db, tid)[-1]["handoff"]["reason"] == "checkpoint"


def test_published_checkpoint_base_only_for_this_order(rt):
    s, c, key = rt
    tid, directory = interrupted(rt, True)
    got = lease(c, "one:x")
    assert got["id"] == tid and got["base_ref"] == "e"*40 and "resume_commit" not in got
    assert got["native_session_id"] is None and got["work_subdir"] == directory
    assert s.get_task(tid)["base_ref"] == "my-base"
    complete(c, tid, "one:x", result={"commit_sha": "e"*40, "base_commit": "e"*40})
    # Pushed before the interruption, and the order then succeeded on it: that is what it delivered.
    child = submit(c, key, prompt="next", continue_from=tid, push=False)
    got = lease(c, "one:x")
    assert got["id"] == child and got["base_ref"] == "e"*40 and not got.get("push")


@pytest.mark.parametrize("constraint", ["adapter", "project", "named", "private"])
def test_conflicting_adapter_rejected(rt, constraint, subscriptions_first):
    s, c, key = rt
    register(c, "one", "w", ["claude_code", "codex"])
    if constraint == "project":
        s.db.run("UPDATE projects SET default_adapter='claude_code' WHERE name=?", PROJECT)
    opts = {"adapter": {"adapter": "claude_code"}, "named": {"session_key": "my-session"}}
    root, _ = chain(rt, **opts.get(constraint, {}))
    if constraint == "private":
        s.record_pool("one", "private", [], "synthetic")
    r = c.post("/v1/tasks", headers=key, json=dict(continue_from=root, adapter="codex", prompt="next"))
    if constraint == "adapter" and subscriptions_first:
        assert r.status_code == 201 and not s.get_task(root)["policy_overridden"]
        got = lease(c, "one:w")
        assert (got["id"], got["adapter"]) == (r.json()["id"], "codex")
        assert not got["native_session_id"] and "native-private" not in str(got)
        assert "summary root: done" in got["prompt"] and "next" in got["prompt"]
        return
    assert r.status_code == 400 and r.json()["error_code"] == "ADAPTER_CONFLICT"
    assert not s.db.one("SELECT 1 FROM tasks WHERE continued_from=?", root)


def test_adapter_only_can_move_between_workers(rt, subscriptions_first):
    s, c, key = rt
    root, _ = chain(rt, adapter="claude_code")
    tid = submit(c, key, prompt="next", continue_from=root)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    if subscriptions_first:
        got = lease(c, "one:x")
        assert (got["id"], got["adapter"]) == (tid, "codex")
    else:
        assert not lease(c, "one:x")
        got = lease(c, "two:w")
        assert (got["id"], got["adapter"]) == (tid, "claude_code")
    assert not got["native_session_id"] and "summary root: done" in got["prompt"]


@pytest.mark.parametrize("available", ["polling", "no_poll", "full", "heavy_full"])
def test_recovered_origin_after_deadline(rt, monkeypatch, available):
    s, c, key = rt
    root, _ = chain(rt)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    tid = submit(c, key, prompt="next", continue_from=root, resource_class="heavy")
    s.db.run("UPDATE tasks SET created_at=? WHERE id=?", s.now(-901), tid)
    s.apply_usage_report("one", {"claude_code": {"health": "ok"}})
    if available in ("full", "heavy_full"):
        if available == "full":
            s.db.run("INSERT INTO machine_slots(host,adapter,slots) VALUES('one','claude_code',1)")
        else:
            s.op_set_heavy_limit(1)
        busy = submit(c, ADMIN, prompt="busy", priority=0, pin_worker="one:w", resource_class="heavy")
        assert lease(c, "one:w")["id"] == busy
    monkeypatch.setattr(s, "polling", {} if available == "no_poll" else {"one:w": 1})
    if available == "polling":
        assert lease(c, "two:w") is None
        got = lease(c, "one:w")
        assert got["id"] == tid and got["native_session_id"] == "native-private"
    else:
        assert lease(c, "two:w")["id"] == tid


def test_fork_history_preserves_request_and_base(rt):
    s, c, key = rt
    root = submit(c, key, prompt=RUN_INSTRUCTION + "\n最初要求 目录：/Users/dummy/old key sk-testfake", repo=REPO, base_ref=BASE, push=True)
    assert lease(c, "one:w")["id"] == root
    succeed(c, root, "one:w", "native-early", "root")
    ancestor = submit(c, key, prompt="增加解析", continue_from=root)
    assert lease(c, "one:w")["id"] == ancestor
    sha = succeed(c, ancestor, "one:w", "native-ancestor", "ancestor")
    parent = submit(c, key, prompt="父单要求 https://example.invalid/hide", continue_from=ancestor)
    assert lease(c, "one:w")["id"] == parent
    complete(c, parent, native_session_id="native-parent", result=dict(
        final_text="父单进展 API_KEY=private-value native-parent", commit_sha="b"*40,
        push={"pushed": False, "reason": "no new commits"}))
    fork = submit(c, key, prompt="分叉要求", continue_from=root)
    assert lease(c, "one:w")["id"] == fork
    fork_sha = succeed(c, fork, "one:w", "native-fork", "side")
    tid = submit(c, key, prompt="按前面继续", continue_from=parent, base_ref="current-base", push="custom/next")
    s.db.run("UPDATE tasks SET prompt_prefix_text='固定规则', prompt_prefix='rules@1' WHERE id=?", tid)
    s.db.run("UPDATE workers SET status='offline' WHERE id='one:w'")
    got = lease(c, "two:w")
    assert got["id"] == tid and got["base_ref"] == "current-base" and got["push"] == "custom/next"
    prompt = got["prompt"]
    assert prompt.count(RUN_INSTRUCTION) == 1
    assert prompt.startswith(RUN_INSTRUCTION + "\n\n固定规则") and prompt[got["prompt_prefix"]["chars"]:] == "按前面继续"
    for marker in ("最初要求", "父单要求", "父单进展", "最近已推送祖先", sha, "分叉", fork_sha, "summary side"):
        assert marker in prompt
    for marker in ("dummy", "sk-testfake", "private-value", "native-", "example.invalid", "b"*40):
        assert marker not in prompt
    assert got["native_session_id"] is None


def test_admin_without_stable_identity_stays_bound(rt):
    s, c, _ = rt
    root = submit(c, ADMIN, prompt="admin")
    assert lease(c, "one:w")["id"] == root
    complete(c, root, native_session_id="private-admin")
    tid = submit(c, ADMIN, prompt="next", continue_from=root)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    assert lease(c, "two:w") is None and s.get_task(tid)["status"] == "queued"


@pytest.mark.parametrize("published,stale", [(False, False), (True, True), (False, True)])
def test_worker_reads_checkpoint_head(rt, tmp_path, monkeypatch, published, stale):
    """Two local Git commits, simulated agent/mirror/transport. No remote or actual push."""
    import asyncio
    import subprocess
    from pathlib import Path
    from unittest.mock import Mock
    from worker import main as worker

    s, c, key = rt
    root, _ = chain(rt)
    source, mirror = tmp_path / "source", tmp_path / "mirror"

    def git(*args):
        subprocess.run(["git", *args], check=True)

    git("init", "-q", source)
    for label in ("base", "progress"):
        git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
            "commit", "-q", "--allow-empty", "-m", label)
        if label == "base":
            base = worker.prep.head(source)
    sha = worker.prep.head(source)
    git("clone", "-q", "--bare", source, mirror)
    s.apply_usage_report("one", {"claude_code": {"health": "quota"}})
    tid = submit(c, key, prompt="resume", continue_from=root, base_ref=base, push="custom/target")
    first = lease(c, "two:w")
    dest = tmp_path / "work" / first["work_subdir"] / "repo"
    worker.prep.checkout(mirror, str(source), dest, base if stale else sha, "ar/test")
    (dest / "preserve.txt").write_text("synthetic")
    complete(c, tid, "two:w", status="failed", error_code="AGENT_SIGTERM", result=dict(
        base_commit=base, commit_sha=sha, push=dict(pushed=published, branch="custom/target", commit_sha=sha)))
    wid = "one:x" if published else "two:w"
    retry = lease(c, wid)
    seen = []

    class Agent:
        def __init__(self, emit):
            self.native_ids = set()

        async def submit(self, prompt, cwd, resume=None, **kwargs):
            repo = Path(cwd) / "repo"
            seen.append((repo, worker.prep.head(repo), resume))

        async def result(self):
            return dict(ok=True, exit_code=0)

    async def post(path, body):
        return c.post(path, headers=WORKER, json=body)

    monkeypatch.setattr(worker.prep, "ensure_mirror", lambda *_: (mirror, str(source)))
    monkeypatch.setattr(worker.deps, "ensure", lambda *_: None)
    send = Mock(return_value={"pushed": False, "reason": "no new commits"})
    monkeypatch.setattr(worker.prep, "push", send)
    monkeypatch.setitem(worker.ADAPTERS, retry["adapter"], Agent)
    w = worker.Worker.__new__(worker.Worker)
    w.__dict__.update(work_root=tmp_path / "work", worker_id=wid, live_adapters={}, stopping=False,
                      busy_dirs=set(), retrying={}, adapters=[retry["adapter"]], procs=Mock(), post=post)
    asyncio.run(w.run_task(retry))
    if stale and not published:
        assert s.get_task(tid)["error_code"] == "BAD_CHECKPOINT"
        assert not seen and not send.called and worker.prep.head(dest) == base
        return
    assert s.get_task(tid)["status"] == "succeeded" and seen == [(dest, sha, None)]
    assert send.call_args.args[2] == "custom/target"
    assert len(list(dest.parent.rglob("preserve.txt"))) == 1
