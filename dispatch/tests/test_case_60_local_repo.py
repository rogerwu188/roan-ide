"""a repository the task made itself (fixture, gates, pristine) and that has no remote may go when it
holds nothing of its own — no commit at all, or every commit already an object of the task's checkout or its
mirror. Work only it knows (a unique commit, uncommitted changes) still keeps the directory.
Disposable local repositories only: no network, no credentials."""
import os
import subprocess
from pathlib import Path

import pytest

from worker import cleanup
from worker.clean_policy import Policy

TID = f"t_{1:016x}"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("GIT_", "AGENT_RUNTIME_CLEAN_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "README").write_text("base\n")
    git(seed, "add", "README")
    git(seed, "commit", "-qm", "base")
    git(seed, "push", "-q", str(origin), "main")
    work = tmp_path / "work"
    task = work / TID
    task.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(origin), str(task / "repo"))
    return work, task, origin, git(seed, "rev-parse", "HEAD")


def remove(work, task, origin, base):
    policy = Policy(work)
    return cleanup.remove_dir(work, task, policy, base, remote=str(origin), salvage=True), policy


def test_repository_with_no_commits_goes(env):
    work, task, origin, base = env
    pristine = task / "pristine"
    subprocess.run(["git", "init", "-q", str(pristine)], check=True)
    # Untracked work must survive even on an unborn branch.
    assert git(pristine, "status", "--porcelain") == ""
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {}


def test_untracked_work_before_first_commit_is_kept(env):
    work, task, origin, base = env
    pristine = task / "pristine"
    subprocess.run(["git", "init", "-q", str(pristine)], check=True)
    untracked = pristine / "copied.txt"
    untracked.write_text("just a test fixture\n")
    ok, policy = remove(work, task, origin, base)
    assert not ok and policy.reasons == {"no_remote": 1}
    assert untracked.read_text() == "just a test fixture\n"


def test_fixture_repository_with_known_commits_goes(env):
    work, task, origin, base = env
    git(origin.parent, "clone", "-q", str(origin), str(task / "viper"))    # a clone at the same commit
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {}


def test_fixture_repository_known_through_the_mirror_goes(env, tmp_path):
    work, task, origin, base = env
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True)
    git(tmp_path, "clone", "-q", str(origin), str(tmp_path / "feed"))
    git(tmp_path / "feed", "push", "-q", str(mirror), "main")
    other = git(tmp_path / "feed", "commit-tree", "-m", "only in the mirror", "main^{tree}")
    git(tmp_path / "feed", "push", "-q", str(mirror), f"{other}:refs/heads/side")
    (task / "repo/.git/objects/info").mkdir(parents=True, exist_ok=True)
    (task / "repo/.git/objects/info/alternates").write_text(str(mirror / "objects") + "\n")
    extra = task / "gates"
    subprocess.run(["git", "init", "-q", str(extra)], check=True)
    git(extra, "fetch", "-q", str(mirror), "side")
    git(extra, "checkout", "-q", "-B", "side", "FETCH_HEAD")
    ok, policy = remove(work, task, origin, base)
    assert ok and not task.exists() and policy.reasons == {}


def test_unique_commit_without_a_remote_is_kept(env):
    work, task, origin, base = env
    gates = task / "gates"
    subprocess.run(["git", "init", "-q", str(gates)], check=True)
    git(gates, "commit", "-qm", "only here", "--allow-empty")
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"no_remote": 1}
    assert "no remote to push to" in policy.notes[0]["detail"]


def test_uncommitted_work_without_a_remote_is_kept(env):
    work, task, origin, base = env
    git(origin.parent, "clone", "-q", str(origin), str(task / "fixture"))
    (task / "fixture/notes.txt").write_text("unsaved\n")
    ok, policy = remove(work, task, origin, base)
    assert not ok and task.exists() and policy.reasons == {"no_remote": 1}
