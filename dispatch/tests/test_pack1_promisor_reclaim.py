f"""example-change (2026-12-22, {2:d}# t_{1:016x}: a 2.47 GB promisor pack kept with a 会话最新 directory): a finished
task directory kept for continuation gives back the blobs its blob:none checkout fetched on demand, when the promisor
remote still has them. Temporary repositories and a local file:// remote only."""
import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from worker import cleanup
from worker.clean_policy import Policy

TID = f"t_{2:016x}"
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
       "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t",
       "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
       "GIT_ALLOW_PROTOCOL": "file"}
OFFLINE = {**ENV, "GIT_ALLOW_PROTOCOL": "none"}     # any lazy fetch fails: proves the object is local


def git(cwd, *args, env=ENV, check=True):
    r = subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


def packs(repo):
    return sorted((repo / ".git/objects/pack").glob("*.pack"))


def promisor_bytes(repo):
    return sum(p.with_suffix(".pack").stat().st_size for p in (repo / ".git/objects/pack").glob("*.promisor"))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "PROMISOR_MIN", 256 << 10)
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    old = {}
    for i in range(6):                                      # history: big incompressible versions of one file
        (seed / "big.bin").write_bytes(os.urandom(128 << 10))
        (seed / "a.txt").write_text(f"v{i}\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", f"c{i}")
        old[i] = git(seed, "rev-parse", "HEAD:big.bin")
    git(seed, "checkout", "-q", "-b", "feature", "HEAD~3")
    (seed / "feature.bin").write_bytes(os.urandom(128 << 10))
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "feature")
    old["feature"] = git(seed, "rev-parse", "HEAD:feature.bin")
    git(seed, "checkout", "-q", "main")
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(remote))
    for key in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
        git(remote, "config", key, "true")
    mirror = tmp_path / "mirror.git"                       # the shared mirror the checkout borrows from
    git(tmp_path, "clone", "-q", "--bare", "--filter=blob:none", "file://" + str(remote), str(mirror))
    root = tmp_path / "work"
    task = root / "projects/default" / TID
    task.mkdir(parents=True)
    repo = task / "repo"
    git(task, "clone", "-q", "--filter=blob:none", "--no-local", "file://" + str(remote), str(repo))
    git(repo, "branch", "feature", "origin/feature")
    (repo / ".git/objects/info/alternates").write_text(str(mirror / "objects") + "\n")
    # mid-task: history blobs fetched on demand in one batch (the big promisor pack)
    git(repo, "log", "-p", "--all", "--format=%H")
    assert promisor_bytes(repo) > cleanup.PROMISOR_MIN
    policy = Policy(root, set())
    mirror_state = sorted((p.name, p.stat().st_size) for p in mirror.rglob("*") if p.is_file())
    return dict(root=root, task=task, repo=repo, remote=remote, mirror=mirror, old=old, policy=policy,
                mirror_state=mirror_state)


def offline_ok(repo):
    """status, log -1, diff and a new commit, with every transport denied."""
    git(repo, "status", "--porcelain", env=OFFLINE)
    git(repo, "log", "-1", env=OFFLINE)
    git(repo, "diff", "HEAD", env=OFFLINE)
    git(repo, "fsck", "--connectivity-only", env=OFFLINE)


def present_offline(repo, oid):
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", oid], env=OFFLINE).returncode == 0


def test_reclaims_and_resume_works(setup):
    repo, old, policy = setup["repo"], setup["old"], setup["policy"]
    before = promisor_bytes(repo)
    assert present_offline(repo, old[0])
    cleanup.reclaim_kept(policy, setup["task"], "session_latest")
    summary = policy.finished
    assert summary["promisor_packs"] >= 1 and summary["promisor_freed_bytes"] >= 4 * (128 << 10)
    assert promisor_bytes(repo) < before - 4 * (128 << 10)
    assert "回收部分克隆大包" in cleanup.finished_text(summary) and " MB" in cleanup.finished_text(summary)
    assert not present_offline(repo, old[0])                       # refetchable history blob: gone
    assert present_offline(repo, old[5])                           # HEAD's own blob: kept
    assert git(repo, "status", "--porcelain", env=OFFLINE) == ""
    offline_ok(repo)
    assert not (repo / ".git" / cleanup.RECLAIM_STAGE).exists()
    # the shared mirror is not touched
    assert sorted((p.name, p.stat().st_size) for p in setup["mirror"].rglob("*") if p.is_file()) \
        == setup["mirror_state"]
    # continuing: a new commit offline, then old objects come back by themselves
    (repo / "a.txt").write_text("next\n")
    git(repo, "commit", "-qam", "resume", env=OFFLINE)
    assert git(repo, "log", "-1", "--format=%s", env=OFFLINE) == "resume"
    assert int(git(repo, "cat-file", "-s", "HEAD~6:big.bin")) == 128 << 10   # lazy fetch from the remote
    assert present_offline(repo, old[0])
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/resumed")
    # a second pass has nothing more to give back that is needed
    cleanup.reclaim_kept(policy, setup["task"], "session_latest")
    offline_ok(repo)


