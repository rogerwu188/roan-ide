"""Old round publishes to its own round branch and keeps a late result; main branch stays untouched."""
import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from common import push_policy
from test_code_delivery import W
from test_cont_quota_acceptance import PROJECT, REPO, WORKER, lease, rt, submit, task  # noqa: F401
from test_push_diverged import order, tip  # noqa: F401
from test_push_backup import commit, git, origin  # noqa: F401
from worker import main, prep


@pytest.fixture
def pair(origin, tmp_path):
    remote, repo = tmp_path / "remote.git", tmp_path / "checkout"
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(remote))
    git(tmp_path, "clone", "-q", str(remote), str(repo))
    return SimpleNamespace(remote=remote, repo=repo, url=str(remote), base=prep.head(repo))


def test_lost_lease_pushes_to_round_branch(pair):
    p = pair
    sha = commit(p.repo, "file", "one")
    proof = prep.push_generated(p.repo, p.url, "ar/t", p.base, own=True,
                                authorize=lambda: False, round=3)
    assert proof == {"pushed": True, "branch": "ar/t-r3", "commit_sha": sha,
                     "lease_lost": True, "round": 3}, proof
    assert tip(p.remote, "ar/t-r3") == sha
    assert not tip(p.remote, "ar/t")   # the shared branch is never touched by a lost round
    # Without a round (a merge to main) the lost lease still refuses to push.
    commit(p.repo, "file", "two")
    refused = prep.push_generated(p.repo, p.url, "ar/t", p.base, own=True, authorize=lambda: False)
    assert refused["pushed"] is False and refused["error"] == "PUSH_LEASE_LOST"
    # Holding the lease again goes to the normal branch.
    held = prep.push_generated(p.repo, p.url, "ar/t", p.base, own=True, authorize=lambda: True, round=3)
    assert held["pushed"] and held["branch"] == "ar/t" and not held.get("lease_lost")


def test_round_branch_is_not_a_delivery():
    t = dict(id="t_" + "1" * 16, project="p", psession=None, push="1", branch_repair=None)
    own = f"ar/p-{t['id']}"
    assert push_policy.round_of(own + "-r2", own) == 2
    assert push_policy.round_of(own + "-r2-3", own) == 2
    assert push_policy.round_of(own + "-2", own) is None
    assert push_policy.round_of(own, own) is None
    assert not push_policy.numbered(own + "-r2", own)
    from server import code_delivery
    assert not code_delivery.allowed(t, own + "-r2")
    assert code_delivery.allowed(t, own)


def test_continuation_starts_from_round_branch_commit():
    from server import code_delivery, continuation, start_point
    sha, base = "a" * 40, "b" * 40
    tid = "t_" + "1" * 16
    own = f"ar/p-{tid}"
    t = dict(id=tid, status="failed", repo="o/r", push="1", project="p", require_changes=None,
             base_ref="main", continued_from=None, result=json.dumps({
                 "commit_sha": sha, "base_commit": base,
                 "push": {"pushed": True, "branch": own + "-r1", "commit_sha": sha, "lease_lost": True}}))
    s = SimpleNamespace(code_delivery=code_delivery, _json_list=lambda v: json.loads(v) if v else [])
    assert continuation.round_published(s, t) == {"branch": own + "-r1", "commit_sha": sha}
    assert start_point.delivered(s, t) == {"branch": own + "-r1", "commit_sha": sha}
    # The shared branch's own push is still the normal delivery.
    t["result"] = json.dumps({"commit_sha": sha, "base_commit": base,
                              "push": {"pushed": True, "branch": own, "commit_sha": sha}})
    assert start_point.delivered(s, t) == {"branch": own, "commit_sha": sha}


def test_old_round_completion_is_kept_not_dropped(order):
    o = order

    async def work(repo, own):
        commit(repo, "file", "first")
        tid = own.rsplit("-", 1)[-1]
        s = o.s
        t = s.get_task(tid)
        # The order moved on while this round was still running.
        s.stop_task(t, "LEASE_EXPIRED", "test reassignment", "server")

    tid, row = o.run(work, features=["completion_replay"])
    own = f"ar/{PROJECT}-{tid}"
    round_branch = own + "-r0"
    assert tip(o.remote, round_branch) and not tip(o.remote, own)
    view = o.s.op_result(tid)
    assert view["recovery_message"] == "上一轮已完成，结果已恢复"
    recovered, = view["recovered_results"]
    assert recovered["adopted"] is True and recovered["result"]["final_text"] == "done"


def test_failed_round_pushes_and_continuation_starts_there(order):
    o, shas = order, []

    async def work(repo, own):
        shas.append(commit(repo, "file", "wip"))
        shas.append(commit(repo, "file", "wip2"))

    tid, row = o.run(work, reply=dict(ok=False, exit_code=1, final_text="failed after commits"))
    own = f"ar/{PROJECT}-{tid}"
    assert row["status"] == "failed"
    assert row["result"]["push"]["pushed"] is True and row["result"]["push"]["branch"] == own
    assert tip(o.remote, own) == shas[-1]
    child = submit(o.c, o.key, continue_from=tid, task_type="coding", prompt="next")
    got = lease(o.c, W)
    assert got["id"] == child and got["base_ref"] == shas[-1]


def test_diverged_late_push_numbers_the_round_only_once(pair):
    first = commit(pair.repo, "file", "original")
    opts = dict(authorize=lambda: False, round=3)
    assert prep.push_generated(pair.repo, pair.url, "ar/t", pair.base, **opts)["pushed"]
    git(pair.repo, "checkout", "-qb", "other", pair.base)
    latest = commit(pair.repo, "file", "different history")
    result = prep.push_generated(pair.repo, pair.url, "ar/t", pair.base, "ar/t-2", **opts)
    assert result == dict(pushed=True, branch="ar/t-r3-2", commit_sha=latest, lease_lost=True, round=3)
    assert tip(pair.remote, "ar/t-r3") == first
    assert tip(pair.remote, "ar/t-r3-2") == latest
    assert not tip(pair.remote, "ar/t-2")