def test_unpushed_commits_keep_their_objects(setup):
    repo, old, remote, policy = setup["repo"], setup["old"], setup["remote"], setup["policy"]
    # a local commit that brings back an old blob (only in the promisor pack), not pushed
    subprocess.run(["git", "-C", str(repo), "cat-file", "blob", old[1]], env=ENV, check=True,
                   stdout=open(repo / "big.bin", "wb"))
    git(repo, "commit", "-qam", "revert big")
    # a branch the remote dropped: its objects exist only here now
    git(remote, "branch", "-D", "feature")
    cleanup.reclaim_kept(policy, setup["task"], "continuable")
    assert policy.finished["promisor_packs"] >= 1
    assert present_offline(repo, old[1])
    assert present_offline(repo, old["feature"])
    assert git(repo, "rev-list", "-1", "feature", env=OFFLINE)
    git(repo, "cat-file", "-e", "feature:feature.bin", env=OFFLINE)
    git(repo, "cat-file", "-e", "HEAD~1:big.bin")                  # the remote tip: refetched by itself
    offline_ok(repo)


def test_uncommitted_changes_and_untracked_files_kept(setup):
    repo, old, policy = setup["repo"], setup["old"], setup["policy"]
    git(repo, "checkout", "HEAD~4", "--", "big.bin")                # staged: an old blob from history
    (repo / "a.txt").write_text("edited\n")                          # unstaged change
    (repo / "new.txt").write_text("untracked\n")
    status = git(repo, "status", "--porcelain")
    diff = git(repo, "diff", "HEAD", "--stat")
    cleanup.reclaim_kept(policy, setup["task"], "session_latest")
    assert policy.finished["promisor_packs"] >= 1
    assert present_offline(repo, old[1])                             # the index's blob
    assert git(repo, "status", "--porcelain", env=OFFLINE) == status
    assert git(repo, "diff", "HEAD", "--stat", env=OFFLINE) == diff
    assert (repo / "new.txt").read_text() == "untracked\n"
    git(repo, "commit", "-qam", "wip", env=OFFLINE)
    offline_ok(repo)


def test_running_or_open_directory_untouched(setup):
    repo, task, root = setup["repo"], setup["task"], setup["root"]
    state = packs(repo)
    busy = Policy(root, {TID})
    cleanup.reclaim_kept(busy, task, "session_latest")
    assert packs(repo) == state and not getattr(busy, "finished", None)
    proc = subprocess.Popen(["sleep", "30"], cwd=repo)
    try:
        policy = setup["policy"]
        cleanup.reclaim_kept(policy, task, "session_latest")
        assert packs(repo) == state and policy.reasons["running"] == 1
        assert not getattr(policy, "finished", None)
    finally:
        proc.kill()
        proc.wait()
    # only the kept-for-continuation verdicts reclaim
    cleanup.reclaim_kept(setup["policy"], task, "outputs_pending")
    assert packs(repo) == state


def test_remote_unavailable_keeps_everything(setup):
    repo, policy = setup["repo"], setup["policy"]
    state = [(p, p.stat().st_size) for p in packs(repo)]
    setup["remote"].rename(setup["remote"].with_name("gone.git"))
    cleanup.reclaim_kept(policy, setup["task"], "session_latest")
    assert [(p, p.stat().st_size) for p in packs(repo)] == state
    assert policy.reasons["remote_unreachable"] == 1 and not getattr(policy, "finished", None)
    assert present_offline(repo, setup["old"][0])


def test_not_partial_or_small_untouched(setup, tmp_path):
    repo, policy = setup["repo"], setup["policy"]
    git(repo, "config", "--unset", "remote.origin.promisor")
    git(repo, "config", "--unset-all", "extensions.partialclone", check=False)
    state = packs(repo)
    cleanup.reclaim_kept(policy, setup["task"], "session_latest")
    assert packs(repo) == state and policy.reasons["unsafe_repo"] == 1
    git(repo, "config", "remote.origin.promisor", "true")
    cleanup.PROMISOR_MIN = promisor_bytes(repo)                      # at the threshold, not over: nothing to do
    cleanup.reclaim_kept(policy, setup["task"], "session_latest")
    assert packs(repo) == state and not getattr(policy, "finished", None)


def test_cleanup_finished_receipt(setup, monkeypatch):
    from worker import main as wm
    root, task, repo = setup["root"], setup["task"], setup["repo"]
    w = wm.Worker.__new__(wm.Worker)
    w.work_root, w.worker_id, w.busy_dirs, w.cleaning = root, "wa", set(), {}
    w.cleanup_policy = Policy(root, w.busy_dirs)
    facts = {"status": "succeeded", "finished_age_s": 30 * 3600, "outputs": "none", "continued": False,
             "session_latest": True}

    async def post(path, payload):
        if path == "/w/tasks/cleanup":
            return httpx.Response(404)
        return httpx.Response(200, json={"tasks": {TID: facts}, "unknown": []},
                              request=httpx.Request("POST", "http://server" + path))
    monkeypatch.setattr(w, "post", post)
    old = time.time() - 30 * 86400
    os.utime(task, (old, old))
    before = promisor_bytes(repo)
    asyncio.run(w.cleanup_tasks())
    summary = w.cleanup_policy.finished
    assert task.exists() and summary["kept_reasons"] == {"session_latest": 1}
    assert summary["promisor_packs"] >= 1 and promisor_bytes(repo) < before
    text = cleanup.finished_text(summary)
    assert f"回收部分克隆大包 {summary['promisor_packs']} 份，释放 " in text
    offline_ok(repo)
